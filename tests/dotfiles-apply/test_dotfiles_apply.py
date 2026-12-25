"""dotfiles-apply (dot_local/bin/executable_dotfiles-apply): dotfiles are applied only from a commit the gate approves.

Real chezmoi and real git against a scratch source checkout (with a bare repository as its origin) and a scratch HOME, no TTY. The gate is a stub
`ci-main-status` that answers the question `--tip dotfiles --contains SHA` the way the real one does: yes (exit 0, the line with the full commit) when the
commit it was told is green contains SHA, no (exit 1) otherwise, so a history can be written down commit by commit. The past case is in
`test_the_bad_day`: a change is merged, the only green commit does not contain it, and nothing may be applied until a later green commit does.
"""
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests/support"), str(ROOT / "tests/fleet-view")]
import gitcopy  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402
from sqlite_fixture import add_message, make_db  # noqa: E402

SCRIPT = Path(os.environ.get("DOTFILES_APPLY_SCRIPT") or ROOT / "dot_local/bin/executable_dotfiles-apply")   # a red control runs these tests against another copy (the one before the curated route)
UPDATE = ROOT / "dot_local/bin/executable_dotfiles-update"
GIT = ["git", "-c", "user.name=dotfiles-apply tests", "-c", "user.email=dotfiles-apply-tests@localhost"]   # not a placeholder: the pre-push git-author-guard refuses t <t@t>
_APPLY_CONTRACT_RAN = False

GATE = """#!/bin/sh
# Stub of `ci-main-status --tip dotfiles --contains SHA`: GATE_GREEN holds the one green main commit; GATE_REMOTE is the repository to ask git about.
echo "$*" >> "$GATE_LOG"
[ "$1" = "--tip" ] && [ "$2" = "dotfiles" ] && [ "$3" = "--contains" ] || { echo "usage: ci-main-status --tip REPO --contains SHA" >&2; exit 2; }
if [ "$5" = "--curated" ]; then   # the curated question: GATE_CURATED holds the exit code on its first line and what the real one prints after it (GATE_TIP stands for main's head)
  [ -f "$GATE_CURATED" ] || { echo "dotfiles: NO  curated: no main commit has a finished green run to count the merges from"; exit 1; }
  sed 1d "$GATE_CURATED" | sed "s/@TIP@/$(cat "$GATE_TIP")/g"
  exit "$(head -n 1 "$GATE_CURATED")"
fi
full=$(git -C "$GATE_REMOTE" rev-parse --verify --quiet "$4^{commit}") || { echo "dotfiles: ERROR  $4 is not a commit of cartwmic/dotfiles"; exit 2; }
green=$(cat "$GATE_GREEN" 2>/dev/null)
[ -n "$green" ] || { echo "dotfiles: NO  no main commit has a finished green run, so none contains $(echo "$4" | cut -c1-7)"; exit 1; }
if git -C "$GATE_REMOTE" merge-base --is-ancestor "$full" "$green"; then
  echo "dotfiles: GREEN  run 777 passed on $(echo "$green" | cut -c1-7), which contains $(echo "$full" | cut -c1-7); commit $green"
  exit 0
fi
echo "dotfiles: NO  main's newest green commit $(echo "$green" | cut -c1-7) (run 777) does not contain $(echo "$4" | cut -c1-7); a run is going"
exit 1
"""

# A chezmoi that behaves as the real one except where a test says so: SHIM_NOOP_APPLY=1 makes `apply` do nothing and succeed (a half-landed apply),
# SHIM_STOP_ON_DIFF=FILE creates FILE when `diff` runs (a lead puts a stop file down while the diff is shown).
CHEZMOI_SHIM = """#!/bin/sh
for word in "$@"; do
  case "$word" in apply|diff) sub="$word"; break;; esac
done
if [ "$sub" = apply ] && [ -n "${SHIM_NOOP_APPLY:-}" ]; then exit 0; fi
if [ "$sub" = diff ] && [ -n "${SHIM_STOP_ON_DIFF:-}" ]; then : > "$SHIM_STOP_ON_DIFF"; fi
exec "$CHEZMOI_REAL" "$@"
"""

# A stub `t3` in the real shape of `t3 workflow list --status STATUS --json`: the runs in T3_RUNS (a JSON file) that have that status, as a JSON list of
# objects with the real fields. T3_MODE=fail exits 1; T3_MODE=garbage prints what is not JSON; T3_MODE=object prints a JSON object instead of a list; T3_MODE=more lists the runs and says on stderr that more follow.
# Every call is appended to T3_LOG.
T3_STUB = """#!%(python)s
import json
import os
import sys

with open(os.environ["T3_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if len(args) != 7 or args[:2] != ["workflow", "list"] or args[2] != "--status" or args[3] not in ("running", "waiting", "paused") or args[4:] != ["--limit", "500", "--json"]:
    sys.stderr.write("usage: t3 workflow list --status running|waiting|paused --limit 500 --json\\n")
    sys.exit(2)
if os.environ.get("T3_MODE") == "fail":
    sys.stderr.write("t3: the daemon is not running\\n")
    sys.exit(1)
if os.environ.get("T3_MODE") == "garbage":
    print("<html>not json</html>")
    sys.exit(0)
if os.environ.get("T3_MODE") == "more":
    sys.stderr.write("More runs follow: pass --before r0 for the next page.\\n")
if os.environ.get("T3_MODE") == "object":
    print(json.dumps({"runs": []}))
    sys.exit(0)
out = []
for run in json.load(open(os.environ["T3_RUNS"])):
    if run["status"] == args[3]:
        out.append({"runId": run["runId"], "workflow": run["workflow"], "version": 1, "title": run["title"], "status": run["status"], "detail": None,
                    "result": None, "pauses": [], "retired": False, "resumesAt": None, "parentRunId": None, "parentStep": None,
                    "startedAt": "2026-12-16T09:00:00Z", "updatedAt": "2026-12-16T09:00:00Z", "endedAt": None})
print(json.dumps(out, indent=2))
"""


@unittest.skipUnless(shutil.which("chezmoi") and shutil.which("git"), "chezmoi and git needed")
class DotfilesApply(unittest.TestCase):
    _world_root = None

    @classmethod
    def _build_world(cls, work):
        work.mkdir(parents=True, exist_ok=True)
        home = work / "home"
        home.mkdir()
        bin_dir = work / "bin"
        bin_dir.mkdir()
        for name, text in (("ci-main-status", GATE), ("chezmoi", CHEZMOI_SHIM),
                           ("dotfiles-update", '#!/bin/sh\nexec python3 "%s" "$@"\n' % UPDATE)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        copy = shutil.copytree if old_suite.OLD else gitcopy.copytree
        for name in ("remote.git", "author", "src"):
            copy(cls._seed / name, work / name)
        for repo in (work / "author", work / "src"):
            cfg_git = repo / ".git/config"
            cfg_git.write_text(cfg_git.read_text().replace(str(cls._seed), str(work)))
        cfg = work / "chezmoi.yaml"
        cfg.write_text("sourceDir: %s\ndata:\n  profile: personal\n" % (work / "src"))
        env = dict(os.environ, HOME=str(home), PATH="%s:%s" % (bin_dir, os.environ["PATH"]), CHEZMOI_REAL=shutil.which("chezmoi"),
                   XDG_STATE_HOME=str(home / ".local/state"),
                   DOTFILES_APPLY_CHEZMOI_ARGS="--config %s --config-format yaml --source %s --destination %s" % (cfg, work / "src", home))
        r = subprocess.run(["chezmoi", "--no-tty", *shlex.split(env["DOTFILES_APPLY_CHEZMOI_ARGS"]), "apply"],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=120)
        assert r.returncode == 0, r.stderr
        (home / "script-ran").unlink()

    @classmethod
    def setUpClass(cls):
        cls._seed = Path(tempfile.mkdtemp(prefix="dotfiles-apply-seed-"))
        bare = cls._seed / "remote.git"
        author = cls._seed / "author"
        src = cls._seed / "src"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        subprocess.run(["git", "clone", "-q", str(bare), str(author)], check=True, capture_output=True)
        (author / "dot_a").write_text("one\n")
        (author / "dot_b").write_text("one\n")
        (author / "run_onchange_after_10_mark.sh").write_text("#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v1\n")
        (author / "run_after_20_always.sh").write_text("#!/bin/sh\n: always\n")
        subprocess.run(["git", "-C", str(author), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(author), *GIT[1:], "commit", "-qm", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(author), "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
        cls._seed_base = subprocess.run(["git", "-C", str(author), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["git", "clone", "-q", str(bare), str(src)], check=True, capture_output=True)
        if not old_suite.OLD:
            cls._world_root = Path(tempfile.mkdtemp(prefix="dotfiles-apply-world-"))
            work = cls._world_root / "t"
            cls._build_world(work)
            gitcopy.copytree(work, cls._world_root / "saved")
            shutil.rmtree(work)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._seed, ignore_errors=True)
        if cls._world_root is not None:
            shutil.rmtree(cls._world_root, ignore_errors=True)
            cls._world_root = None

    def setUp(self):
        if self._world_root is not None:
            self.tmp = self._world_root / "t"
            if self.tmp.exists():
                shutil.rmtree(self.tmp)
            gitcopy.copytree(self._world_root / "saved", self.tmp)
        else:
            self.tmp = Path(tempfile.mkdtemp())
            self._build_world(self.tmp)
        self.home = self.tmp / "home"
        self.bare = self.tmp / "remote.git"
        self.src = self.tmp / "src"  # the machine's chezmoi source checkout: it only moves when the command moves it
        self.author = self.tmp / "author"  # where changes are made and pushed to main, as other people's merges are
        self.bin = self.tmp / "bin"
        self.green = self.tmp / "green"
        self.curated = self.tmp / "curated"   # what the stub answers to `--curated`: absent is "no"
        self.tip = self.tmp / "tip"           # main's head, which a curated yes names
        self.measures = self.tmp / "measures.jsonl"
        self.gate_log = self.tmp / "gate.log"
        self.state = self.home / ".local/state/dotfiles-apply"
        self.base = self._seed_base
        self.cfg = self.tmp / "chezmoi.yaml"
        self.env = dict(os.environ, HOME=str(self.home), PATH="%s:%s" % (self.bin, os.environ["PATH"]), CHEZMOI_REAL=shutil.which("chezmoi"),
                        GATE_GREEN=str(self.green), GATE_CURATED=str(self.curated), GATE_TIP=str(self.tip), MAIN_BATCH_MEASURES=str(self.measures), GATE_LOG=str(self.gate_log), GATE_REMOTE=str(self.bare), XDG_STATE_HOME=str(self.home / ".local/state"),
                        DOTFILES_APPLY_CHEZMOI_ARGS="--config %s --config-format yaml --source %s --destination %s" % (self.cfg, self.src, self.home))
        for name in ("T3CODE_THREAD_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
            self.env.pop(name, None)
        self.set_green(self.base)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def config(self, profile="personal", extra=""):
        self.cfg.write_text("sourceDir: %s\ndata:\n  profile: %s\n%s" % (self.src, profile, extra))

    def write(self, name, text):
        (self.author / name).write_text(text)

    def commit(self, message):
        """Commit what was written (in the author's clone) and push it to main; returns the commit."""
        subprocess.run(["git", "-C", str(self.author), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "commit", "-qm", message], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.author), "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
        return self.rev("HEAD", self.author)

    def rev(self, ref, repo=None):
        return subprocess.run(["git", "-C", str(repo or self.src), "rev-parse", ref], capture_output=True, text=True, check=True).stdout.strip()

    def set_green(self, sha):
        self.green.write_text(sha + "\n")

    def chezmoi(self, *args):
        return subprocess.run(["chezmoi", "--no-tty", *shlex.split(self.env["DOTFILES_APPLY_CHEZMOI_ARGS"]), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=self.env, timeout=120)

    def apply(self, *args, **env):
        global _APPLY_CONTRACT_RAN
        run_env = dict(self.env, **env)
        if old_suite.OLD or not _APPLY_CONTRACT_RAN:
            _APPLY_CONTRACT_RAN = True
            return subprocess.run([sys.executable, str(SCRIPT), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=run_env, timeout=180)
        return inproc.run_script(SCRIPT, *args, env=run_env, isolated=False)

    def read(self, name):
        return (self.home / name).read_text()

    def log(self):
        path = self.state / "log.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def gate_calls(self):
        return self.gate_log.read_text().splitlines() if self.gate_log.exists() else []

    def checkout(self):
        return self.rev("HEAD")

    # --- the gate decides -------------------------------------------------------------------------------------------------------------------

    def test_the_bad_day(self):
        """A change merged (dot_a), the only green commit is the one before it: nothing is applied and the checkout stays. A later green commit contains it: it applies."""
        self.write("dot_a", "two\n")
        change = self.commit("the change")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("does not approve", r.stdout)
        self.assertIn("No run starts by itself while automatic CI is off, and no merge starts one", r.stdout)
        self.assertIn("on demand only: `main-batch-run dotfiles`", r.stdout)   # the command is named as something to ask for, not as the merger's next step
        self.assertNotIn("the last merger of a batch", r.stdout)               # the old message told every merger to start a whole-suite run
        self.assertNotIn("Wait for the main run", r.stdout)
        self.assertEqual(self.read(".a"), "one\n")
        self.assertEqual(self.checkout(), self.base)
        refused = self.log()[-1]
        self.assertEqual((refused["outcome"], refused["exit"], refused["asked"], refused["commit"]), ("untested", 1, change, None))
        self.write("dot_c", "later\n")
        later = self.commit("a later commit")
        self.set_green(later)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, "other pending: .c came with the later commit\n" + r.stdout + r.stderr)  # the checkout moved to the tested commit
        self.assertEqual(self.checkout(), later)
        self.assertEqual(self.read(".a"), "one\n")
        r = self.apply("--contains", change, ".a", ".c")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read(".c")), ("two\n", "later\n"))
        applied = self.log()[-1]
        self.assertEqual((applied["outcome"], applied["exit"], applied["asked"], applied["commit"], applied["run"]), ("applied", 0, change, later, "run 777"))
        self.assertEqual(sorted(applied["paths"]), ["~/.a", "~/.c"])

    # --- curated: main's head on kgate receipts when no green run contains the change -------------------------------------------

    CURATED_YES = """0
dotfiles: CURATED  main @TIP@ has no green run that contains it; each of the 2 pull request(s) merged since the newest green commit has a green kgate receipt for its merged head: #11 head aaaaaaa `npm test` (kgate kgate-1), #12 head bbbbbbb `npm test` (kgate kgate-2); commit @TIP@
curated-receipts: {"green": "GREEN", "prs": [{"pr": 11, "commit": "c11", "head": "aaaaaaa", "receipts": [{"cmd": "npm test", "job": "kgate-1"}]}, {"pr": 12, "commit": "c12", "head": "bbbbbbb", "receipts": [{"cmd": "npm test", "job": "kgate-2"}]}]}
"""
    CURATED_NO = """1
dotfiles: NO  curated: PR #12 (merged as c12) has no green kgate receipt for its merged head bbbbbbb: kgate ran nothing on that head and its tree
"""

    def measure_rows(self):
        return [json.loads(line) for line in self.measures.read_text().splitlines()] if self.measures.exists() else []

    def merged_past_green(self):
        """A change merged after the only green commit: the plain gate says no. Returns (the change, main's head)."""
        self.write("dot_a", "two\n")
        change = self.commit("the change")
        self.write("dot_b", "two\n")
        head = self.commit("a later change")
        self.tip.write_text(head + "\n")
        return change, head

    def test_curated_receipts_let_main_s_head_be_applied_when_no_green_run_contains_the_change(self):
        change, head = self.merged_past_green()
        self.curated.write_text(self.CURATED_YES)
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.checkout(), head)   # main's head, not the change
        self.assertEqual(self.read(".a"), "two\n")
        self.assertIn("kgate receipts of #11, #12", r.stdout)
        entry = self.log()[-1]
        self.assertEqual((entry["outcome"], entry["commit"], entry["curated"], entry["prs"]), ("applied", head, True, [11, 12]))
        self.assertEqual(self.gate_calls()[-1].split()[-1], "--curated")
        row = self.measure_rows()[-1]
        self.assertEqual((row["curated"], row["result"], row["head"], row["prs"]), (True, "applied", head, [11, 12]))
        self.assertEqual(row["receipts"][0]["receipts"], [{"cmd": "npm test", "job": "kgate-1"}])   # what it relied on

    OLD_MEASURES = ".local/share/coordinator/workstreams/setup-design-sweep/fast-tests/m30/measures.jsonl"
    NEW_MEASURES = ".local/state/main-batch-run/measures.jsonl"

    def refused_curated_apply(self, **env):
        """A curated refusal, which leaves one measures row, with MAIN_BATCH_MEASURES left out of the environment (the setUp names one)."""
        change, head = self.merged_past_green()
        self.curated.write_text(self.CURATED_NO)
        self.env.pop("MAIN_BATCH_MEASURES")
        self.env.pop("AGENT_HARNESS_PROFILE", None)
        self.assertEqual(self.apply("--contains", change, "--whole-commit", **env).returncode, 1)

    def test_with_no_measures_file_named_the_personal_profile_writes_under_the_state_folder(self):
        hooks = self.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        (hooks / "profile").write_text("personal\n")
        self.refused_curated_apply()
        self.assertTrue((self.home / self.NEW_MEASURES).exists())
        self.assertFalse((self.home / self.OLD_MEASURES).exists(), "the coordinator's workstream file was written")
        self.assertEqual(json.loads((self.home / self.NEW_MEASURES).read_text().splitlines()[-1])["refused_pr"], 12)

    def test_an_empty_measures_name_falls_back_and_a_named_file_wins(self):
        hooks = self.home / ".local/share/agent-harness/hooks"
        hooks.mkdir(parents=True)
        (hooks / "profile").write_text("personal\n")
        self.refused_curated_apply(MAIN_BATCH_MEASURES="")
        self.assertTrue((self.home / self.NEW_MEASURES).exists())
        (self.home / self.NEW_MEASURES).unlink()
        self.apply("--contains", self.base, "--whole-commit", MAIN_BATCH_MEASURES=str(self.measures))  # a green run already contains it: no curated row
        self.assertFalse((self.home / self.NEW_MEASURES).exists())

    def test_with_no_profile_file_the_old_coordinator_file_is_the_default(self):
        self.refused_curated_apply()
        self.assertTrue((self.home / self.OLD_MEASURES).exists())
        self.assertFalse((self.home / self.NEW_MEASURES).exists())

    def test_a_pull_request_with_no_green_receipt_refuses_names_it_and_keeps_today_s_message(self):
        change, head = self.merged_past_green()
        self.curated.write_text(self.CURATED_NO)
        before = self.checkout()
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("does not approve a commit that contains", r.stdout)   # today's message about the newest green commit
        self.assertIn("on demand only: `main-batch-run dotfiles`", r.stdout)
        self.assertNotIn("the last merger of a batch", r.stdout)
        self.assertIn("PR #12", r.stdout)   # and the pull request without a receipt
        self.assertEqual(self.checkout(), before)
        self.assertEqual(self.log()[-1]["outcome"], "untested")
        row = self.measure_rows()[-1]
        self.assertEqual((row["curated"], row["result"], row["refused_pr"]), (False, "untested", 12))   # a refusal is a row, but not a curated apply

    def test_a_green_main_run_wins_and_curated_is_not_asked(self):
        change, head = self.merged_past_green()
        self.set_green(head)
        self.curated.write_text(self.CURATED_NO)   # would refuse if asked
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("--curated", " ".join(self.gate_calls()))
        self.assertFalse(self.log()[-1].get("curated"))
        self.assertEqual(self.measure_rows(), [])

    def test_a_gate_that_cannot_answer_the_curated_question_is_gate_error(self):
        change, head = self.merged_past_green()
        self.curated.write_text("1\ndotfiles: ERROR  cannot read state: HTTP 502\n")
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.log()[-1]["outcome"], "gate-error")

    def test_a_curated_dry_run_moves_and_applies_nothing_and_is_not_counted_as_an_apply(self):
        change, head = self.merged_past_green()
        self.curated.write_text(self.CURATED_YES)
        before = self.checkout()
        r = self.apply("--contains", change, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.checkout(), before)
        self.assertEqual(self.measure_rows()[-1]["curated"], False)

    def test_the_checkout_moves_to_the_tested_commit_and_not_to_the_tip(self):
        self.write("dot_a", "two\n")
        change = self.commit("the change")
        self.set_green(change)
        self.write("dot_a", "three\n")
        tip = self.commit("an untested tip")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.checkout(), change)
        self.assertNotEqual(self.checkout(), tip)
        self.assertEqual(self.read(".a"), "two\n")

    def test_no_sha_asks_for_the_newest_tested_commit_from_the_checkouts_base(self):
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        tested = self.commit("tested")
        self.set_green(tested)
        self.write("dot_a", "untested\n")
        self.commit("tip")
        r = self.apply()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.gate_calls(), ["--tip dotfiles --contains " + self.base])
        self.assertEqual((self.read(".a"), self.read(".b")), ("two\n", "two\n"))
        self.assertEqual(self.checkout(), tested)

    def test_no_sha_and_nothing_tested_past_the_base_is_nothing_to_do(self):
        r = self.apply()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to do", r.stdout)
        self.assertEqual(self.log()[-1]["outcome"], "nothing-to-do")

    def test_nothing_to_do_names_the_tested_commit_and_the_run_and_logs_them(self):
        """The first real run after a restart's start script has already applied the change: it must still say which tested commit and run it stands on."""
        self.write("dot_a", "two\n")
        change = self.commit("the change")
        self.set_green(change)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("nothing to do: tested commit %s (run 777)" % change[:12], r.stdout)
        said = self.log()[-1]
        self.assertEqual((said["outcome"], said["exit"], said["commit"], said["run"], said["asked"]), ("nothing-to-do", 0, change, "run 777", change))

    def test_the_state_of_2026_11_28_11_49z_is_refused(self):
        """Fixture from the sixth start-script apply: the gate said no because main's newest green commit does not contain the change and a run is going."""
        self.install("ci-main-status", "#!/bin/sh\necho \"dotfiles: NO  main's newest green commit 759b526 (run 46133341039) does not contain adfb89a; a run is going\"\nexit 1\n")
        self.write("dot_a", "two\n")
        change = self.commit("pull request 1038")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("759b526 (run 46133341039) does not contain adfb89a; a run is going", r.stdout)
        self.assertEqual((self.read(".a"), self.checkout()), ("one\n", self.base))
        refused = self.log()[-1]
        self.assertEqual((refused["outcome"], refused["exit"]), ("untested", 1))
        self.assertIn("a run is going", refused["reason"])

    def test_a_gate_that_cannot_be_run_applies_nothing(self):
        self.write("dot_a", "two\n")
        change = self.commit("the change")
        self.set_green(change)
        (self.bin / "ci-main-status").unlink()
        r = self.apply("--contains", change, ".a", PATH="%s:/usr/bin:/bin" % self.bin)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.checkout()), ("one\n", self.base))
        self.assertEqual(self.log()[-1]["outcome"], "gate-error")

    def test_a_sha_the_gate_does_not_know_is_wrong_usage(self):
        r = self.apply("--contains", "0123456", ".a")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.log()[-1]["outcome"], "gate-error")
        r = self.apply("--contains", "not-a-sha")
        self.assertEqual(r.returncode, 2)
        said = self.log()[-1]
        self.assertEqual((said["outcome"], said["exit"]), ("usage", 2))  # a wrong call leaves its line too

    def test_an_unknown_flag_is_wrong_usage_and_is_logged(self):
        r = self.apply("--nonsense")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual((self.log()[-1]["outcome"], self.log()[-1]["exit"]), ("usage", 2))
        self.assertEqual(self.gate_calls(), [])

    def test_a_whole_commit_without_a_path_left_for_a_later_run(self):
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        self.write("run_onchange_after_10_mark.sh", "#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v2\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, "--whole-commit", "--leave-pending", "~/.b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read(".b"), self.read("script-ran")), ("two\n", "one\n", "ran\n"))
        self.assertEqual((self.log()[-1]["outcome"], self.log()[-1]["left"]), ("applied", ["~/.b"]))
        r = self.apply("--contains", change, "--whole-commit", "--leave-pending", "~/.b")   # only the left path is pending
        self.assertEqual((r.returncode, self.read(".b")), (0, "one\n"), r.stdout + r.stderr)
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual((r.returncode, self.read(".b")), (0, "two\n"), r.stdout + r.stderr)

    def test_a_whole_commit_leaves_a_changed_script_and_refuses_to_leave_one_that_runs_on_every_apply(self):
        self.write("dot_a", "two\n")
        self.write("run_onchange_after_10_mark.sh", "#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v2\n")
        self.write("run_after_20_always.sh", "#!/bin/sh\necho x >> \"$HOME/always-ran\"\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, "--whole-commit", "--leave-pending", "~/20_always.sh")
        self.assertEqual((r.returncode, self.read(".a"), self.read_or_none("always-ran")), (2, "one\n", None), r.stdout + r.stderr)
        self.assertIn("that script runs on every apply", r.stdout + r.stderr)
        r = self.apply("--contains", change, "--whole-commit", "--leave-pending", "~/10_mark.sh")
        self.assertEqual((r.returncode, self.read(".a"), self.read("always-ran"), self.read_or_none("script-ran")), (0, "two\n", "x\n", None), r.stdout + r.stderr)
        self.assertEqual(self.apply("--contains", change, "--whole-commit").returncode, 0)
        self.assertEqual(self.read("script-ran"), "ran\n")

    def test_a_gate_that_could_not_read_main_is_gate_error_and_not_untested(self):
        self.install("ci-main-status", "#!/bin/sh\necho 'dotfiles: ERROR  cannot read main: rate limited'\nexit 1\n")
        r = self.apply("--contains", self.base, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.log()[-1]["outcome"], "gate-error")

    def test_the_log_line_keeps_the_paths_asked_for_and_the_paths_left(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        r = self.apply("--contains", change, ".a", "--leave-pending", "~/10_mark.sh")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)  # untested: nothing tested contains it
        said = self.log()[-1]
        self.assertEqual((said["outcome"], said["requested"], said["left"], said["paths"]), ("untested", [".a"], ["~/10_mark.sh"], []))

    # --- what it applies --------------------------------------------------------------------------------------------------------------------

    def test_named_paths_only_and_it_stops_on_anything_else_pending(self):
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        change = self.commit("two changes")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(str(self.home / ".b"), r.stdout)
        self.assertEqual((self.read(".a"), self.read(".b")), ("one\n", "one\n"))
        self.assertEqual(self.log()[-1]["outcome"], "other-pending")
        r = self.apply("--contains", change, ".a", "--whole-commit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read(".b")), ("two\n", "two\n"))

    def test_a_named_path_is_applied_as_itself_and_the_diff_is_shown(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, str(self.home / ".a"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("+two", r.stdout)
        self.assertIn("-one", r.stdout)

    def test_a_named_directory_stands_for_the_pending_files_under_it(self):
        (self.author / "dot_dir").mkdir()
        self.write("dot_dir/one", "new\n")
        self.write("dot_dir/two", "new\n")
        change = self.commit("a directory of files")
        self.set_green(change)
        r = self.apply("--contains", change, ".dir")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".dir/one"), self.read(".dir/two")), ("new\n", "new\n"))
        self.assertEqual(self.log()[-1]["outcome"], "applied")

    def test_a_path_left_pending_is_not_taken_with_the_directory_that_holds_it(self):
        (self.author / "dot_dir").mkdir()
        self.write("dot_dir/one", "new\n")
        self.write("dot_dir/two", "new\n")
        change = self.commit("a directory of files")
        self.set_green(change)
        r = self.apply("--contains", change, ".dir", "--leave-pending", str(self.home / ".dir/two"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(".dir/one"), "new\n")
        self.assertFalse((self.home / ".dir/two").exists())

    def test_naming_only_current_paths_while_something_else_is_pending_is_not_nothing_to_do(self):
        self.write("dot_b", "two\n")
        change = self.commit("change to b")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")  # .a is current; .b, which the commit changed, is pending and was not named
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(".b", r.stdout)
        self.assertEqual((self.log()[-1]["outcome"], self.read(".b")), ("other-pending", "one\n"))

    def test_a_new_file_in_a_new_directory_brings_its_directory(self):
        (self.author / "dot_dir").mkdir()
        self.write("dot_dir/file", "new\n")
        change = self.commit("new file")
        self.set_green(change)
        r = self.apply("--contains", change, ".dir/file")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(".dir/file"), "new\n")

    def test_a_named_script_is_run_through_chezmoi_and_recorded(self):
        self.write("run_onchange_after_10_mark.sh", "#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v2\n")
        change = self.commit("script change")
        self.set_green(change)
        r = self.apply("--contains", change)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("script-ran"), "ran\n")
        r = self.apply("--contains", change)
        self.assertIn("nothing to do", r.stdout)  # chezmoi recorded the run: the script is no longer pending
        self.assertEqual(self.read("script-ran"), "ran\n")

    def test_naming_a_codex_file_also_runs_the_script_that_makes_codex_trust_its_hooks(self):
        (self.author / "dot_codex").mkdir()
        self.write("dot_codex/hooks.json", "{}\n")
        self.write("dot_a", "two\n")
        self.write("run_after_90_codex_hook_trust.sh.tmpl", "#!/bin/sh\necho trusted >> \"$HOME/trust-ran\"\n[ ! -e \"$HOME/no-codex\" ]\n")
        change = self.commit("codex hooks")
        self.set_green(change)
        r = self.apply("--contains", change, ".a", "--leave-pending", ".codex", "--leave-pending", ".codex/hooks.json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.home / "trust-ran").exists())  # no Codex file, no trust step
        r = self.apply("--contains", change, ".codex/hooks.json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("trust-ran"), "trusted\n")
        self.write("dot_codex/hooks.json", "{\"hooks\": {}}\n")
        change = self.commit("codex hooks again")
        self.set_green(change)
        (self.home / "no-codex").touch()
        for _ in range(2):  # Codex could not be told: the install says so, and so does the same install again, although the file is current by then
            r = self.apply("--contains", change, ".codex/hooks.json")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertEqual(self.log()[-1]["outcome"], "failed")
        r = self.apply("--contains", change, "--whole-commit")  # a whole install that finds nothing pending asks Codex too
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.write("dot_a", "three\n")
        change = self.commit("another file")
        self.set_green(change)
        r = self.apply("--contains", change, ".codex/hooks.json", ".a")  # another file is pending and the Codex file is not
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.read(".a"), "three\n")
        (self.home / "no-codex").unlink()
        r = self.apply("--contains", change, ".codex/hooks.json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("trust-ran"), "trusted\n" * 6)

    @unittest.skipUnless(sys.platform == "linux", "the script is empty off Linux")
    def test_a_file_of_the_check_files_job_also_starts_its_timer(self):
        """The real script 98, with a systemctl whose timer is a file."""
        self.install("systemctl", """#!/bin/sh
echo "$*" >> "$HOME/systemctl.calls"
case $2 in
  is-enabled|is-active) [ -e "$HOME/timer.on" ] ;;
  restart) [ -e "$HOME/timer.broken" ] || touch "$HOME/timer.on" ;;
  disable) rm "$HOME/timer.on" ;;
esac
""")
        root = Path(__file__).resolve().parents[2]
        script, rows = "run_after_98_check_files_systemd.sh.tmpl", "dot_config/private_agent-harness/schedule-approvals.yaml"
        hooks, unit = "dot_local/share/agent-harness/hooks/check_files_watch.py", "dot_config/systemd/user/check-files.timer"
        approvals = (root / rows).read_text()
        head, mine = approvals.split("  check-files:\n")
        self.assertIn("[omarchy]", mine)
        texts = {script: (root / script).read_text(), hooks: "look\n", unit: "[Timer]\n", "dot_a": "two\n",
                 rows: head + "  check-files:\n" + mine.replace("[omarchy]", "[%s]" % os.uname().nodename.split(".")[0], 1)}
        for name, text in texts.items():
            (self.author / name).parent.mkdir(parents=True, exist_ok=True)
            self.write(name, text)
        self.write(".chezmoiignore", ".config/agent-harness\n")
        change = self.commit("the job")
        self.set_green(change)
        on = self.home / "timer.on"
        rest = [word for path in (".local", ".config") for word in ("--leave-pending", path)]
        skip = [word for path in (".local/share", ".local/share/agent-harness", ".local/share/agent-harness/hooks", ".config/systemd", ".config/systemd/user", ".config/systemd/user/check-files.timer",
                                  ".local/share/agent-harness/hooks/check_files_watch.py") for word in ("--leave-pending", path)]
        r = self.apply("--contains", change, ".a", *rest, *skip)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.home / "systemctl.calls").exists())   # none of the job's files
        (self.home / "timer.broken").touch()
        for _ in range(2):   # the timer does not come on: the install says so, and so does the same install again
            r = self.apply("--contains", change, ".local/share/agent-harness/hooks", ".config/systemd/user/check-files.timer")
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("check-files.timer is not active after the restart", r.stdout + r.stderr)
            self.assertEqual(self.log()[-1]["outcome"], "failed")
        (self.home / "timer.broken").unlink()
        for named in ([".local/share/agent-harness/hooks/check_files_watch.py"], [".local/share/agent-harness/hooks"], [".config/systemd/user/check-files.timer"], ["--whole-commit"],
                      [".config/agent-harness/schedule-approvals.yaml"]):
            on.unlink(missing_ok=True)
            r = self.apply("--contains", change, *named)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(on.exists(), named)
            r2 = self.apply("--contains", change, *named)   # the timer runs by then
            self.assertIn("nothing to do", r2.stdout)
            started, nothing = self.log()[-2:]
            self.assertIn("loaded check-files.timer", r.stdout)
            self.assertIn("loaded check-files.timer", " ".join(started["scripts"]))
            self.assertNotIn("scripts", nothing)
        self.assertIn("no file to apply, and a script ran (see above)", r.stdout)   # a repeat install that starts the timer
        self.write(rows, texts[rows].replace("[%s]" % os.uname().nodename.split(".")[0], "[another-host]"))
        change = self.commit("this host leaves the row")
        self.set_green(change)
        self.assertTrue(on.exists())
        r = self.apply("--contains", change, ".config/agent-harness/schedule-approvals.yaml")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(on.exists())
        self.assertIn("check-files.timer is stopped", r.stdout)
        self.assertIn("check-files.timer is stopped", " ".join(self.log()[-1]["scripts"]))

    def test_a_file_of_the_shared_plane_copy_also_turns_it_on(self):
        """The real script 95, with a `plane-shared` that notes what it is asked."""
        self.install("systemctl", "#!/bin/sh\n")
        script = "run_after_95_plane_shared.sh"
        texts = {script: (Path(__file__).resolve().parents[2] / script).read_text(), "dot_a": "two\n", "dot_local/share/plane-shared/server.py": "serve\n",
                 "dot_local/bin/executable_plane-shared": "#!/bin/sh\necho \"$*\" >> \"$HOME/plane-shared.calls\"\n"}
        for name, text in texts.items():
            (self.author / name).parent.mkdir(parents=True, exist_ok=True)
            self.write(name, text)
        change = self.commit("the shared copy")
        self.set_green(change)
        calls = self.home / "plane-shared.calls"
        r = self.apply("--contains", change, ".a", *[word for path in (".local", ".local/bin", ".local/bin/plane-shared", ".local/share", ".local/share/plane-shared",
                                                                                  ".local/share/plane-shared/server.py") for word in ("--leave-pending", path)])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(calls.exists())   # none of its files
        for named in ([".local"], [".local/bin/plane-shared"], [".local/share/plane-shared/server.py"], [".local/share/plane-shared"], ["--whole-commit"]):
            calls.unlink(missing_ok=True)
            r = self.apply("--contains", change, *named)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(calls.read_text(), "apply\n", named)

    def test_a_script_you_did_not_name_is_other_pending(self):
        self.write("dot_a", "two\n")
        self.write("run_onchange_after_10_mark.sh", "#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v2\n")
        change = self.commit("file and script")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("10_mark.sh", r.stdout)
        self.assertFalse((self.home / "script-ran").exists())
        script = [line.split()[-1] for line in self.chezmoi("status", "--path-style", "absolute").stdout.splitlines() if "10_mark.sh" in line][0]
        r = self.apply("--contains", change, ".a", script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read("script-ran"), "ran\n")

    def test_a_script_left_pending_on_purpose_does_not_stop_the_run_and_is_not_run(self):
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        self.write("run_onchange_after_10_mark.sh", "#!/bin/sh\necho ran >> \"$HOME/script-ran\"\n# v2\n")
        change = self.commit("two files and a script")
        self.set_green(change)
        r = self.apply("--contains", change, ".a", "--leave-pending", "~/10_mark.sh")
        self.assertEqual(r.returncode, 1, "only what was named as left may stay pending\n" + r.stdout)
        self.assertIn(".b", r.stdout)
        self.assertNotIn("10_mark.sh", r.stdout)
        r = self.apply("--contains", change, ".a", ".b", "--leave-pending", "~/10_mark.sh")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read(".b")), ("two\n", "two\n"))
        self.assertFalse((self.home / "script-ran").exists())
        self.assertEqual(self.log()[-1]["outcome"], "applied")

    def test_a_path_edited_here_is_not_overwritten_and_the_run_fails(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        (self.home / ".a").write_text("mine\n")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.read(".a"), "mine\n")
        self.assertEqual(self.log()[-1]["outcome"], "failed")

    def test_a_whole_commit_that_holds_a_path_back_exits_1(self):
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        change = self.commit("change")
        self.set_green(change)
        (self.home / ".a").write_text("mine\n")
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read(".b")), ("mine\n", "two\n"))
        self.assertEqual(self.log()[-1]["outcome"], "held")

    def test_it_fails_loudly_when_something_it_applied_is_still_pending(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a", SHIM_NOOP_APPLY="1")  # an apply that reports success and changes nothing
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("still pending", r.stdout)
        self.assertEqual(self.log()[-1]["outcome"], "still-pending")

    # --- the checkout -----------------------------------------------------------------------------------------------------------------------

    def test_a_checkout_with_uncommitted_changes_is_not_moved(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        (self.src / "dot_b").write_text("edited in the source\n")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.checkout(), self.read(".a")), (self.base, "one\n"))
        self.assertEqual(self.log()[-1]["outcome"], "source-dirty")

    def test_a_checkout_on_another_branch_is_not_moved(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        subprocess.run(["git", "-C", str(self.src), "checkout", "-q", "-b", "wip"], check=True)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is on wip, not main", r.stdout)
        self.assertEqual((self.checkout(), self.read(".a")), (self.base, "one\n"))
        self.assertEqual(self.log()[-1]["outcome"], "source-not-main")

    def test_a_checkout_already_at_the_tested_commit_with_edits_is_not_applied_from(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        subprocess.run(["git", "-C", str(self.src), "pull", "--ff-only", "-q"], check=True)
        (self.src / "dot_a").write_text("edited in the source, untested\n")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.log()[-1]["outcome"]), ("one\n", "source-dirty"))
        subprocess.run(["git", "-C", str(self.src), "checkout", "-q", "--", "dot_a"], check=True)
        (self.src / "dot_new").write_text("a file git does not track\n")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.log()[-1]["outcome"]), ("one\n", "source-dirty"))

    def test_a_checkout_with_a_commit_of_its_own_is_not_moved(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        subprocess.run(["git", "-C", str(self.src), "pull", "-q", "--ff-only"], check=True)
        (self.src / "dot_a").write_text("three\n")
        subprocess.run(["git", "-C", str(self.src), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.src), *GIT[1:], "commit", "-qm", "a commit of its own"], check=True, capture_output=True)
        ahead = self.checkout()
        self.assertNotEqual(ahead, change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.checkout(), ahead)
        self.assertEqual(self.log()[-1]["outcome"], "source-not-behind")

    # --- the commit another computer gave this host -----------------------------------------------------------------------------------------

    def keep(self, commit):
        """What the other computer leaves here, and T3's word that it is not updating itself."""
        for name, text in ((".local/state/agent-host/dotfiles-commit", commit + "\n"), (".t3/runtime/service-state.json", "{}")):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def test_the_kept_commit_is_taken_exactly_forward_and_back_and_no_gate_is_asked(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.write("dot_a", "three\n")
        newer = self.commit("a newer one")
        for commit, text in ((change, "two\n"), (newer, "three\n"), (change, "two\n"), (self.base, "one\n")):
            with self.subTest(text):
                self.keep(commit)
                r = self.apply("--kept-commit")
                self.assertEqual((r.returncode, self.checkout(), self.read(".a")), (0, commit, text), r.stdout + r.stderr)
                self.assertEqual((self.log()[-1]["commit"], self.log()[-1]["run"]), (commit, "--kept-commit"))
        self.assertEqual(self.gate_calls(), [])
        self.assertEqual(subprocess.run(["git", "-C", str(self.src), "symbolic-ref", "--short", "HEAD"], capture_output=True, text=True).stdout, "main\n")

    def test_a_kept_commit_that_is_missing_unreadable_or_not_in_main_applies_nothing(self):
        self.write("dot_a", "two\n")
        self.commit("change")
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "commit", "-q", "--allow-empty", "-m", "never pushed to main"], check=True)
        own = self.rev("HEAD", self.author)
        subprocess.run(["git", "-C", str(self.author), "push", "-q", "origin", "HEAD:refs/heads/side"], check=True, capture_output=True)
        for text in (None, "main", "f" * 40, own):
            with self.subTest(text):
                if text:
                    self.keep(text)
                r = self.apply("--kept-commit")
                self.assertEqual((r.returncode, self.log()[-1]["outcome"], self.checkout(), self.read(".a")), (1, "untested", self.base, "one\n"), r.stdout + r.stderr)

    def test_a_checkout_with_a_commit_or_an_edit_of_its_own_is_not_moved_to_a_kept_commit(self):
        self.write("dot_a", "two\n")
        self.keep(self.commit("change"))
        (self.src / "dot_a").write_text("mine\n")
        self.assertEqual((self.apply("--kept-commit").returncode, self.log()[-1]["outcome"]), (1, "source-dirty"))
        subprocess.run(["git", "-C", str(self.src), *GIT[1:], "commit", "-qam", "a commit of its own"], check=True, capture_output=True)
        self.assertEqual((self.apply("--kept-commit").returncode, self.log()[-1]["outcome"]), (1, "source-not-behind"))
        for words in (("--kept-commit", "--contains", self.base), ("--kept-commit", ".a"), ("--take-source", ".a")):
            self.assertEqual(self.apply(*words).returncode, 2)

    def test_a_kept_commit_leaves_t3s_settings_file_for_the_next_start(self):
        self.write("dot_a", "two\n")
        (self.author / "dot_t3/userdata").mkdir(parents=True)
        self.write("dot_t3/userdata/settings.json", "{}\n")
        self.keep(self.commit("change"))
        r = self.apply("--kept-commit")
        self.assertEqual((r.returncode, self.read(".a"), self.read_or_none(".t3/userdata/settings.json")), (0, "two\n", None), r.stdout + r.stderr)

    # --- stop, profile, dry run, log --------------------------------------------------------------------------------------------------------

    def test_a_stop_file_holds_the_run_before_anything_moves(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        self.state.mkdir(parents=True)
        (self.state / "stop").write_text("lead holds pin 5\n")
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("lead holds pin 5", r.stdout)
        self.assertEqual((self.checkout(), self.read(".a")), (self.base, "one\n"))
        self.assertEqual(self.log()[-1]["outcome"], "stopped")
        (self.state / "stop").unlink()
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)

    def test_a_stop_file_put_down_while_the_diff_is_shown_holds_the_apply(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        self.state.mkdir(parents=True)
        r = self.apply("--contains", change, ".a", SHIM_STOP_ON_DIFF=str(self.state / "stop"))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.read(".a"), "one\n")
        self.assertEqual(self.log()[-1]["outcome"], "stopped")

    def test_a_t3_update_that_starts_while_the_diff_is_shown_holds_the_apply_of_a_kept_commit_and_no_other(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        state = self.home / ".t3/runtime/service-state.json"
        self.keep(change)
        r = self.apply("--kept-commit", SHIM_STOP_ON_DIFF=str(state))   # the shim empties the file, so its state cannot be read
        self.assertEqual((r.returncode, self.read(".a"), self.log()[-1]["outcome"]), (1, "one\n", "t3-updates"), r.stdout + r.stderr)
        (self.home / ".local/state/agent-host/dotfiles-commit").unlink()
        r = self.apply("--contains", change, "--whole-commit", SHIM_STOP_ON_DIFF=str(state))
        self.assertEqual((r.returncode, self.read(".a")), (0, "two\n"), r.stdout + r.stderr)

    def test_it_refuses_on_the_work_profile_before_asking_the_gate(self):
        self.config(profile="axon-work-computer")
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("applies only on personal", r.stdout)
        self.assertEqual((self.gate_calls(), self.read(".a"), self.checkout()), ([], "one\n", self.base))
        self.assertEqual(self.log()[-1]["outcome"], "profile")

    STEP = ".install-password-manager.sh"

    def step_config(self, command=None, extra=""):
        command = command or str(self.src / self.STEP)
        self.config(extra="hooks:\n  read-source-state:\n    pre:\n      command: %s\n%s" % (json.dumps(command), extra))

    def put_step(self, text):
        (self.author / self.STEP).write_text('#!/bin/sh\necho %s >> "$HOME/step-ran"\n' % text)
        (self.author / self.STEP).chmod(0o755)

    def ran(self):
        return (self.home / "step-ran").read_text().split() if (self.home / "step-ran").exists() else []

    def test_it_accepts_the_repositorys_own_step(self):
        self.put_step("tested")
        self.commit("the script")
        for command, text in ((None, "two\n"), ("../src/" + self.STEP, "three\n")):
            with self.subTest(command or "absolute"):
                self.step_config(command)
                self.write("dot_a", text)
                change = self.commit("a change")
                self.set_green(change)
                r = self.apply("--contains", change, ".a")
                self.assertEqual((r.returncode, self.read(".a"), self.log()[-1]["outcome"]), (0, text, "applied"), r.stdout + r.stderr)

    def test_it_refuses_any_other_step_than_the_repositorys_own(self):
        own = str(self.src / self.STEP)
        (self.home / self.STEP).symlink_to(own)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / self.STEP).write_text("#!/bin/sh\n")
        (elsewhere / self.STEP).chmod(0o755)
        rows = {
            "another command": 'command: "true"',
            "a copy of the script outside the checkout": "command: %s" % json.dumps(str(elsewhere / self.STEP)),
            "the script with an argument": 'command: %s\n      args: ["--x"]' % json.dumps(own),
            "the script as a script entry": "script: %s" % json.dumps(own),
            "a bare name": "command: %s" % json.dumps(self.STEP),
        }
        for name, pre in rows.items():
            with self.subTest(name):
                self.config(extra="hooks:\n  read-source-state:\n    pre:\n      %s\n" % pre)
                r = self.apply("--contains", self.base)
                self.assertEqual((r.returncode, self.gate_calls(), self.log()[-1]["outcome"]), (1, [], "hooks"), r.stdout + r.stderr)
        for name, post in (("a second step after it", "true"), ("the script as the second step", own)):
            with self.subTest(name):
                self.step_config(extra="    post:\n      command: %s\n" % json.dumps(post))
                r = self.apply("--contains", self.base)
                self.assertEqual((r.returncode, self.gate_calls(), self.log()[-1]["outcome"]), (1, [], "hooks"), r.stdout + r.stderr)

    def test_the_accepted_step_runs_after_the_move_and_never_before(self):
        self.put_step("old")
        self.commit("the old script")
        subprocess.run(["git", "-C", str(self.src), "pull", "-q", "--ff-only"], check=True)
        self.step_config()
        self.put_step("tested")
        self.write("dot_a", "two\n")
        change = self.commit("a tested script and a change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual((r.returncode, self.read(".a")), (0, "two\n"), r.stdout + r.stderr)
        self.assertEqual((self.checkout(), sorted(set(self.ran()))), (change, ["tested"]))

    def test_no_step_runs_on_a_refusal_or_a_dry_run(self):
        self.put_step("old")
        self.commit("the old script")
        subprocess.run(["git", "-C", str(self.src), "pull", "-q", "--ff-only"], check=True)
        self.step_config()
        self.write("dot_a", "two\n")
        change = self.commit("a change")
        for name, outcome in (("a run the gate refuses", "untested"), ("a dry run", "dry-run")):
            with self.subTest(name):
                if outcome == "dry-run":
                    self.set_green(change)
                r = self.apply("--contains", change, ".a", *(["--dry-run"] if outcome == "dry-run" else []))
                self.assertEqual((self.log()[-1]["outcome"], self.ran()), (outcome, []), r.stdout + r.stderr)

    def test_dry_run_asks_the_gate_and_moves_and_applies_nothing(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would move the source checkout", r.stdout)
        self.assertEqual((self.read(".a"), self.checkout()), ("one\n", self.base))
        self.assertEqual(self.log()[-1]["outcome"], "dry-run")

    def test_every_run_leaves_one_line_naming_the_caller(self):
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        self.apply("--contains", change, ".a", T3CODE_THREAD_ID="thread-1")
        line = self.log()[-1]
        self.assertEqual(line["caller"], "t3:thread-1")
        for key in ("ts", "duration_ms", "action", "outcome", "exit", "asked", "commit", "run", "paths", "whole", "dry_run", "reason"):
            self.assertIn(key, line)
        self.assertEqual((line["action"], line["whole"], line["dry_run"]), ("apply", False, False))
        self.assertEqual(len(self.log()), 1)

    def test_help_names_the_stop_file_and_the_exit_codes(self):
        r = self.apply("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Exit 0: applied, or nothing to do. Exit 1: refused or failed", r.stdout)
        self.assertIn("~/.local/state/dotfiles-apply/stop", r.stdout)

    # --- open runs: a workflow file is not changed while a change, merge-gate or vouch run is open ------------------------------------

    WF = ".t3/workflows/change.ts"

    def install_t3(self, runs, mode=""):
        """A stub `t3` on PATH that answers the open-run reads in the real shape. `runs` is (runId, workflow, status, title) for each run."""
        (self.tmp / "t3-runs.json").write_text(json.dumps([dict(zip(("runId", "workflow", "status", "title"), run)) for run in runs]))
        self.install("t3", T3_STUB % {"python": sys.executable})
        self.env.update(T3_RUNS=str(self.tmp / "t3-runs.json"), T3_LOG=str(self.tmp / "t3.log"), T3_MODE=mode)

    def t3_calls(self):
        path = self.tmp / "t3.log"
        return path.read_text().splitlines() if path.exists() else []

    def workflow_commit(self, *names):
        """Commits (and pushes to main) a change to each named workflow file in dot_t3/workflows; returns the commit."""
        (self.author / "dot_t3/workflows").mkdir(parents=True, exist_ok=True)
        for name in names:
            self.write("dot_t3/workflows/" + name, "v2\n")
        change = self.commit("workflow change")
        self.set_green(change)
        return change

    def test_a_dry_apply_that_changes_a_workflow_file_stops_and_names_the_open_run(self):
        self.install_t3([("scratch-1", "change", "running", "scratch run"), ("hourly-1", "watchdog-hourly", "running", "hourly")])
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, self.WF, "--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run scratch-1  workflow change  status running  title scratch run", r.stdout)
        self.assertIn("  dotfiles-apply --allow-open-run scratch-1 --contains %s %s --dry-run" % (change, self.WF), r.stdout)
        self.assertNotIn("hourly-1", r.stdout)   # a run outside change, merge-gate and vouch is not in scope
        self.assertEqual(self.checkout(), self.base)
        refused = self.log()[-1]
        self.assertEqual((refused["outcome"], refused["exit"], refused["open_runs"], refused["allowed_runs"]), ("open-runs", 1, ["scratch-1"], []))

    def test_a_dry_apply_with_no_change_merge_gate_or_vouch_run_open_goes_ahead(self):
        self.install_t3([("hourly-1", "watchdog-hourly", "running", "hourly"), ("decision-1", "decision", "waiting", "decide"),
                         ("stewards-1", "stewards", "paused", "stewards")])
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, self.WF, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would move the source checkout", r.stdout)
        self.assertEqual((self.checkout(), self.log()[-1]["outcome"], self.log()[-1]["open_runs"]), (self.base, "dry-run", []))
        self.assertEqual(len(self.t3_calls()), 3)   # read for each of running, waiting and paused

    def test_a_named_override_goes_ahead_and_the_log_row_records_the_run_id(self):
        self.install_t3([("scratch-1", "change", "running", "scratch run")])
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, self.WF, "--dry-run", "--allow-open-run", "scratch-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("would move the source checkout", r.stdout)
        self.assertEqual((self.log()[-1]["open_runs"], self.log()[-1]["allowed_runs"]), ([], ["scratch-1"]))
        r = self.apply("--contains", change, self.WF, "--allow-open-run", "scratch-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(self.WF), self.checkout()), ("v2\n", change))
        applied = self.log()[-1]
        self.assertEqual((applied["outcome"], applied["open_runs"], applied["allowed_runs"]), ("applied", [], ["scratch-1"]))

    def test_a_whole_commit_stops_without_an_override_and_goes_ahead_with_one(self):
        self.install_t3([("scratch-1", "change", "running", "scratch run")])
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual((self.log()[-1]["outcome"], self.checkout(), self.read_or_none(self.WF)), ("open-runs", self.base, None))
        r = self.apply("--contains", change, "--whole-commit", "--allow-open-run", "scratch-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(self.WF), "v2\n")
        self.assertEqual(self.log()[-1]["allowed_runs"], ["scratch-1"])

    def test_a_whole_commit_that_leaves_the_workflow_file_pending_is_not_stopped_by_an_open_run(self):
        self.install_t3([("scratch-1", "change", "running", "scratch run")])
        (self.author / "dot_t3/workflows").mkdir(parents=True, exist_ok=True)
        self.write("dot_a", "two\n")
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, "--whole-commit", "--leave-pending", "~/" + self.WF)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.read_or_none(self.WF)), ("two\n", None))

    def test_an_open_vouch_run_stops_a_workflow_apply_too(self):
        self.install_t3([("v1", "vouch", "waiting", "vouch run"), ("v2", "vouch", "paused", None)])   # a paused run with no title, as t3 prints one
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, self.WF, "--dry-run")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run v1  workflow vouch  status waiting  title vouch run", r.stdout)
        self.assertIn("run v2  workflow vouch  status paused  title (none)", r.stdout)
        self.assertEqual((self.checkout(), self.log()[-1]["open_runs"]), (self.base, ["v1", "v2"]))

    def read_or_none(self, name):
        return self.read(name) if (self.home / name).exists() else None

    def test_a_commit_that_changes_no_workflow_file_is_not_stopped_while_runs_are_open(self):
        self.install_t3([("scratch-1", "change", "running", "scratch run")])
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.read(".a"), self.log()[-1]["outcome"]), ("two\n", "applied"))
        self.assertEqual(self.t3_calls(), [])   # t3 is not asked when no workflow file is in the commit

    def test_a_commit_that_changes_no_workflow_file_applies_even_when_t3_is_broken(self):
        self.install_t3([], mode="fail")
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.read(".a"), "two\n")

    def test_an_unreadable_t3_stops_the_workflow_apply_and_moves_and_applies_nothing(self):
        if shutil.which("t3", path="/usr/bin:/bin"):
            self.skipTest("a t3 is installed in /usr/bin or /bin, so it cannot be missing for this test")
        change = self.workflow_commit("change.ts")
        cases = (("missing", None, {"PATH": "%s:/usr/bin:/bin" % self.bin}), ("exits non-zero", "fail", {}), ("prints what is not JSON", "garbage", {}),
                 ("prints an object, not a list", "object", {}), ("lists one page and says more runs follow", "more", {}))
        for name, mode, env in cases:
            with self.subTest(name):
                if mode is None:
                    (self.bin / "t3").unlink(missing_ok=True)
                else:
                    self.install_t3([("scratch-1", "change", "running", "scratch run")], mode=mode)
                r = self.apply("--contains", change, self.WF, "--allow-open-run", "scratch-1", **env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual((self.log()[-1]["outcome"], self.checkout(), self.read_or_none(self.WF)), ("t3-error", self.base, None), r.stdout + r.stderr)

    def test_a_partial_override_names_the_run_still_open_and_a_run_that_is_not_open_is_noted_not_allowed(self):
        self.install_t3([("r1", "change", "running", "first"), ("r2", "merge-gate", "waiting", "second")])
        change = self.workflow_commit("change.ts")
        r = self.apply("--contains", change, self.WF, "--allow-open-run", "r1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run r2  workflow merge-gate  status waiting  title second", r.stdout)
        self.assertNotIn("run r1  workflow", r.stdout)   # r1 is overridden, so it is not named as a stop
        self.assertIn("  dotfiles-apply --allow-open-run r2 --contains %s %s --allow-open-run r1" % (change, self.WF), r.stdout)
        refused = self.log()[-1]
        self.assertEqual((refused["outcome"], refused["open_runs"], refused["allowed_runs"]), ("open-runs", ["r2"], ["r1"]))
        r = self.apply("--contains", change, self.WF, "--allow-open-run", "r1", "--allow-open-run", "r2", "--allow-open-run", "gone")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("--allow-open-run gone: no open change, merge-gate or vouch run has that id, so it is ignored", r.stdout)
        applied = self.log()[-1]
        self.assertEqual((applied["outcome"], applied["open_runs"], applied["allowed_runs"]), ("applied", [], ["r1", "r2"]))
        self.assertEqual(self.read(self.WF), "v2\n")

    def test_a_pending_workflow_file_at_the_tested_commit_stops_on_open_runs_and_applies_nothing(self):
        self.install_t3([("mg-1", "merge-gate", "running", "merge run")])
        change = self.workflow_commit("merge-gate.ts")
        subprocess.run(["git", "-C", str(self.src), "pull", "--ff-only", "-q"], check=True)   # the checkout is already at the tested commit
        self.assertEqual(self.checkout(), change)
        r = self.apply("--contains", change, ".t3/workflows/merge-gate.ts")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("run mg-1  workflow merge-gate  status running  title merge run", r.stdout)
        self.assertIsNone(self.read_or_none(".t3/workflows/merge-gate.ts"))
        self.assertEqual(self.log()[-1]["outcome"], "open-runs")

    def test_an_empty_allow_open_run_is_wrong_usage(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                r = self.apply("--contains", self.base, "--allow-open-run", value)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual((self.log()[-1]["outcome"], self.gate_calls()), ("usage", []))

    # --- --wake-when-installed: push alarm inside dotfiles-apply ----------------------------------------------------------------------

    def install_gh(self, state, commit=None):
        self.install("gh", "#!/bin/sh\necho \"$*\" >> '%s'\necho '%s'\n" % (
            self.tmp / "gh.log", json.dumps({"state": state, "mergeCommit": commit and {"oid": commit}})))

    def install_t3_send(self, mode="ok", fail_threads=()):
        sends_log = self.tmp / "t3-sends.jsonl"
        t3_home = self.tmp / "t3-home"
        db = t3_home / "userdata/statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        if not db.exists():
            make_db(db).close()
        self.env["T3CODE_HOME"] = str(t3_home)
        self.install("t3", """#!%s
import json, os, sqlite3, sys
sys.path.insert(0, %r)
from sqlite_fixture import add_message
args = sys.argv[1:]
if len(args) == 4 and args[:2] == ["thread", "send"] and args[3] == "-":
    thread = args[2]
    text = sys.stdin.read()
    mode = %r
    fail_threads = set(%r)
    if mode == "unreachable":
        sys.stderr.write("Could not reach the T3 Code server\\n")
        sys.exit(1)
    if thread in fail_threads:
        sys.stderr.write("Thread not found: " + thread + "\\n")
        sys.exit(1)
    with open(%r, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"thread": thread, "text": text}) + "\\n")
    conn = sqlite3.connect(%r)
    add_message(conn, thread, "msg-wake", "user", "2026-12-25T00:00:00Z", text)
    conn.commit()
    conn.close()
    sys.exit(0)
sys.stderr.write("unexpected t3 args: " + repr(args) + "\\n")
sys.exit(2)
""" % (sys.executable, str(ROOT / "tests/fleet-view"), mode, list(fail_threads), str(sends_log), str(db)))
        return sends_log

    def wakes_log(self):
        path = self.state / "wakes.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def waiters(self):
        path = self.state / "waiters.json"
        return json.loads(path.read_text()) if path.exists() else []

    def t3_sends(self):
        path = self.tmp / "t3-sends.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_wake_when_installed_wakes_thread_when_change_is_applied(self):
        self.install_t3_send()
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        self.install_gh("MERGED", change)
        r = self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("will wake lead-1 when #12", r.stdout)
        self.assertEqual(self.log(), [])   # apply log stays pure for readers like agent-host-sync
        self.assertEqual([(w["thread"], w["asked"], w["commit"]) for w in self.waiters()], [("lead-1", "#12", change)])
        self.assertEqual((self.wakes_log()[-1]["action"], self.wakes_log()[-1]["outcome"]), ("wake-when-installed", "waiting"))
        # Registering the same wait twice is idempotent; a dry run or refused apply wakes nobody.
        self.assertEqual(self.apply("--wake-when-installed", "#12", T3CODE_THREAD_ID="lead-1").returncode, 0)
        self.assertEqual(len(self.waiters()), 1)
        self.assertEqual(self.apply("--contains", change, "--dry-run").returncode, 0)
        self.assertEqual(self.t3_sends(), [])
        # Installing the change wakes the waiting thread immediately and clears waiters.json.
        r = self.apply("--contains", change, ".a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.log()[-1]["still_pending"], ["~/20_always.sh"])
        self.assertEqual(self.waiters(), [])
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["thread"], "lead-1")
        self.assertIn("#12 (%s) is installed here" % change[:12], sends[0]["text"])
        self.assertIn("[dotfiles-wake-", sends[0]["text"])
        self.assertEqual((self.wakes_log()[-1]["action"], self.wakes_log()[-1]["outcome"]), ("wake", "sent"))

    def test_wake_when_installed_reports_already_installed_and_sets_no_waiter(self):
        self.install_t3_send()
        self.write("dot_a", "two\n")
        change = self.commit("change")
        self.set_green(change)
        self.install_gh("MERGED", change)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        for arg in ("12", "#12", change[:12]):
            r = self.apply("--wake-when-installed", arg, T3CODE_THREAD_ID="lead-1")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("is already installed here", r.stdout)
            self.assertEqual(self.waiters(), [])
            self.assertEqual(self.wakes_log()[-1]["outcome"], "already-installed")
        self.assertEqual(self.t3_sends(), [])

    def test_wake_when_installed_refuses_open_closed_branch_commit_and_bad_usage(self):
        # Open and closed PRs are refused with clear guidance.
        self.install_gh("OPEN")
        r = self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"], self.wakes_log()[-1]["asked"]), (1, "not-merged", "12"))
        self.assertIn("watch_pull_request", r.stdout)
        self.install_gh("CLOSED")
        r = self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"]), (1, "closed"))
        # A branch commit merged by a non-ff merge is NOT on origin/main's first-parent history and is refused.
        subprocess.run(["git", "-C", str(self.author), "checkout", "-qb", "side"], check=True)
        self.write("dot_a", "side1\n")
        subprocess.run(["git", "-C", str(self.author), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "commit", "-qm", "side1"], check=True, capture_output=True)
        side_sha = self.rev("HEAD", self.author)
        subprocess.run(["git", "-C", str(self.author), "checkout", "-q", "main"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "merge", "--no-ff", "-qm", "merge side", "side"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.author), "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
        r = self.apply("--wake-when-installed", side_sha, T3CODE_THREAD_ID="lead-1")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"]), (1, "not-on-main"))
        # Missing thread id and bad flag combinations are wrong usage (exit 2) and never apply anything.
        r = self.apply("--wake-when-installed", "12")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"]), (2, "usage"))
        for bad in (["--wake-when-installed", ""], ["--wake-when-installed", "main"], ["--wake-when-installed", "12", ".a"],
                    ["--dry-run", "--wake-when-installed=12"], ["--wake-when-installed", "11", "--wake-when-installed", "12"],
                    ["--deliver-wakes", "--dry-run"]):
            with self.subTest(bad=bad):
                r = self.apply(*bad, T3CODE_THREAD_ID="lead-1")
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.log(), [])

    def test_partial_install_leaving_changed_file_holds_wake_and_unrelated_left_file_does_not(self):
        self.install_t3_send()
        self.write("dot_a", "two\n")
        self.write("dot_b", "two\n")
        change = self.commit("change both")
        self.set_green(change)
        self.install_gh("MERGED", change)
        self.assertEqual(self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1").returncode, 0)
        # Apply .b while leaving .a pending: .a was changed by #12, so lead-1 must NOT wake yet.
        self.assertEqual(self.apply("--contains", change, ".b", "--leave-pending", ".a").returncode, 0)
        self.assertEqual(self.log()[-1]["still_pending"], ["~/.a", "~/20_always.sh"])
        self.assertEqual(self.t3_sends(), [])
        self.assertEqual(len(self.waiters()), 1)
        # Apply .a (also naming an already-current path and an always-run script in --leave-pending): wakes lead-1!
        self.assertEqual(self.apply("--contains", change, ".a", "--leave-pending", ".b", "--leave-pending", "20_always.sh").returncode, 0)
        self.assertEqual(self.log()[-1]["still_pending"], ["~/20_always.sh"])
        self.assertEqual(len(self.t3_sends()), 1)
        self.assertEqual(self.waiters(), [])

    def test_indirect_template_change_holds_wake_without_running_read_source_hook(self):
        self.install_t3_send()
        # Install a valid repository pre-read hook that creates a marker if ever executed by changed_by.
        marker = self.tmp / "hook-ran"
        hook_script = self.author / ".install-password-manager.sh"
        hook_script.write_text("#!/bin/sh\necho ran >> '%s'\n" % marker)
        hook_script.chmod(0o755)
        self.write(".chezmoidata.yaml", "tool: one\n")
        self.write("dot_c.tmpl", "{{ .tool }}\n")
        setup = self.commit("setup template")
        self.set_green(setup)
        self.assertEqual(self.apply("--contains", setup, ".c").returncode, 0)
        self.config(extra='hooks:\n  read-source-state:\n    pre:\n      command: "%s"\n' % (self.src / ".install-password-manager.sh"))
        # Change .chezmoidata.yaml (indirectly changing .c) and dot_b.
        self.write(".chezmoidata.yaml", "tool: two\n")
        self.write("dot_b", "two\n")
        change = self.commit("indirect change")
        self.set_green(change)
        self.install_gh("MERGED", change)
        self.assertEqual(self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1").returncode, 0)
        marker.unlink(missing_ok=True)
        # Apply only .b leaving .c pending: .c changed indirectly, so lead-1 must stay waiting.
        self.assertEqual(self.apply("--contains", change, ".b", "--leave-pending", ".c").returncode, 0)
        self.assertEqual(self.t3_sends(), [])
        self.assertEqual(len(self.waiters()), 1)
        # Registration check while .c is still pending must NOT run the pre-read hook!
        marker.unlink(missing_ok=True)
        self.assertEqual(self.apply("--wake-when-installed", "12", T3CODE_THREAD_ID="lead-1").returncode, 0)
        self.assertFalse(marker.exists(), "changed_by must never run hooks.read-source-state")
        # Apply .c -> wakes lead-1!
        self.assertEqual(self.apply("--contains", change, ".c").returncode, 0)
        self.assertEqual(len(self.t3_sends()), 1)

    def test_later_edit_and_later_added_file_do_not_stall_an_earlier_change(self):
        self.install_t3_send()
        self.write("dot_a", "v2\n")
        m1 = self.commit("m1")
        self.set_green(m1)
        # Install m1 completely.
        self.assertEqual(self.apply("--contains", m1, ".a").returncode, 0)
        # Later commit m2 edits .a again AND adds a new file .future, then installs .b leaving .a and .future pending.
        self.write("dot_a", "v3\n")
        self.write("dot_b", "v2\n")
        self.write("dot_future", "new\n")
        m2 = self.commit("m2")
        self.set_green(m2)
        self.assertEqual(self.apply("--contains", m2, ".b", "--leave-pending", ".a", "--leave-pending", ".future").returncode, 0)
        # m1 is STILL already installed (monotonic intersection remembers the earlier clean install of m1).
        r = self.apply("--wake-when-installed", m1, T3CODE_THREAD_ID="lead-1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("is already installed here", r.stdout)
        # m2 is NOT installed yet because .a and .future changed in m2 and remain pending.
        r = self.apply("--wake-when-installed", m2, T3CODE_THREAD_ID="lead-2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("will wake lead-2", r.stdout)
        # Now test a brand-new commit m3 (editing only .b) applied while .future (from m2, absent in m3's unrelated file) is left pending:
        # Actually test m1_only applied first at m2 where .a IS applied and .future (absent on both sides of m1) is left pending!
        self.write("dot_b", "v3\n")
        m3 = self.commit("m3")
        self.set_green(m3)
        self.assertEqual(self.apply("--wake-when-installed", m3, T3CODE_THREAD_ID="lead-3").returncode, 0)
        self.assertEqual(self.apply("--contains", m3, ".b", "--leave-pending", ".a", "--leave-pending", ".future").returncode, 0)
        # m3 only changed .b, not .a or .future -> lead-3 wakes immediately while lead-2 still waits!
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-3"])
        self.assertEqual([w["thread"] for w in self.waiters()], ["lead-2"])
        # Also verify a file absent on both sides of an earlier commit does not block it when applied at a later commit.
        self.write("dot_a", "v4\n")
        m4 = self.commit("m4")
        self.write("dot_only_in_m5", "hi\n")
        m5 = self.commit("m5")
        self.set_green(m5)
        self.assertEqual(self.apply("--wake-when-installed", m4, T3CODE_THREAD_ID="lead-4").returncode, 0)
        self.assertEqual(self.apply("--contains", m5, ".a", ".future", "--leave-pending", ".only_in_m5").returncode, 0)
        self.assertIn("lead-4", [s["thread"] for s in self.t3_sends()])
        self.assertIn("lead-2", [s["thread"] for s in self.t3_sends()])

    def test_broken_template_holds_wake_until_applied_and_root_commit_works(self):
        self.install_t3_send()
        # Root commit (no ^1 parent): path-only leaves 20_always.sh unrun (changed_by sees absent -> managed and holds), whole-commit installs it.
        self.write("dot_a", "v1b\n")
        c2 = self.commit("c2")
        self.set_green(c2)
        self.assertEqual(self.apply("--contains", c2, ".a").returncode, 0)
        r = self.apply("--wake-when-installed", self.base, T3CODE_THREAD_ID="lead-root")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("will wake lead-root", r.stdout)
        self.write("dot_a", "v1c\n")
        c3 = self.commit("c3")
        self.set_green(c3)
        self.assertEqual(self.apply("--contains", c3, "--whole-commit").returncode, 0)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-root"])
        r = self.apply("--wake-when-installed", self.base, T3CODE_THREAD_ID="lead-root")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("is already installed here", r.stdout)
        # Broken template in commit^1 makes dump fail -> conservatively holds wake until the pending path is applied.
        self.write(".chezmoidata.yaml", "tool: [\n")
        self.write("dot_c.tmpl", "{{ .tool }}\n")
        self.commit("broken")
        self.write("dot_b", "two\n")
        change = self.commit("while-broken")
        self.write(".chezmoidata.yaml", "tool: ok\n")
        good = self.commit("fixed")
        self.set_green(good)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-b").returncode, 0)
        self.assertEqual(self.apply("--contains", good, ".b", "--leave-pending", ".c").returncode, 0)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-root"])
        # Because .chezmoidata.yaml is broken at `change`, no target can be proven unchanged until all pending targets (including 20_always.sh) are applied.
        self.assertEqual(self.apply("--contains", good, "--whole-commit").returncode, 0)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-root", "lead-b"])

    def test_unreachable_t3_retains_due_waiters_and_deliver_wakes_coalesces_and_drops_permanent_refusal(self):
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "two\n")
        m1 = self.commit("m1")
        self.write("dot_b", "two\n")
        m2 = self.commit("m2")
        self.set_green(m2)
        self.assertEqual(self.apply("--wake-when-installed", m1, T3CODE_THREAD_ID="lead-1").returncode, 0)
        self.assertEqual(self.apply("--wake-when-installed", m2, T3CODE_THREAD_ID="lead-1").returncode, 0)
        self.assertEqual(self.apply("--wake-when-installed", m2, T3CODE_THREAD_ID="gone-thread").returncode, 0)
        # Apply succeeds even when T3 is unreachable; waiters remain in waiters.json (with no cached `due` flag) for retry.
        r = self.apply("--contains", m2, ".a", ".b")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.waiters()), 3)
        self.assertTrue(all("due" not in w and w.get("id") for w in self.waiters()))
        self.assertTrue(all(row["outcome"] == "retry" for row in self.wakes_log()[-3:]))
        # T3 comes back; gone-thread is refused permanently, lead-1 gets ONE coalesced wake for both commits.
        self.install_t3_send(mode="ok", fail_threads=("gone-thread",))
        r = self.apply("--deliver-wakes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.waiters(), [])
        sends = self.t3_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["thread"], "lead-1")
        self.assertIn(m1[:12], sends[0]["text"])
        self.assertIn(m2[:12], sends[0]["text"])
        outcomes = {(row["thread"], row["outcome"]) for row in self.wakes_log() if row["action"] == "wake" and row["outcome"] != "retry"}
        self.assertEqual(outcomes, {("lead-1", "sent"), ("gone-thread", "failed")})

    def test_compose_merge_commit_sha_is_accepted_while_branch_commit_is_refused(self):
        self.install_t3_send()
        # Simulate a land batch: side branch commit -> Compose #42 merge -> outer integration merge onto main.
        subprocess.run(["git", "-C", str(self.author), "checkout", "-qb", "pr42"], check=True)
        self.write("dot_a", "pr42\n")
        subprocess.run(["git", "-C", str(self.author), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "commit", "-qm", "work on pr42"], check=True, capture_output=True)
        branch_sha = self.rev("HEAD", self.author)
        subprocess.run(["git", "-C", str(self.author), "checkout", "-qb", "train", "main"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "merge", "--no-ff", "-qm", "Compose #42", "pr42"], check=True, capture_output=True)
        compose_sha = self.rev("HEAD", self.author)
        subprocess.run(["git", "-C", str(self.author), "checkout", "-q", "main"], check=True)
        subprocess.run(["git", "-C", str(self.author), *GIT[1:], "merge", "--no-ff", "-qm", "Merge pull request #99", "train"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.author), "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
        main_sha = self.rev("HEAD", self.author)
        self.set_green(main_sha)
        # Branch commit inside the PR is still refused; Compose #42 merge commit is accepted and wakes on install.
        r = self.apply("--wake-when-installed", branch_sha, T3CODE_THREAD_ID="lead-bad")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"]), (1, "not-on-main"))
        r = self.apply("--wake-when-installed", compose_sha, T3CODE_THREAD_ID="lead-42")
        self.assertEqual((r.returncode, self.wakes_log()[-1]["outcome"]), (0, "waiting"))
        self.assertEqual(self.apply("--contains", main_sha, ".a").returncode, 0)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-42"])

    def test_editing_an_always_run_script_holds_wake_until_a_whole_commit_runs_it(self):
        self.install_t3_send()
        self.write("dot_a", "v2\n")
        self.write("dot_b", "v2\n")
        self.write("run_after_20_always.sh", "#!/bin/sh\necho ran >> \"$HOME/always-v2\"\n")
        change = self.commit("edit always script")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-s").returncode, 0)
        # Path-only apply of .a and .b installs all ordinary files without running 20_always.sh -> still_pending includes ~/20_always.sh -> waiter holds!
        self.assertEqual(self.apply("--contains", change, ".a", ".b").returncode, 0)
        self.assertIn("~/20_always.sh", self.log()[-1]["still_pending"])
        self.assertIsNone(self.read_or_none("always-v2"))
        self.assertEqual(self.t3_sends(), [])
        # A subsequent whole-commit apply at the SAME commit ACTUALLY runs 20_always.sh, clears still_pending, and wakes lead-s!
        self.assertEqual(self.apply("--contains", change, "--whole-commit").returncode, 0)
        self.assertEqual(self.read("always-v2"), "ran\n")
        self.assertEqual(self.log()[-1]["still_pending"], [])
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-s"])
        # Naming an always-run script directly on a path-only apply also runs it and wakes a waiting lead!
        self.write("run_after_20_always.sh", "#!/bin/sh\necho ran >> \"$HOME/always-v3\"\n")
        change2 = self.commit("edit always script only")
        self.set_green(change2)
        self.assertEqual(self.apply("--wake-when-installed", change2, T3CODE_THREAD_ID="lead-s2").returncode, 0)
        self.assertEqual(self.apply("--contains", change2, ".a").returncode, 0)
        self.assertIsNone(self.read_or_none("always-v3"))
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-s"])
        self.assertEqual(self.apply("--contains", change2, "20_always.sh").returncode, 0)
        self.assertEqual(self.read("always-v3"), "ran\n")
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-s", "lead-s2"])

    def test_legacy_log_rows_distinguish_whole_nothing_to_do_and_path_only_needed_scripts(self):
        self.install_t3_send()
        # Case 1 (told too early): legacy path-only row + legacy whole nothing-to-do row (no still_pending) must NOT clear a non-needed always-run script.
        self.write("dot_a", "v2\n")
        self.write("run_after_21_link_skills_and_refresh_seat_files.sh", "#!/bin/sh\necho ran >> \"$HOME/always-legacy\"\n")
        change = self.commit("edit non-needed always script")
        self.set_green(change)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        legacy_path = self.log()[-1]
        legacy_path.pop("still_pending", None)
        legacy_path["left"] = []
        legacy_path["whole"] = False
        legacy_whole_noop = dict(legacy_path, whole=True, outcome="nothing-to-do", paths=[], requested=[], left=[])
        (self.state / "log.jsonl").write_text(json.dumps(legacy_path) + "\n" + json.dumps(legacy_whole_noop) + "\n")
        r = self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-leg")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("will wake lead-leg", r.stdout)
        # Case 2 (whole + applied legacy row): old apply_whole ran every always-run script, so it clears the change immediately.
        legacy_whole_applied = dict(legacy_path, whole=True, outcome="applied", paths=["~/.a"], requested=[], left=[])
        (self.state / "log.jsonl").write_text(json.dumps(legacy_whole_applied) + "\n")
        r_full = self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-leg-full")
        self.assertEqual(r_full.returncode, 0, r_full.stdout + r_full.stderr)
        self.assertIn("is already installed", r_full.stdout)
        # Case 3 (left waiting): legacy path-only row for schedule-approvals.yaml ran NEEDED_SCRIPTS 98_t3_nightly_systemd.sh.
        (self.author / "dot_config/agent-harness").mkdir(parents=True, exist_ok=True)
        self.write("dot_config/agent-harness/schedule-approvals.yaml", "t3-nightly: on\n")
        self.write("run_after_98_t3_nightly_systemd.sh", "#!/bin/sh\necho nightly >> \"$HOME/nightly-ran\"\n")
        change_n = self.commit("edit nightly config and needed script")
        self.set_green(change_n)
        self.assertEqual(self.apply("--contains", change_n, ".config/agent-harness/schedule-approvals.yaml").returncode, 0)
        legacy_needed = self.log()[-1]
        legacy_needed.pop("still_pending", None)
        legacy_needed["left"] = []
        legacy_needed["whole"] = False
        (self.state / "log.jsonl").write_text(json.dumps(legacy_needed) + "\n")
        r_needed = self.apply("--wake-when-installed", change_n, T3CODE_THREAD_ID="lead-needed")
        self.assertEqual(r_needed.returncode, 0, r_needed.stdout + r_needed.stderr)
        self.assertIn("is already installed", r_needed.stdout)

    def test_always_run_script_stderr_warning_is_forwarded_and_logged(self):
        self.install_t3_send()
        self.write("dot_a", "v2\n")
        self.write("run_after_05_provision_ssh_keys.sh", "#!/bin/sh\necho 'warn: key fingerprint mismatch' >&2\n")
        change = self.commit("stderr warning script")
        self.set_green(change)
        # Path-only apply of .a first, then name the script directly.
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        r_named = self.apply("--contains", change, "05_provision_ssh_keys.sh")
        self.assertEqual(r_named.returncode, 0, r_named.stdout + r_named.stderr)
        self.assertIn("warn: key fingerprint mismatch", r_named.stderr)
        self.assertIn("a script ran", r_named.stdout)
        self.assertIn("warn: key fingerprint mismatch", " ".join(self.log()[-1].get("scripts", [])))
        # Whole-commit apply with nothing pending also forwards stderr and records it.
        r_whole = self.apply("--contains", change, "--whole-commit")
        self.assertEqual(r_whole.returncode, 0, r_whole.stdout + r_whole.stderr)
        self.assertIn("warn: key fingerprint mismatch", r_whole.stderr)
        self.assertIn("a script ran", r_whole.stdout)
        self.assertIn("warn: key fingerprint mismatch", " ".join(self.log()[-1].get("scripts", [])))

    def test_concurrent_rollback_holds_lock_across_disk_write_and_log(self):
        import time
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-rb-race").returncode, 0)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        self.assertEqual(self.read(".a"), "v2\n")
        # Prepare following-host rollback to base.
        t3_state = self.home / ".t3/runtime/service-state.json"
        t3_state.parent.mkdir(parents=True, exist_ok=True)
        t3_state.write_text(json.dumps({"update": {"status": "none"}}))
        kept = self.home / ".local/state/agent-host/dotfiles-commit"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(self.base + "\n")
        # Wrap dotfiles-update so it signals AFTER writing v1 back to disk and pauses briefly before dotfiles-apply writes log.jsonl.
        wrote_flag = self.tmp / "rollback-wrote-disk"
        release_flag = self.tmp / "rollback-release"
        self.install("dotfiles-update", f"""#!/bin/sh
python3 "{UPDATE}" "$@"
rc=$?
touch "{wrote_flag}"
i=0
while [ ! -f "{release_flag}" ] && [ "$i" -lt 60 ]; do
  sleep 0.05
  i=$((i + 1))
done
exit $rc
""")
        self.install_t3_send(mode="ok")
        env = dict(self.env)
        rb_proc = subprocess.Popen([sys.executable, str(SCRIPT), "--kept-commit"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 15
            while not wrote_flag.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(wrote_flag.exists(), "rollback did not reach post-write pause")
            self.assertEqual(self.read(".a"), "one\n")   # disk is already rolled back before log.jsonl is written
            # Spawn concurrent --deliver-wakes and --wake-when-installed while rollback has written disk but not logged yet.
            deliver_proc = subprocess.Popen([sys.executable, str(SCRIPT), "--deliver-wakes"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            reg_proc = subprocess.Popen([sys.executable, str(SCRIPT), "--wake-when-installed", change], env={**env, "T3CODE_THREAD_ID": "lead-rb-new"}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.25)
            release_flag.write_text("go\n")
            rb_out, rb_err = rb_proc.communicate(timeout=20)
            del_out, del_err = deliver_proc.communicate(timeout=20)
            reg_out, reg_err = reg_proc.communicate(timeout=20)
        finally:
            release_flag.write_text("go\n")
            if rb_proc.poll() is None:
                rb_proc.wait(timeout=10)
        self.assertEqual(rb_proc.returncode, 0, rb_out + rb_err)
        self.assertEqual(deliver_proc.returncode, 0, del_out + del_err)
        self.assertEqual(reg_proc.returncode, 0, reg_out + reg_err)
        self.assertEqual(self.t3_sends(), [], "deliver-wakes must not wake a lead after rollback overwrote disk")
        self.assertIn("will wake lead-rb-new", reg_out)
        self.assertNotIn("already installed", reg_out)
        # Reverse interleaving: re-install v2 (unreachable), then start --deliver-wakes first and pause inside t3 while --kept-commit starts.
        # Because --kept-commit acquires waiters_lock before touching disk, .a MUST still be v2 while t3 sends the wake.
        self.install("dotfiles-update", '#!/bin/sh\nexec python3 "%s" "$@"\n' % UPDATE)
        kept.unlink()
        self.install_t3_send(mode="unreachable")
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        self.assertEqual(self.read(".a"), "v2\n")
        kept.write_text(self.base + "\n")
        sending_flag = self.tmp / "t3-sending"
        t3_release = self.tmp / "t3-release"
        disk_during_send = self.tmp / "disk-during-send"
        sends_log = self.tmp / "t3-sends.jsonl"
        self.install("t3", f"""#!{sys.executable}
import json, pathlib, sys, time
thread = sys.argv[3]
text = sys.stdin.read()
pathlib.Path({str(sending_flag)!r}).write_text("sending\\n")
deadline = time.time() + 10
while not pathlib.Path({str(t3_release)!r}).exists() and time.time() < deadline:
    time.sleep(0.02)
pathlib.Path({str(disk_during_send)!r}).write_text(pathlib.Path({str(self.home / ".a")!r}).read_text())
with open({str(sends_log)!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"thread": thread, "text": text}}) + "\\n")
""")
        del_proc2 = subprocess.Popen([sys.executable, str(SCRIPT), "--deliver-wakes"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        rb_proc2 = None
        try:
            deadline = time.time() + 15
            while not sending_flag.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(sending_flag.exists(), "deliver-wakes did not reach t3 send")
            rb_proc2 = subprocess.Popen([sys.executable, str(SCRIPT), "--kept-commit"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(0.35)
            t3_release.write_text("go\n")
            d2_out, d2_err = del_proc2.communicate(timeout=20)
            r2_out, r2_err = rb_proc2.communicate(timeout=20)
        finally:
            t3_release.write_text("go\n")
            if del_proc2.poll() is None:
                del_proc2.wait(timeout=10)
            if rb_proc2 is not None and rb_proc2.poll() is None:
                rb_proc2.wait(timeout=10)
        self.assertEqual(del_proc2.returncode, 0, d2_out + d2_err)
        self.assertEqual(rb_proc2.returncode, 0, r2_out + r2_err)
        self.assertEqual(disk_during_send.read_text(), "v2\n")   # rollback waited until wake delivery finished
        self.assertEqual(self.read(".a"), "one\n")               # rollback completed right after

    def test_rollback_before_retry_does_not_wake_for_rolled_back_change(self):
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-rb").returncode, 0)
        # Install v2 while T3 is unreachable -> waiter remains in waiters.json.
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        self.assertEqual(len(self.waiters()), 1)
        # Following host rolls back to base before delivery succeeds.
        t3_state = self.home / ".t3/runtime/service-state.json"
        t3_state.parent.mkdir(parents=True, exist_ok=True)
        t3_state.write_text(json.dumps({"update": {"status": "none"}}))
        kept = self.home / ".local/state/agent-host/dotfiles-commit"
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(self.base + "\n")
        self.assertEqual(self.apply("--kept-commit").returncode, 0)
        # T3 comes back up: --deliver-wakes re-evaluates is_installed and MUST NOT wake lead-rb!
        self.install_t3_send(mode="ok")
        self.assertEqual(self.apply("--deliver-wakes").returncode, 0)
        self.assertEqual(self.t3_sends(), [])
        self.assertEqual(len(self.waiters()), 1)

    def test_mid_batch_rollback_prevents_waking_remaining_threads(self):
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-1").returncode, 0)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-2").returncode, 0)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        # Stub t3: while waking lead-1, append a rollback apply row (commit = base) to log.jsonl.
        # Because deliver_wakes re-checks is_installed per thread, lead-2 MUST NOT be woken!
        sends_log = self.tmp / "t3-sends.jsonl"
        apply_log = self.state / "log.jsonl"
        self.install("t3", f"""#!{sys.executable}
import json, sys
thread = sys.argv[3]
text = sys.stdin.read()
with open({str(sends_log)!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"thread": thread, "text": text}}) + "\\n")
if thread == "lead-1":
    with open({str(apply_log)!r}, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"action": "apply", "commit": {self.base!r}, "dry_run": False, "exit": 0, "still_pending": [], "ts": "2026-12-25T01:00:00Z"}}) + "\\n")
""")
        self.assertEqual(self.apply("--deliver-wakes").returncode, 0)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-1"])
        self.assertEqual([w["thread"] for w in self.waiters()], ["lead-2"])

    def test_unreadable_t3_db_holds_retry_after_prior_attempt_to_avoid_duplicate_wake(self):
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-u").returncode, 0)
        # First delivery attempt fails (unreachable) and marks the waiter `attempted: True`.
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        self.assertTrue(self.waiters()[0].get("attempted"))
        # Simulate an unreadable/corrupt T3 SQLite database AND a missing T3CODE_HOME DB on retry: neither sends a duplicate wake!
        bad_db = self.tmp / "corrupt.sqlite"
        bad_db.write_text("not a sqlite database")
        self.install_t3_send(mode="ok")
        self.assertEqual(self.apply("--deliver-wakes", ASK_OWNER_T3_DB=str(bad_db)).returncode, 0)
        self.assertEqual(self.apply("--deliver-wakes", T3CODE_HOME=str(self.tmp / "missing-t3-home")).returncode, 0)
        self.assertEqual(self.t3_sends(), [])
        self.assertEqual(len(self.waiters()), 1)
        wake_row = [row for row in self.wakes_log() if row["action"] == "wake"][-1]
        self.assertEqual(wake_row["outcome"], "retry")
        self.assertIn("unreadable", wake_row["reason"])

    def test_t3_message_record_prevents_duplicate_wake_and_mid_batch_progress_is_persisted(self):
        self.install_t3_send(mode="unreachable")
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-dup").returncode, 0)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-other").returncode, 0)
        waiters = self.waiters()
        dup_id = next(w["id"] for w in waiters if w["thread"] == "lead-dup")
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        # Put lead-dup's marker into a real scratch T3 SQLite DB (simulating a send T3 accepted before timing out).
        db = self.tmp / "statev2.sqlite"
        conn = make_db(db)
        add_message(conn, "mcp:lead-dup", "msg-dup", "user", "2026-12-25T00:00:00Z", f"[dotfiles-apply] installed [dotfiles-wake-{dup_id}]")
        conn.commit()
        conn.close()
        # Deliver with T3 up for lead-other only: lead-dup is confirmed via DB with NO send, lead-other gets 1 send.
        self.install_t3_send(mode="ok")
        r = self.apply("--deliver-wakes", ASK_OWNER_T3_DB=str(db))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([s["thread"] for s in self.t3_sends()], ["lead-other"])
        self.assertEqual(self.waiters(), [])

    def test_deliver_wakes_reports_filesystem_failure_with_nonzero_exit_and_failed_log(self):
        self.install_t3_send()
        self.write("dot_a", "v2\n")
        change = self.commit("v2")
        self.set_green(change)
        self.assertEqual(self.apply("--wake-when-installed", change, T3CODE_THREAD_ID="lead-err").returncode, 0)
        self.assertEqual(self.apply("--contains", change, ".a").returncode, 0)
        # Re-add a waiter and make waiters.json a directory so save_waiters fails loudly on os.replace/unlink.
        self.state.mkdir(parents=True, exist_ok=True)
        wpath = self.state / "waiters.json"
        wpath.write_text(json.dumps([{"id": "abc", "thread": "lead-err", "asked": change, "commit": change, "created_at": "2026-12-25T00:00:00Z"}]))
        # Use a t3 stub that replaces waiters.json with a directory during send so save_waiters raises IsADirectoryError.
        self.install("t3", f"""#!{sys.executable}
import os, sys
os.unlink({str(wpath)!r})
os.mkdir({str(wpath)!r})
sys.exit(0)
""")
        r = self.apply("--deliver-wakes")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.wakes_log()[-1]["outcome"], "failed")
        os.rmdir(wpath)


class InstallWindow(unittest.TestCase):
    """Pure unit tests for complete_install_row (no git or chezmoi I/O)."""

    @classmethod
    def setUpClass(cls):
        loader = importlib.machinery.SourceFileLoader("dotfiles_apply_pure", str(SCRIPT))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cls.mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.mod)

    def test_empty_window_returns_none(self):
        self.assertIsNone(self.mod.complete_install_row([], lambda _: set()))

    def test_clean_apply_returns_earliest_empty_row_without_calling_changed_fn(self):
        called = []
        r1 = {"commit": "c1", "ts": "t1"}
        r2 = {"commit": "c2", "ts": "t2"}
        got = self.mod.complete_install_row([(r1, set()), (r2, {".a"})], lambda p: called.append(p) or set())
        self.assertEqual(got, r1)
        self.assertEqual(called, [])

    def test_interleaved_partial_applies_clear_on_second_row_without_calling_changed_fn(self):
        called = []
        r1, r2 = {"commit": "c1"}, {"commit": "c2"}
        got = self.mod.complete_install_row([(r1, {".b"}), (r2, {".a"})], lambda p: called.append(p) or set())
        self.assertEqual(got, r2)
        self.assertEqual(called, [])

    def test_credits_the_apply_that_installed_the_changed_file_not_an_earlier_partial_apply(self):
        r1, r2, r3 = {"commit": "c1"}, {"commit": "c2"}, {"commit": "c3"}
        # r1 left changed .a and unrelated .u; r2 installed .a leaving .u; r3 also left .u.
        # Only .u is checked by changed_fn, and r2 (not r1, not r3) must be credited!
        seen = []
        got = self.mod.complete_install_row(
            [(r1, {".a", ".u"}), (r2, {".u"}), (r3, {".u"})],
            lambda paths: seen.append(paths) or set(),
        )
        self.assertEqual(seen, [[".u"]])
        self.assertEqual(got, r2)

    def test_changed_path_still_pending_returns_none(self):
        r1, r2 = {"commit": "c1"}, {"commit": "c2"}
        got = self.mod.complete_install_row([(r1, {".a", ".u"}), (r2, {".a"})], lambda _: {".a"})
        self.assertIsNone(got)


class VerifyDotfiles(unittest.TestCase):
    """verify_dotfiles.sh with a stub chezmoi: exit 0 when the files match, exit 1 with the drift shown when they do not."""

    def test_it_passes_on_a_match_and_fails_on_drift(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        stub = home / ".local/bin/chezmoi"
        stub.parent.mkdir(parents=True)
        for body, code, said in (("exit 0", 0, "PASS"), ('echo "drift: .zshrc"; exit 1', 1, "drift: .zshrc")):
            stub.write_text(f'#!/bin/sh\n[ "$*" = "verify --exclude=scripts" ] || exit 2\n{body}\n')
            stub.chmod(0o755)
            r = subprocess.run(["sh", str(ROOT / "dot_local/user_scripts/executable_verify_dotfiles.sh")], env={**os.environ, "HOME": str(home)}, capture_output=True, text=True)
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
            self.assertIn(said, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
