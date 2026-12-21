"""The bash_rules checks (sleep-poll, heredoc, kube context, merge, PR body, issue body, local docker, heavy jobs in the agent host pod, git stash, git in the live coordinator checkout, credential config, kubectl rollout restart of agent-host; the Loop Engine write rule has its own file, test_bash_engine_rule.py): what each refuses and what it lets through.

Most cases call bash_rules.check with a Context (pure); the profile file, the Monitor tool, fail-open and the message the Pi extension
looks for go through the real hook script in a temp copy. Nothing here writes inside the repo.
"""
import atexit
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import hooks_render  # noqa: E402
import inproc  # noqa: E402
import old_suite  # noqa: E402

_HOOK_CONTRACT_RAN = False


def _run_hook_proc(script, *args, input="", env=None, cwd=None):
    global _HOOK_CONTRACT_RAN
    if old_suite.OLD or not _HOOK_CONTRACT_RAN:
        _HOOK_CONTRACT_RAN = True
        return subprocess.run([sys.executable, str(script), *args], input=input, capture_output=True, text=True, env=env, cwd=cwd, timeout=30)
    return inproc.run_script(script, *args, input=input, env=env, cwd=cwd, isolated=False)

HOOKS = hooks_render.hooks_dir()  # the hooks folder as the work profile renders it: bash_rules.py is a template, and the work render holds every rule
sys.path.insert(0, str(HOOKS))
import bash_rules  # noqa: E402
import refuse_pattern_kill  # noqa: E402

os.environ.setdefault("AGENT_HARNESS_GUARD_LOG", os.devnull)  # the hook logs each refusal; a test run leaves no record in the real state dir

# An empty home for every context that names none, so a rule that looks under the home (the issue rule reads ~/git/coordinator/src/claims/cli.ts) never reads this machine's.
SCRATCH_HOME = tempfile.mkdtemp(prefix="bash-rules-home-")
atexit.register(shutil.rmtree, SCRATCH_HOME, ignore_errors=True)

HOMELAB = "kubernetes-admin@kubernetes"
KUBE = {"/kc/homelab": "current-context: %s\n" % HOMELAB, "/kc/other": "apiVersion: v1\ncurrent-context: example-context\n",
        "/kc/none": "apiVersion: v1\ncontexts: []\n"}


DEFAULT_PROFILE = ["personal"]  # what ctx() uses when a test names no profile; `on_work` swaps it for a class whose rules run only with a coordinator (the work profile)


def on_work(cls):
    """Run every test of cls with the work profile as the default: the coordinator's merge script, live checkout and claims command exist only there (the personal profile has none)."""
    for name in [n for n in dir(cls) if n.startswith("test")]:
        def wrap(test):
            def run(self, *args, **kw):
                before, DEFAULT_PROFILE[0] = DEFAULT_PROFILE[0], "axon-work-computer"
                try:
                    return test(self, *args, **kw)
                finally:
                    DEFAULT_PROFILE[0] = before
            run.__name__ = test.__name__
            run.__doc__ = test.__doc__
            return run
        setattr(cls, name, wrap(getattr(cls, name)))
    return cls


def ctx(profile=DEFAULT_PROFILE, tool="Bash", env=None, cwd="/work", files=None, origins=None, container=False, coordinator_repo=None, visibility=None, requires_land_review=lambda repo: False):
    files = KUBE if files is None else files
    origins = origins or {}
    profile = DEFAULT_PROFILE[0] if profile is DEFAULT_PROFILE else profile  # an explicit None is still "no profile"
    return bash_rules.Context(tool=tool, profile=profile, env={"HOME": SCRATCH_HOME, **(env or {})}, cwd=cwd, read_file=files.get,
                              origin_of=lambda directory: origins.get(directory), container=container, coordinator_repo=coordinator_repo, visibility=visibility, requires_land_review=requires_land_review)


class StateCopy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import runpy
        cls.rules = runpy.run_path(str(hooks_render.hooks_dir("personal") / "bash_rules.py"))

    def test_refuses_database_copies_and_points_to_read_only_queries(self):
        for command in (
            "cp ~/.t3/userdata/statev2.sqlite /tmp/snapshot",
            'sudo /bin/cp -a "$HOME/.t3/userdata/statev2.sqlite" .',
            "cp ~/.t3/userdata/statev2.sqlite* /tmp/x",
            "cp statev2.sqlite{,.bak}",
            "cp statev2.sqlite[-w]* /tmp/",
            "ditto ~/.t3/userdata/statev2.sqlite /tmp/snapshot",
            "rsync -- statev2.sqlite --list-only", "rsync statev2.sqlite dest", "rsync statev2.sqlite{,.bak}",
            "rsync --out-format --list-only statev2.sqlite /tmp/db",
            "rsync --out-format --exclude statev2.sqlite /tmp/db",
            "rsync --log-file --dry-run statev2.sqlite /tmp/db",
            "cat statev2.sqlite | rsync --out-format --list-only /dev/stdin /tmp/db",
            "rsync -av -- statev2.sqlite /var/tmp/",
            "rsync -a --include=statev2.sqlite --exclude='*' ~/.t3/userdata/ /tmp/snapshot/",
            "rsync -a --filter='+ statev2.sqlite' --exclude='*' src/ dest/",
            "rsync -a -f 'include statev2.sqlite' --exclude='*' src/ dest/",
            "rsync --include statev2.sqlite src/ dest/", "rsync --include-from=statev2.sqlite src/ dest/",
            "rsync --files-from statev2.sqlite src/ dest/",
            "rsync host:statev2.sqlite /tmp/x",
            "rsync -eplink host:statev2.sqlite /tmp/db", "rsync -aveplink host:statev2.sqlite /tmp/db",
            "rsync -finclude statev2.sqlite /tmp/db", "rsync -e -n statev2.sqlite /tmp/db",
            "rsync -a -- statev2.sqlite -new", "rsync -a -- statev2.sqlite --dry-run",
            "rsync -a -- --exclude statev2.sqlite /tmp/",
            "gzip -c statev2.sqlite > snapshot.gz", "gzip statev2.sqlite",
            "xz -9c statev2.sqlite > snapshot.xz", "bzip2 -k statev2.sqlite", "zstd statev2.sqlite -o snapshot.zst",
            "gzip -c statev2.sqlite | tee snapshot.gz", "gzip --stdout statev2.sqlite | dd of=snapshot.gz",
            "cat statev2.sqlite | zstd -o snapshot.zst", "gzip --to-stdout statev2.sqlite > snapshot.gz",
            "gzip -- statev2.sqlite -t",
            "zstd -oout statev2.sqlite", "zstd -qooutput statev2.sqlite",
            "gzip -Sout statev2.sqlite", "xz -Flzma statev2.sqlite",
            "split -b 1G statev2.sqlite /tmp/part", "cat statev2.sqlite | split -b 1G - /tmp/part",
            "cat statev2.sqlite | tee -a -- /tmp/db", "cat statev2.sqlite | tee > /tmp/db",
            "cat statev2.sqlite | tee | cp /dev/stdin /tmp/db", "tee < statev2.sqlite | gzip > snapshot.gz",
            "cat statev2.sqlite | cat > snapshot", "cat statev2.sqlite | cat>snapshot",
            "cat statev2.sqlite | cat other - > snapshot", "cat statev2.sqlite | dd if=/dev/stdin of=backup",
            "cat statev2.sqlite | head -c 100G > snapshot", "cat statev2.sqlite | tail -n +1 > snapshot",
            "cat statev2.sqlite | gzip > f",
            "cat statev2.sqlite | cat | cat 1>snapshot",
            "cat statev2.sqlite | sudo cat | cat &>snapshot",
            "cat statev2.sqlite | cat | env A=1 timeout 5 sudo zstd > snapshot.zst",
            "dd if=statev2.sqlite | cat | gzip | tee snapshot.gz",
            "cat statev2.sqlite | cpio",
            "echo statev2.sqlite | cpio -o > snapshot.cpio",
            r"printf '%s\0' statev2.sqlite | cpio -o0 > snapshot.cpio",
            r"printf '%s\0' other statev2.sqlite | cpio --null -o > snapshot.cpio",
            "echo statev2.sqlite | cpio -p /tmp/backup",
            "echo ./statev2.sqlite | cpio --pass-through /tmp/backup",
            "echo statev2.sqlite | rsync -a --files-from=- ./ /tmp/snapshot/",
            r"printf 'other\nstatev2.sqlite\n' | rsync -a --files-from - ./ /tmp/snapshot/",
            "cat <<EOF | cpio --create > snapshot.cpio\nother\n./statev2.sqlite\nEOF",
            "cat statev2.sqlite | split -b 1G", "cat statev2.sqlite | zip snapshot.zip -",
            "cat statev2.sqlite | cp /dev/stdin /tmp/snapshot",
            "cat statev2.sqlite | sudo rsync -a /dev/stdin /tmp/snapshot",
            "cat statev2.sqlite > snapshot",
            "head -c 100G statev2.sqlite > snapshot",
            "tail -c +1 statev2.sqlite > snapshot", "tail -c +1 statev2.sqlite | gzip > snapshot.gz",
            "pv statev2.sqlite > snapshot", "pv statev2.sqlite | gzip > snapshot.gz",
            *(f"pv {option} statev2.sqlite" for option in ("-o snapshot", "-osnapshot", "--output snapshot", "--output=snapshot")),
            "cat statev2.sqlite | pv -qo snapshot", "cat statev2.sqlite | pv --output=snapshot",
            'sqlite3 statev2.sqlite <<< ".backup snapshot"',
            'sqlite3 statev2.sqlite ".save snapshot.db"',
            "sqlite3 statev2.sqlite 0<<<'VACUUM \"main\" INTO \"snapshot\";'",
            "sqlite3 statev2.sqlite <<'EOF'\n.backup snapshot\nEOF",
            "sqlite3 <<'EOF'\n.open statev2.sqlite\n.backup snapshot.db\nEOF",
            "sqlite3 <<'EOF'\n.open --readonly statev2.sqlite\n.backup snapshot.db\nEOF",
            "sqlite3 other.db '.open \"./statev2.sqlite\"' '.dump' > snapshot.sql",
            "sqlite3 <<'EOF'\n.output snapshot.sql\n.open statev2.sqlite\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF\nVACUUM \"main\" INTO 'snapshot';\nEOF",
            "echo '.backup snapshot' | sqlite3 statev2.sqlite",
            r"printf '.backup snapshot.db\n' | sqlite3 statev2.sqlite",
            r"printf '%s\n' '.backup snapshot' | sqlite3 statev2.sqlite",
            r"printf '%s\n' 'SELECT 1;' '.backup snapshot' | sqlite3 statev2.sqlite",
            r"printf '%s %s\n' '.backup' snapshot | sqlite3 statev2.sqlite",
            "echo '.backup snapshot' | env cat | sqlite3 statev2.sqlite",
            *(f"echo '.backup snapshot' | cat {source} | sqlite3 statev2.sqlite" for source in ("-", "/dev/stdin", "/dev/fd/0")),
            "echo '.dump' | sqlite3 statev2.sqlite | gzip > snapshot.gz",
            "cat <<EOF | sqlite3 statev2.sqlite\n.backup snapshot\nEOF",
            "sqlite3 statev2.sqlite > snapshot.sql <<< '.dump'",
            "sqlite3 statev2.sqlite .dump | sqlite3 snapshot.db",
            "sqlite3 statev2.sqlite <<EOF | cat | env sqlite3 -batch snapshot.db\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF > snapshot.sql\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<'SQL' | cat | sudo tee snapshot.sql\n.dump\nSQL",
            "sqlite3 statev2.sqlite <<EOF\n.output snapshot.sql\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF\n.once result.txt\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF\n.output result.txt\nSELECT 1;\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF > snapshot.sql\n.once result.txt\nSELECT 1;\n.dump\nEOF",
            "sqlite3 -cmd '.once snapshot.sql' statev2.sqlite <<< '.dump'",
            'sqlite3 statev2.sqlite ".clone /tmp/db"', 'sqlite3 statev2.sqlite ".output /tmp/db" ".dump"',
            'sqlite3 statev2.sqlite ".once /tmp/db" ".dump"', "sqlite3 statev2.sqlite .dump > out",
            'sqlite3 "file:$HOME/.t3/userdata/statev2.sqlite?mode=ro" ".dump" | gzip > out',
            'sqlite3 statev2.sqlite ".dump" | tee snapshot.sql', "sqlite3 statev2.sqlite .dump>out",
            "cat statev2.sqlite>>snapshot",
            "cat ~/.t3/userdata/statev2.sqlite | tee /tmp/db",
            "cat statev2.sqlite | dd of=/tmp/db",
            "cat statev2.sqlite | sudo tee /tmp/x",
            "cat statev2.sqlite | env FOO=bar timeout 5 sudo -u root tee /tmp/x",
            "cat statev2.sqlite | timeout 2 dd of=/tmp/db",
            "cat <statev2.sqlite | tee /tmp/db",
            "tee /tmp/db < statev2.sqlite",
            "dd if=statev2.sqlite of=/tmp/db",
            "tar -czf snapshot.tgz statev2.sqlite",
            "tar -cf backup.tar -T - <<< statev2.sqlite",
            "tar -rf backup.tar --files-from=- <<< statev2.sqlite",
            "echo ./statev2.sqlite | tar -uf backup.tar --files-from -",
            "zip -@ backup.zip <<< statev2.sqlite",
            "cat <<EOF | zip -q@ backup.zip\nother\n./statev2.sqlite\nEOF",
            "zip -0 snapshot.zip statev2.sqlite",
            "tar -rf existing.tar statev2.sqlite", "tar -uf existing.tar statev2.sqlite",
            "tar --append -f existing.tar statev2.sqlite", "tar --update -f existing.tar statev2.sqlite",
            "tar -cf/tmp/db.tar statev2.sqlite",
            "tar -czf/tmp/db.tgz statev2.sqlite", "tar --exclude other -cf/tmp/db.tar statev2.sqlite",
            'sqlite3 "file:$HOME/.t3/userdata/statev2.sqlite?mode=ro" ".backup /tmp/db"',
            'sqlite3 statev2.sqlite "vacuum main into \'snapshot\'"',
            "sqlite3 statev2.sqlite \"/* snapshot */ VACUUM INTO 'snapshot.db'\"",
            "sqlite3 statev2.sqlite \"SELECT 'a; b'; /* ; */ VACUUM main INTO 'snapshot.db';\"",
            "sqlite3 statev2.sqlite <<'SQL'\n-- comment\n/* snapshot */ VACUUM INTO 'snapshot.db';\nSQL",
            "sqlite3 statev2.sqlite \"VACUUM /* snapshot */ INTO 'snapshot.db';\"",
            "sqlite3 statev2.sqlite \"VACUUM -- snapshot\nINTO 'snapshot.db';\"",
            "sqlite3 statev2.sqlite <<'SQL'\nVACUUM/* before */\"main\"-- after\nINTO 'snapshot.db';\nSQL",
            *("sqlite3 statev2.sqlite " + shlex.quote(f"VACUUM {schema} INTO 'snapshot'")
              for schema in ('"main"', "'main'", "[main]", "`main`")),
            'sqlite3 statev2.sqlite "VACUUM INTO \'/tmp/db\'"',
        ):
            with self.subTest(command=command):
                found = self.rules["refusal"](command, ctx())
                self.assertIsNotNone(found)
                self.assertEqual(found[0], "state_copy")
                self.assertIn("file:$HOME/.t3/userdata/statev2.sqlite?mode=ro", found[1])

    def test_allows_queries_metadata_and_unrelated_copies(self):
        for command in (
            'sqlite3 "file:$HOME/.t3/userdata/statev2.sqlite?mode=ro" "SELECT 1" > result',
            'sqlite3 "file:$HOME/.t3/userdata/statev2.sqlite?mode=ro" ".once result.txt" "SELECT 1"',
            'sqlite3 statev2.sqlite ".output result.txt" "SELECT 1"', "tail -c 8 statev2.sqlite | wc -c",
            'sqlite3 statev2.sqlite "SELECT 1" | gzip > result', "sqlite3 statev2.sqlite .dump | wc -c > count",
            "sqlite3 statev2.sqlite .dump", "pv statev2.sqlite | wc -c",
            "sqlite3 <<'EOF'\n.open statev2.sqlite\nSELECT 1;\nEOF",
            "sqlite3 statev2.sqlite '.open other.db' '.backup snapshot.db'",
            "sqlite3 <<'EOF'\n.open statev2.sqlite\n.open other.db\n.dump\nEOF",
            "pv -Nfoo statev2.sqlite | wc -c", "cat statev2.sqlite | pv -q | wc -c",
            "pv -N statev2.sqlite -o snapshot other.db",
            r"printf 'SELECT 1;\n' | sqlite3 statev2.sqlite",
            r"printf '%s\n' 'SELECT 1;' | sqlite3 statev2.sqlite",
            'sqlite3 "file:$HOME/.t3/userdata/statev2.sqlite?mode=ro" <<< "SELECT 1"',
            "echo 'SELECT 1;' | env cat | sqlite3 statev2.sqlite",
            "echo '.backup snapshot' | cat < input.sql | sqlite3 statev2.sqlite",
            "echo '.backup snapshot' | cat input.sql | sqlite3 statev2.sqlite",
            "echo 'SELECT 1;' | cat - | sqlite3 statev2.sqlite",
            "echo '.backup snapshot' | sqlite3 other.db; sqlite3 statev2.sqlite <<< 'SELECT 1'",
            "echo '.backup snapshot' | sqlite3 statev2.sqlite <<< 'SELECT 1'",
            "sqlite3 statev2.sqlite <<EOF\n.once result.txt\nSELECT 1;\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF\n.once result.txt\n.tables\n.dump\nEOF",
            "sqlite3 statev2.sqlite <<EOF\n.output result.txt\n.output\n.dump\nEOF",
            "sqlite3 statev2.sqlite '.dump' '.output result.txt'",
            "sqlite3 -cmd '.once result.txt' statev2.sqlite 'SELECT 1;' '.dump'",
            "sqlite3 statev2.sqlite \"SELECT 'VACUUM /* snapshot */ INTO';\"",
            "sqlite3 statev2.sqlite \"SELECT 'a; VACUUM INTO b';\"",
            "sqlite3 statev2.sqlite \"SELECT 'it''s a; VACUUM INTO b';\"",
            "sqlite3 statev2.sqlite " + shlex.quote('SELECT "a""b; VACUUM INTO c";'),
            "sqlite3 statev2.sqlite \"SELECT 1 /* ; VACUUM INTO b */; -- ; VACUUM INTO c\"",
            "sqlite3 statev2.sqlite <<'SQL' > result\nSELECT 'text\n.output snapshot\n.dump\n.backup snapshot';\nSQL",
            "head -c 8 statev2.sqlite | wc -c",
            "sqlite3 other.db <<EOF\n.backup snapshot\nEOF\nsqlite3 statev2.sqlite <<EOF\nSELECT 1;\nEOF",
            "sqlite3 statev2.sqlite <<< '.dump' | wc -c > count",
            r"sqlite3 statev2.sqlite <<< '.once result.txt\n.dump'",
            "sqlite3 statev2.sqlite .dump | sqlite3 :memory:",
            "sqlite3 statev2.sqlite <<EOF | sqlite3 -batch :memory:\n.dump\nEOF",
            "sqlite3 statev2.sqlite .dump | sqlite3",
            "sqlite3 statev2.sqlite .dump | sqlite3 -readonly other.db",
            "sqlite3 statev2.sqlite .dump | sqlite3 'file:temp?mode=memory'",
            "sqlite3 statev2.sqlite .dump | sqlite3 'file:other.db?mode=ro'",
            "sqlite3 statev2.sqlite .dump | sqlite3 other.db 'SELECT 1'",
            "sqlite3 statev2.sqlite 'SELECT 1' | sqlite3 other.db",
            "sqlite3 statev2.sqlite <<EOF\n.once result.txt\nSELECT 1;\nEOF",
            "sqlite3 statev2.sqlite > result.txt <<< 'SELECT 1'",
            "sqlite3 statev2.sqlite <<< '.dump'; sqlite3 statev2.sqlite <<< 'SELECT 1' | tee result",
            "ls -lh statev2.sqlite", "stat statev2.sqlite", "du -h statev2.sqlite",
            "dd if=statev2.sqlite count=1 | wc -c", "cat statev2.sqlite | wc -c", "stat statev2.sqlite && cp other /tmp/db",
            "cp statev2.sqlite-wal /tmp/wal", "echo 'cp statev2.sqlite /tmp/db'",
            "rsync statev2.sqlite", "rsync -av -- host:statev2.sqlite",
            "rsync --out-format '%n' statev2.sqlite",
            "rsync --include '*.sqlite' --filter '- *.tmp' --rsh ssh host:statev2.sqlite",
            "rsync -a --filter='- statev2.sqlite' src/ dest/", "rsync -a -f 'exclude /statev2.sqlite' src/ dest/",
            "rsync -an --filter='+ statev2.sqlite' src/ dest/",
            "rsync --log-file log --files-from paths statev2.sqlite",
            "rsync --out-format statev2.sqlite src/ dest/",
            "rsync -an --include=statev2.sqlite src/ dest/", "rsync --include statev2.sqlite src/",
            "rsync --out-format='%n' --list-only statev2.sqlite /tmp/db",
            "rsync --list-only statev2.sqlite /tmp/", "rsync -e ssh host:statev2.sqlite",
            "rsync --dry-run statev2.sqlite /tmp/", "tar -tf statev2.sqlite",
            "rsync --exclude=statev2.sqlite src/ dest/", "rsync --exclude-from=statev2.sqlite src/ dest/",
            "tar -tf archive statev2.sqlite", "tar -xf backup statev2.sqlite",
            "tar -tfarchive statev2.sqlite",
            "tar -tf backup.tar -T - <<< statev2.sqlite", "tar -xf backup.tar --files-from=- <<< statev2.sqlite",
            "tar -cf backup.tar -T paths <<< statev2.sqlite", "zip backup.zip other <<< statev2.sqlite",
            "stat statev2.sqlite; tar -cf backup.tar -T - <<< other", "stat statev2.sqlite; zip -@ backup.zip <<< other",
            "rsync -avn -- statev2.sqlite /tmp/",
            "rsync -avneplink host:statev2.sqlite /tmp/db", "rsync -eplink -n host:statev2.sqlite /tmp/db",
            "zstd -qt statev2.sqlite", "xz -tFlzma statev2.sqlite", "gzip -tSout statev2.sqlite",
            "gzip -c statev2.sqlite | wc -c", "gzip --to-stdout statev2.sqlite | sha256sum",
            "bzip2 --stdout statev2.sqlite | wc -c", "xz -9c statev2.sqlite",
            "tee < statev2.sqlite | gzip", "cat statev2.sqlite | cat | env A=1 timeout 5 sudo zstd",
            "dd if=statev2.sqlite | cat | gzip", "cat statev2.sqlite | zstd | wc -c > count",
            "cat statev2.sqlite | tee | wc -c", "cat statev2.sqlite | tee -ai --output-error=warn | wc -c",
            "tee < statev2.sqlite | wc -c", "wc -c statev2.sqlite; split -b 1G other /tmp/part",
            "gzip -t statev2.sqlite", "bzip2 --test statev2.sqlite", "xz -l statev2.sqlite", "zstd --list statev2.sqlite",
            "cat statev2.sqlite | wc -c > count", "cat statev2.sqlite | sudo stat > info",
            "cat statev2.sqlite | rsync --dry-run /dev/stdin /tmp/snapshot",
            *(f"cat statev2.sqlite | {tool} other backup" for tool in ("cp", "ditto", "zip", "split", "rsync")),
            "cat statev2.sqlite | cp - backup", "cat statev2.sqlite | tar -cf archive.tar other",
            "cat statev2.sqlite | dd if=other of=backup",
            *(f"cat statev2.sqlite | {tool} other > backup" for tool in ("cat", "head", "tail", "pv", "gzip", "bzip2", "xz", "zstd")),
            "cat statev2.sqlite | zip - other > archive.zip",
            "echo other | cpio -o > snapshot.cpio; stat statev2.sqlite",
            "echo other | cpio -p /tmp/backup; stat statev2.sqlite",
            "stat statev2.sqlite; echo other | rsync -a --files-from=- ./ /tmp/snapshot/",
            "echo statev2.sqlite | rsync -an --files-from=- ./ /tmp/snapshot/",
            "cat statev2.sqlite | tar -tf - > listing",
            "cat statev2.sqlite | sha256sum>/tmp/digest",
            *(f"cat statev2.sqlite | {digest} > digest" for digest in ("sha256sum", "sha512sum", "md5sum", "b2sum")),
            "cat statev2.sqlite | env sha512sum | tee digest",
            "cat statev2.sqlite | cat < other > snapshot",
            "dd if=statev2.sqlite | du > size", "cat statev2.sqlite | sha256sum | tee digest",
            "cat statev2.sqlite | wc -c; echo other | tee result",
            "cat statev2.sqlite | sudo cat | wc -c && echo other > result",
            "rsync --exclude statev2.sqlite src/ dest/", "rsync --exclude-from statev2.sqlite src/ dest/",
            "tar -cf backup.tar --exclude statev2.sqlite src/", "tar -cf backup.tar --exclude-from statev2.sqlite src/",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.rules["refusal"](command, ctx()))


class RawMerge(unittest.TestCase):
    GATED = "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 7 && gh pr merge 7 --match-head-commit " + "a" * 40

    def test_personal_requires_land_only_on_protected_targets(self):
        protected = "cartwmic/dotfiles"
        context = ctx(origins={"/work": "git@github.com:cartwmic/dotfiles.git"}, requires_land_review=protected.__eq__)
        for raw in ("gh pr merge 7", "gh pr merge 7 --admin", self.GATED, "gh api -X PUT repos/cartwmic/dotfiles/pulls/7/merge"):
            name, message, _ = bash_rules.refusal(raw, context)
            self.assertEqual(name, "raw_merge")
            self.assertIn("refused in agent sessions", message)
            self.assertIn("land <pr>", message)
            self.assertIn("land --override <card-id>", message)
        for repo in ("cartwmic/homelab", "cartwmic/pi-response-visibility"):
            self.assertIsNone(bash_rules.check(self.GATED + " -R " + repo, context))
            self.assertEqual(bash_rules.refusal("gh pr merge 7 -R " + repo, context)[0], "merge")
        elsewhere = ctx(origins={"/work": "https://github.com/cartwmic/homelab"}, requires_land_review=protected.__eq__)
        for raw in ("gh pr merge https://github.com/cartwmic/dotfiles/pull/7", "gh -R cartwmic/dotfiles pr merge 7",
                    "GH_REPO=cartwmic/dotfiles gh pr merge 7", "gh pr merge 7 -R https://github.com/cartwmic/dotfiles",
                    "gh pr merge 7 -R https://github.com/cartwmic/dotfiles.git", "gh pr merge 7 --repo HTTPS://GITHUB.COM/cartwmic/dotfiles/",
                    "GH_REPO=https://github.com/cartwmic/dotfiles gh pr merge 7"):
            self.assertEqual(bash_rules.refusal(raw, elsewhere)[0], "raw_merge")

        self.assertIsNone(bash_rules.check(self.GATED + " -R https://example.org/cartwmic/dotfiles", context))
        for flag in ("--help=false", "--disable-auto=false", "--help --help=false", "--disable-auto --disable-auto=false"):
            self.assertEqual(bash_rules.refusal(self.GATED + " " + flag, context)[0], "raw_merge")

    def test_no_lookup_for_reads_or_explicit_switches(self):
        def unexpected(repo):
            self.fail("unexpected protection lookup for " + repo)
        kw = dict(requires_land_review=unexpected, origins={"/work": "https://github.com/cartwmic/dotfiles"})
        self.assertIsNone(check("git status && gh pr view 7 && gh pr list", **kw))
        for flag in ("--help", "-h", "--disable-auto", "--help=false --help", "--disable-auto=true"):
            self.assertEqual(bash_rules.refusal("gh pr merge " + flag, ctx(**kw))[0], "merge")
            self.assertIsNone(check(self.GATED + " " + flag, **kw))
        self.assertEqual(bash_rules.refusal(self.GATED, ctx(env={"LAND_RAW_MERGE": "1"}, **kw))[0], "raw_merge")
        self.assertIsNone(check(self.GATED, env={"LAND_RAW_MERGE": "0"}, **kw))
        self.assertIsNone(check(self.GATED, profile="axon-work-computer", **kw))

    def test_hook_reads_main_protection_only_for_merges(self):
        with tempfile.TemporaryDirectory() as home:
            gh = Path(home) / "gh"
            gh.write_text("""#!/bin/sh
echo "$@" >> "$HOME/requests"
case "$2" in
    repos/o/required/*) echo '{"contexts":["ci-ok","land/reviewed"]}' ;;
    repos/o/nested/*) echo '{"contexts":null,"checks":[{"context":"land/reviewed"}]}' ;;
    repos/o/other/*) echo '{"contexts":["ci-ok"],"checks":null}' ;;
    *) echo '{"status":"404"}'; exit 1 ;;
esac
""")
            gh.chmod(0o755)
            env = dict(HOME=home, PATH=home+os.pathsep+os.environ["PATH"], AGENT_HARNESS_PROFILE="personal", AGENT_HARNESS_GUARD_LOG=os.devnull)
            def invoke(command):
                return subprocess.run([sys.executable, str(HOOKS / "refuse_pattern_kill.py"), "--command", command],
                                      env=env, cwd=home, capture_output=True, text=True)
            self.assertEqual(invoke("gh pr view 7 -R o/required").returncode, 0)
            for repo, code in (("required", 2), ("nested", 2), ("other", 0), ("missing", 0)):
                result = invoke(self.GATED + " -R o/" + repo)
                self.assertEqual(result.returncode, code, result.stderr)
                if code:
                    self.assertIn("land <pr>", result.stderr)
            self.assertEqual((Path(home) / "requests").read_text().splitlines(),
                             ["api repos/o/%s/branches/main/protection/required_status_checks" % r for r in ("required", "nested", "other", "missing")])

    def test_personal_rollback_and_work_keep_both_checks(self):
        for profile, env in (("personal", {"LAND_RAW_MERGE": "0"}), ("axon-work-computer", {}), ("axon-work-computer", {"LAND_RAW_MERGE": "1"})):
            with self.subTest(profile=profile, env=env):
                context = ctx(profile=profile, env=env)
                name, message, _ = bash_rules.refusal("gh pr merge 7", context)
                self.assertEqual(name, "merge")
                self.assertIn("pr-body-check", message)
                self.assertIsNone(bash_rules.check(self.GATED, context))


def check(text, platform="linux", **kw):
    return bash_rules.check(text, bash_rules.Context(**dict(ctx(**kw)._asdict(), platform=platform)))


class Poll(unittest.TestCase):
    REFUSED = [
        "until test -f /tmp/done; do sleep 2; done",
        "while ! curl -fsS localhost:8080/health; do echo waiting; sleep 5; done",
        "while true\ndo\n  sleep 1\ndone",
        "sh -c 'until test -f /tmp/done; do sleep 2; done'",
        "bash -lc \"while pgrep x; do sleep 1; done\"",
        "sudo timeout 600 sh -c 'until ok; do sleep 3; done'",
        "x=$(until ok; do sleep 1; done)",
        "until ok; do timeout 5 sleep 1; done",
        "until ok; do sh -c 'sleep 1'; done",
        "while read x; do while ! ok; do sleep 1; done; done",
        "until ok; do sleep 1; done | tail -1",
        "nohup sh -c 'while :; do sleep 9; done' &",
    ]
    ALLOWED = [
        "run-and-wake -- sh -c 'until test -f /tmp/done; do sleep 2; done'",
        "run-and-wake -- bash -c \"while ! ok; do sleep 1; done\"",
        "git log -3 --format=%H | while read c; do git show --stat $c; done",
        "gh pr list | while read x; do gh pr view $x; sleep 3; done",
        "while IFS= read -r line; do echo $line; sleep 1; done < file",
        "for p in 448 450; do gh pr view $p; sleep 3; done",
        "sleep 30; echo ok",
        "sleep 30",
        "until ok; do echo waiting; done",
        "echo sleep; grep sleep file",
    ]

    def test_refused(self):
        for text in self.REFUSED:
            with self.subTest(text=text):
                self.assertIn("run-and-wake -- <cmd>", check(text) or "")

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_both_profiles_and_no_profile(self):
        text = "until ok; do sleep 2; done"
        for profile in ("personal", "axon-work-computer", None):
            with self.subTest(profile=profile):
                self.assertTrue(check(text, profile=profile))

    def test_the_monitor_tool_is_exempt(self):
        self.assertIsNone(check("until ok; do sleep 2; done", tool="Monitor"))
        self.assertTrue(check("until ok; do sleep 2; done", tool="Bash"))
        self.assertTrue(check("until ok; do sleep 2; done", tool=None))


class Heredoc(unittest.TestCase):
    REFUSED = [
        "cat > /tmp/x <<EOF\nsee `notes`\nEOF",
        "cat > /tmp/x.md <<-END\n\tsee `notes`\n\tEND",
        "cat <<EOF\nrun $(echo `date`) now\nEOF",
        "cat <<EOF\nescaped backslash \\\\`date`\nEOF",
        'gh pr create --body "$(cat <<EOF\nRuns `make test` first.\nEOF\n)"',
        "sh -c 'cat <<EOF\nuse `x`\nEOF\n'",
        "cat <<EOF > f\nuse `x`\nEOF\necho done",
    ]
    ALLOWED = [
        "cat <<'EOF'\nsee `notes`\nEOF",
        'cat <<"EOF"\nsee `notes`\nEOF',
        "cat <<\\EOF\nsee `notes`\nEOF",
        "cat <<-'EOF'\n\tsee `notes`\n\tEOF",
        "cat > /tmp/x <<EOF\nhello $HOME\nEOF",
        "cat > /tmp/x <<EOF\nrun \\`date\\` later\nEOF",
        'git commit -m "$(cat <<\'EOF\'\nRuns `make test` first.\nEOF\n)"',
        "echo `date`",
    ]

    def test_refused(self):
        for text in self.REFUSED:
            for profile in ("personal", "axon-work-computer"):
                with self.subTest(text=text, profile=profile):
                    self.assertIn("<<'EOF'", check(text, profile=profile) or "")

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_the_scan_records_whether_each_delimiter_was_quoted(self):
        scan = bash_rules.Scan("cat <<A\nx\nA\ncat <<'B'\ny\nB\ncat <<\\C\nz\nC\ncat <<\"D\"\nw\nD\n")
        self.assertEqual([quoted for quoted, _ in scan.documents], [False, True, True, True])


class Kube(unittest.TestCase):
    def refused(self, text, **kw):
        message = check(text, **kw)
        self.assertIsNotNone(message, text)
        self.assertIn(HOMELAB, message)

    def test_a_context_flag_naming_another_cluster(self):
        for text in ["kubectl --context example-context get pods", "kubectl --context=example-context get pods",
                     "timeout 20 kubectl -n x --context example-context get jobs", "helm --kube-context example-context list",
                     "helm --kube-context=example-context list -A", "k9s --context example-context", "sudo -u root kubectl --context a get no",
                     "sh -c 'kubectl --context a get no'", "env FOO=1 kubectl --context a get no"]:
            with self.subTest(text=text):
                self.refused(text, env={"KUBECONFIG": "/kc/homelab"})

    def test_switching_context(self):
        for text in ["kubectl config use-context example-context", "kubectx example-context", "kubectx -"]:
            with self.subTest(text=text):
                self.refused(text, env={"KUBECONFIG": "/kc/homelab"})

    def test_the_current_context_decides_when_there_is_no_flag(self):
        self.refused("kubectl get pods", env={"KUBECONFIG": "/kc/other"})
        self.refused("helm list", env={"KUBECONFIG": "/kc/other"})
        self.refused("k9s", env={"KUBECONFIG": "/kc/other"})
        self.refused("kubectl get pods", env={"KUBECONFIG": "/kc/none:/kc/other"})  # the first file that sets one
        with mock.patch.dict(os.environ, {"HOME": "/home/x"}):  # ~/.kube/config when nothing else names a kubeconfig
            self.refused("kubectl get pods", files={"/home/x/.kube/config": "current-context: 'a b'\n"}, env={})
        self.refused("kubectl get pods", env={"KUBECONFIG": "/kc/other"}, files=dict(KUBE, **{"/kc/homelab": "x"}))

    def test_kubeconfig_flag_and_inline_assignment_beat_the_process_env(self):
        self.refused("kubectl --kubeconfig /kc/other get pods", env={"KUBECONFIG": "/kc/homelab"})
        self.refused("kubectl --kubeconfig=/kc/other get pods", env={"KUBECONFIG": "/kc/homelab"})
        self.refused("KUBECONFIG=/kc/other kubectl get pods", env={"KUBECONFIG": "/kc/homelab"})
        self.refused("env KUBECONFIG=/kc/other kubectl get pods", env={"KUBECONFIG": "/kc/homelab"})
        self.assertIsNone(check("kubectl --kubeconfig /kc/homelab get pods", env={"KUBECONFIG": "/kc/other"}))
        self.assertIsNone(check("KUBECONFIG=/kc/homelab kubectl get pods", env={"KUBECONFIG": "/kc/other"}))

    def test_a_kubeconfig_flag_to_a_file_that_is_not_here_is_refused_unless_the_context_is_the_homelab(self):
        message = check("kubectl --kubeconfig /nowhere get pods")
        self.assertIn("--context " + HOMELAB, message)
        self.assertIsNone(check("kubectl --kubeconfig /nowhere --context %s get pods" % HOMELAB))
        self.assertIsNone(check("kubectl --kubeconfig $tmp/admin.conf get pods"))  # filled in by the shell at run time
        self.assertIsNone(check("KUBECONFIG=/nowhere kubectl get pods", env={"KUBECONFIG": "/kc/other"}))  # inline: nothing to read

    def test_allowed(self):
        for text, env in [("kubectl get pods", {"KUBECONFIG": "/kc/homelab"}),
                          ("kubectl --context %s -n x get jobs" % HOMELAB, {"KUBECONFIG": "/kc/other"}),
                          ("helm --kube-context %s list" % HOMELAB, {"KUBECONFIG": "/kc/other"}),
                          ("k9s --context=%s" % HOMELAB, {"KUBECONFIG": "/kc/other"}),
                          ("kubectx %s" % HOMELAB, {"KUBECONFIG": "/kc/other"}),
                          ("kubectx", {"KUBECONFIG": "/kc/other"}),
                          ("kubectx -c", {"KUBECONFIG": "/kc/other"}),
                          ("kubectl config use-context %s" % HOMELAB, {"KUBECONFIG": "/kc/other"}),
                          ("kubectl config get-contexts", {"KUBECONFIG": "/kc/other"}),
                          ("kubectl config view", {"KUBECONFIG": "/kc/other"}),
                          ("kubectl get pods", {"KUBECONFIG": "/kc/none"}),  # no current-context
                          ("kubectl get pods", {"KUBECONFIG": "/kc/missing"}),
                          ("kubectl get pods", {}),  # no ~/.kube/config
                          ("ssh master-1 'sudo kubectl --kubeconfig /etc/kubernetes/admin.conf get nodes'", {"KUBECONFIG": "/kc/other"}),
                          ("kgate run -- kubectl --context a get no", {}),
                          ("echo kubectl --context a", {"KUBECONFIG": "/kc/other"})]:
            with self.subTest(text=text, env=env):
                self.assertIsNone(check(text, env=env))

    def test_the_work_profile_and_no_profile_do_not_run_it(self):
        for profile in ("axon-work-computer", None):
            self.assertIsNone(check("kubectl --context example-context get pods", profile=profile, env={"KUBECONFIG": "/kc/other"}))
            self.assertIsNone(check("kubectl get pods", profile=profile, env={"KUBECONFIG": "/kc/other"}))


class Rollout(unittest.TestCase):
    """The rollout rule: `kubectl rollout restart` of the agent-host Deployment is refused on `personal` (and so in the agent host pod, which renders as personal)."""
    HOMELAB_ENV = {"KUBECONFIG": "/kc/homelab"}

    def refused(self, text, **kw):
        message = check(text, **dict({"env": self.HOMELAB_ENV}, **kw))
        self.assertIsNotNone(message, text)
        self.assertIn("move-rwo-workload.py", message)
        self.assertIn("agent-host", message)

    def test_every_spelling_of_the_target_is_refused(self):
        for text in ["kubectl rollout restart deploy/agent-host -n agent-host", "kubectl rollout restart deployment/agent-host",
                     "kubectl rollout restart deployments.apps/agent-host", "kubectl rollout restart deployment.apps/agent-host -n agent-host",
                     "kubectl rollout restart deploy agent-host", "kubectl rollout restart deployment agent-host -n agent-host",
                     "kubectl rollout restart deploy/other deploy/agent-host", "kubectl rollout restart deploy/other agent-host",
                     "kubectl rollout restart deploy,sts/agent-host", "kubectl -n agent-host rollout restart deploy/agent-host",
                     "kubectl rollout restart --namespace=agent-host deploy/agent-host", "kubectl rollout restart -nagent-host deploy/agent-host",
                     "kubectl rollout restart deploy/agent-host --context %s" % HOMELAB, "kubectl --context %s rollout restart deploy/agent-host" % HOMELAB,
                     "kubectl --kubeconfig /kc/homelab rollout restart deploy/agent-host", "kubectl rollout restart deploy/agent-host --field-manager x",
                     "scripts/agent-host/kubectl.sh rollout restart deploy/agent-host -n agent-host"]:
            with self.subTest(text=text):
                self.refused(text)

    def test_the_wrappers_the_walker_unwraps_are_refused_too(self):
        for text in ["sudo kubectl rollout restart deploy/agent-host", "timeout 30 kubectl rollout restart deploy/agent-host", "sh -c 'kubectl rollout restart deploy/agent-host'",
                     "bash -lc \"kubectl rollout restart deployment/agent-host -n agent-host\"", "env FOO=1 kubectl rollout restart deploy/agent-host",
                     "echo go && kubectl rollout restart deploy/agent-host", "kubectl get pods; kubectl rollout restart deploy/agent-host"]:
            with self.subTest(text=text):
                self.refused(text)

    def test_the_namespace_alone_refuses_a_restart_that_names_no_target_or_reads_one_from_a_selector(self):
        for text in ["kubectl rollout restart deployment -n agent-host", "kubectl rollout restart deploy -n agent-host --all", "kubectl rollout restart deploy -l app=x -n agent-host",
                     "kubectl rollout restart -n agent-host -f manifest.yaml", "kubectl rollout restart -n agent-host -k ./overlay", "kubectl rollout restart -n agent-host",
                     "kubectl rollout restart -f k8s/agent-host/deploy.yaml", "kubectl rollout restart -k k8s/agent-host"]:
            with self.subTest(text=text):
                self.refused(text)

    def test_a_flag_the_table_lacks_cannot_hide_the_target(self):
        self.refused("kubectl rollout restart --some-new-flag deploy/agent-host")
        self.refused("kubectl rollout restart --some-new-flag value deploy/agent-host")

    def test_other_restarts_and_other_rollout_verbs_pass(self):
        for text in ["kubectl rollout restart deploy/cliproxyapi -n cliproxyapi", "kubectl rollout restart deployment/other -n agent-host", "kubectl rollout restart deploy -n other --all",
                     "kubectl rollout status deploy/agent-host -n agent-host", "kubectl rollout history deploy/agent-host", "kubectl rollout undo deploy/agent-host",
                     "kubectl get deploy/agent-host -n agent-host", "kubectl scale deploy/agent-host --replicas=0 -n agent-host",
                     "python3 -I scripts/longhorn/move-rwo-workload.py deployment/agent-host -n agent-host", "echo kubectl rollout restart deploy/agent-host",
                     "kubectl rollout restart deploy/agent-hosted", "kubectl rollout restart deploy/my-agent-host",
                     "scripts/agent-host/kubectl.sh rollout restart deploy/cliproxyapi -n cliproxyapi"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text, env=self.HOMELAB_ENV))

    def test_ssh_strings_are_not_inspected_as_for_the_kube_rule(self):
        self.assertIsNone(check("ssh master-1 'sudo kubectl rollout restart deploy/agent-host'", env=self.HOMELAB_ENV))

    def test_the_agent_host_pod_renders_as_personal_so_the_rule_fires_there(self):
        self.refused("kubectl rollout restart deploy/agent-host -n agent-host", container=True)

    def test_the_work_profile_is_untouched(self):
        self.assertIsNone(check("kubectl rollout restart deploy/agent-host -n agent-host", profile="axon-work-computer", env=self.HOMELAB_ENV))
        self.assertIsNone(check("kubectl rollout restart deploy/agent-host -n agent-host", profile="termux", env=self.HOMELAB_ENV))

    def test_the_rule_is_in_the_personal_render_and_the_work_render(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                text = hooks_render.render(profile)
                self.assertIn("def rollout_rule", text)
                self.assertRegex(text, r"RULES = \([^\n]*rollout_rule")

    def test_the_real_hook_refuses_it_with_the_rule_logged(self):
        log = Path(tempfile.mkdtemp()) / "guard.jsonl"
        self.addCleanup(shutil.rmtree, log.parent, True)
        payload = {"tool_name": "Bash", "cwd": "/tmp", "tool_input": {"command": "kubectl rollout restart deploy/agent-host -n agent-host"}}
        env = dict(os.environ, AGENT_HARNESS_PROFILE="personal", AGENT_HARNESS_GUARD_LOG=str(log), KUBECONFIG="/nonexistent")
        done = _run_hook_proc(HOOKS / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("move-rwo-workload.py", done.stderr)
        self.assertEqual([json.loads(x)["rule"] for x in log.read_text().splitlines()], ["rollout"])
        env["AGENT_HARNESS_PROFILE"] = "axon-work-computer"
        done = _run_hook_proc(HOOKS / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)
        self.assertEqual(done.returncode, 0, done.stderr)


@on_work
class Merge(unittest.TestCase):
    def test_a_bare_merge_names_the_gated_ways(self):
        for text in ["gh pr merge 12 --squash", "sh -c 'gh pr merge 12'", "eval 'gh pr merge 12'", "sudo gh pr merge 12",
                     "cd /tmp && gh pr merge 12", "gh -R cartwmic/homelab pr merge 12", "gh pr merge 12 && echo ok",
                     "ci-main-status x; gh pr merge 12", "ci-main-status x || gh pr merge 12", "ci-main-status x | gh pr merge 12",
                     "ci-main-status x & gh pr merge 12", "echo $(gh pr merge 12)", "gh pr merge 12 && ci-main-status x",
                     "ci-main-status x && echo; gh pr merge 12"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("merge-pr.sh", message)
                self.assertIn("ci-main-status --merge-gate <repo> && pr-body-check <repo> <pr> && gh pr merge <pr>", message)
                self.assertIn("ecd63156, 385acc43, ccc6c94b and 5a05bfe8", message)
                self.assertIn("agent record", message)
                self.assertIn("pr-record path <repo>#N", message)
                self.assertIn("`Promises:` line", message)
                self.assertIn("unresolved review thread", message)
                self.assertIn("names the red with a `Handles: <full sha>` line", message)   # `--pr` passes a red main only for the PR that names it
                self.assertIn("except in dotfiles and agent-kit, where a red main only prints a WARNING line", message)   # the one gate that does not stop red
                self.assertNotIn("when that PR's own full-suite run", message)           # the old rule, a green run alone

    def test_the_merge_gate_form_with_both_checks_is_allowed_and_the_exit_code_workaround_is_not(self):
        self.assertIsNone(check("ci-main-status --merge-gate X && pr-body-check X 5 && gh pr merge 5"))
        # The pin-fix exception (issue 429) adds `--pr N` to the gate; `--merge-gate <repo> --pr N` is still the real gate form, so this still merges.
        self.assertIsNone(check("ci-main-status --merge-gate dotfiles --pr 5 && pr-body-check dotfiles 5 && gh pr merge 5 --squash -R cartwmic/dotfiles"))
        self.assertIsNone(check("pr-body-check dotfiles 5 && ci-main-status --merge-gate dotfiles && gh pr merge 5 --squash -R cartwmic/dotfiles"))
        # The documented chain pins the head the checks read; the hook ignores `--match-head-commit` and reads only the gate shapes and the PR number.
        self.assertIsNone(check("ci-main-status --merge-gate X --pr 5 && pr-body-check X 5 && gh pr merge 5 --squash --match-head-commit " + "a" * 40))
        # eval-cases has no CI: its gate is `--merge-gate eval-cases --pr N` (or the OWNER/REPO form), with the same body check and merge.
        for repo in ("eval-cases", "cartwmic/eval-cases"):
            self.assertIsNone(check(f"ci-main-status --merge-gate {repo} --pr 1 && pr-body-check cartwmic/eval-cases 1 && gh pr merge 1 -R cartwmic/eval-cases --squash --match-head-commit " + "a" * 40))
        self.assertIn("pr-body-check", check("ci-main-status --merge-gate eval-cases --pr 1 && gh pr merge 1 -R cartwmic/eval-cases --squash"))
        # An owner-approved one-time admin merge (Michael's answered ask for this PR) adds `--owner-approved ASK` to both checks; each tool asks the ledger itself, so the hook only
        # needs to see the real gate shapes. Without the gate shapes the flag does not make a merge pass.
        self.assertIsNone(check("ci-main-status --merge-gate o/r --pr 5 --owner-approved 12 && pr-body-check o/r 5 --owner-approved 12 && gh pr merge 5 -R o/r --squash --admin --match-head-commit " + "a" * 40))
        self.assertIsNone(check("ci-main-status --merge-gate --owner-approved=12 --pr 5 o/r && pr-body-check o/r 5 --owner-approved=12 && gh pr merge 5 -R o/r --admin"))
        self.assertIsNone(check("ci-main-status --merge-gate o/r --pr 5 && pr-body-check o/r 5 --owner-approved 12 && gh pr merge 5 -R o/r --admin"))
        self.assertIn("pr-body-check", check("ci-main-status --merge-gate o/r --pr 5 --owner-approved 12 && gh pr merge 5 -R o/r --admin"))
        # The refusal of a merge with no gates tells an agent the owner-approved form exists: that is how a stuck merge finds its supported path.
        self.assertIn("`--owner-approved ASK`", check("gh pr merge 5 -R o/r --squash"))
        self.assertIn("ci-main-status", check("pr-body-check o/r 5 --owner-approved 12 && gh pr merge 5 -R o/r --admin"))
        self.assertIn("A bare `ci-main-status`", check("ci-main-status --tip o/r --owner-approved 12 && pr-body-check o/r 5 && gh pr merge 5 -R o/r"))
        self.assertIn("`pr-body-check` with `--body-file` is not the merge check", check("ci-main-status --merge-gate o/r && pr-body-check o/r 5 --body-file /tmp/b --owner-approved 12 && gh pr merge 5 -R o/r"))
        self.assertIn("--match-head-commit <head sha>", check("gh pr merge 12"))
        self.assertIn("pr-body-check", check("ci-main-status --merge-gate X && gh pr merge 5"))
        message = check("ci-main-status X; [ $? -le 2 ] && gh pr merge 5")
        self.assertIsNotNone(message)
        self.assertIn("merge-pr.sh", message)

    def test_a_body_file_check_does_not_satisfy_the_merge_rule(self):
        # `pr-body-check --body-file F` is the PR-body create/edit check; it never reads the PR's head runs.
        for text in ["ci-main-status --merge-gate dotfiles && pr-body-check --body-file /tmp/b && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 --body-file /tmp/b && gh pr merge 5 -R cartwmic/dotfiles"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("pr-body-check <repo> <pr>", message)
                self.assertIn("a `pr-body-check` with `--body-file` is not the merge check", message)

    def test_a_bare_ci_main_status_is_not_the_merge_gate(self):
        for text in ["ci-main-status dotfiles && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --tip dotfiles && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate --all && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles"]:
            with self.subTest(text=text):
                self.assertIn("A bare `ci-main-status` (or `--tip`) is not the gate", check(text))

    def test_the_full_form_passes_with_or_without_pr_and_for_every_way_gh_names_the_pr(self):
        for text in ["ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge 5 --squash -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate dotfiles --pr 5 && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate --pr 5 dotfiles && pr-body-check dotfiles 05 && gh pr merge -R cartwmic/dotfiles 5",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge --squash --match-head-commit abc1234 5",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge https://github.com/cartwmic/dotfiles/pull/5",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge my-branch",  # a branch: the hook cannot see the PR
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge --squash"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_a_pr_body_check_for_another_pr_is_refused(self):
        for text in ["ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 7 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 7 && gh pr merge -R cartwmic/dotfiles --subject 7 5",
                     "ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 7 && gh pr merge https://github.com/cartwmic/dotfiles/pull/5"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("checked PR 7, but `gh pr merge` merges PR 5", message)
                self.assertIn("pr-body-check <repo> <pr>", message)

    def test_the_refusal_sends_a_playbook_edit_to_a_branch_then_merge_pr_and_never_to_merge(self):
        # The kit's `--merge` runs `gh pr merge` as a child process the hook never sees, so the refusal must not tell anyone to use it.
        message = check("gh pr merge 12")
        self.assertIn("a playbook edit is made only by the coordinator (any other session sends it to the coordinator by agent message)", message)
        self.assertIn("on a branch in a worktree, without `--pr`, then `issue-open`, `pr-open` and `~/git/coordinator/scripts/merge-pr.sh PR`", message)
        self.assertIn("never add `--merge` to the playbook CLI", message)
        self.assertIn("goes out at once in its own PR", message)
        self.assertIn("waits on branch `playbook/batch` for the coordinator's daily digest", message)
        self.assertNotIn("--pr --merge", message)
        self.assertNotIn("--red-main-fix", message)

    def test_the_refusal_names_a_command_that_satisfies_both_gates(self):
        # The command the refusal prints, with <repo>/<pr> filled in, must itself pass the hook.
        message = check("gh pr merge 12")
        self.assertIn("ci-main-status --merge-gate <repo> && pr-body-check <repo> <pr> && gh pr merge <pr>", message)
        self.assertIsNone(check("ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 12 && gh pr merge 12"))

    def test_both_checks_first_allow_a_repo_that_is_not_the_coordinator(self):
        for text in ["ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles --merge",
                     "pr-body-check dotfiles 5 && ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 1 && gh pr merge 5 -R cartwmic/dotfiles --merge",
                     "cd /tmp && ci-main-status --merge-gate homelab && pr-body-check homelab 182 && gh pr merge 182 --squash",
                     "ci-main-status --merge-gate homelab && pr-body-check homelab 182 &&\n gh pr merge 182",
                     "ci-main-status --merge-gate homelab && pr-body-check homelab 182 && cd /tmp && gh pr merge 182",
                     "ci-main-status --merge-gate homelab && pr-body-check homelab 182 && sh -c 'gh pr merge 182'",
                     "ci-main-status --merge-gate homelab && pr-body-check homelab 182 && gh pr merge 182 -R cartwmic/homelab"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_one_check_alone_is_refused_with_the_full_form(self):
        for text in ["ci-main-status dotfiles && gh pr merge 5 -R cartwmic/dotfiles",
                     "pr-body-check dotfiles 5 && gh pr merge 5 -R cartwmic/dotfiles",
                     "ci-main-status dotfiles && echo && gh pr merge 5 -R cartwmic/dotfiles",
                     "pr-body-check dotfiles 5; gh pr merge 5",
                     "ci-main-status dotfiles && pr-body-check dotfiles 5; gh pr merge 5",
                     "ci-main-status dotfiles; pr-body-check dotfiles 5 && gh pr merge 5",
                     "ci-main-status dotfiles && pr-body-check dotfiles 5 || gh pr merge 5",
                     "gh pr merge 5 && ci-main-status dotfiles && pr-body-check dotfiles 5"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("ci-main-status --merge-gate <repo> && pr-body-check <repo> <pr> && gh pr merge <pr>", message)
                self.assertIn("ecd63156, 385acc43, ccc6c94b and 5a05bfe8", message)
                self.assertIn("agent record", message)
                self.assertIn("pr-record path <repo>#N", message)

    def test_the_coordinator_is_refused_even_after_ci_main_status(self):
        for text in ["ci-main-status --merge-gate coordinator && pr-body-check coordinator 440 && gh pr merge 440 -R cartwmic/coordinator --merge",
                     "ci-main-status --merge-gate coordinator && pr-body-check coordinator 440 && gh pr merge 440 --repo cartwmic/coordinator",
                     "ci-main-status --merge-gate coordinator && pr-body-check coordinator 440 && gh pr merge 440 --repo=cartwmic/coordinator.git",
                     "ci-main-status --merge-gate coordinator && pr-body-check coordinator 440 && gh pr merge 440 -R https://github.com/cartwmic/coordinator"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("~/git/coordinator/scripts/merge-pr.sh", message)
                self.assertNotIn("coordinator-workspace/bin", message)

    def test_only_a_plain_repo_and_number_is_the_merge_check(self):
        """`pr-body-check <repo> <pr>` is the merge check; a flag on it (any spelling) or a body-file form is not, and `--` before the words does not hide them."""
        gate = "ci-main-status --merge-gate x && "
        for check_text in ["pr-body-check x 5", "pr-body-check -- x 5"]:
            with self.subTest(check=check_text):
                self.assertIsNone(check(gate + check_text + " && gh pr merge 5 --squash --repo cartwmic/other"))
        for check_text in ["pr-body-check x 5 --skip-intent-review", "pr-body-check --skip-intent-review x 5", "pr-body-check --repo x 5", "pr-body-check -Z x 5", "pr-body-check x",
                           "pr-body-check x 5 6", "pr-body-check x five"]:
            with self.subTest(check=check_text):
                self.assertIn("without both gates", check(gate + check_text + " && gh pr merge 5 --squash --repo cartwmic/other") or "")

    def test_the_homelab_repo_is_refused_with_its_script_even_after_both_gates_and_even_without_them(self):
        for text in ["ci-main-status --merge-gate homelab && pr-body-check homelab 182 && gh pr merge 182 -R cartwmic/cartwmic-homelab-v2 --squash",
                     "pr-body-check homelab 182 && ci-main-status --merge-gate homelab && gh pr merge 182 -R cartwmic/cartwmic-homelab-v2 --squash",
                     "gh pr merge 182 -R cartwmic/cartwmic-homelab-v2 --squash",
                     "gh pr merge 182 --repo cartwmic/cartwmic-homelab-v2",
                     "gh pr merge 182 --repo=cartwmic/cartwmic-homelab-v2.git",
                     "gh pr merge 182 -R https://github.com/cartwmic/cartwmic-homelab-v2",
                     "gh -R cartwmic/cartwmic-homelab-v2 pr merge 182",
                     "sh -c 'gh pr merge 182 -R cartwmic/cartwmic-homelab-v2'"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("~/git/cartwmic-homelab-v2/scripts/merge-pr.sh N SHA", message)
                self.assertNotIn("--revert-of", message)
                self.assertNotIn("--fix-of", message)
                self.assertNotIn("~/git/coordinator/scripts/merge-pr.sh", message)

    def test_a_repo_that_only_starts_like_the_homelab_repo_is_not_refused_as_homelab(self):
        for text in ["ci-main-status --merge-gate x && pr-body-check x 5 && gh pr merge 5 -R cartwmic/cartwmic-homelab-v2-old",
                     "ci-main-status --merge-gate x && pr-body-check x 5 && gh pr merge 5 -R cartwmic/cartwmic-homelab-v22"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_the_homelab_script_and_its_neighbours_are_not_gh_commands_the_hook_sees(self):
        for text in ["~/git/cartwmic-homelab-v2/scripts/merge-pr.sh 182 abc1234",
                     "cd ~/git/cartwmic-homelab-v2 && scripts/merge-pr.sh 182 abc1234",
                     "gh pr view 182 -R cartwmic/cartwmic-homelab-v2", "gh pr checks 182 -R cartwmic/cartwmic-homelab-v2"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_the_directory_decides_when_there_is_no_repo_flag(self):
        origins = {"/repos/coord": "git@github.com:cartwmic/coordinator.git", "/repos/other": "https://github.com/cartwmic/dotfiles.git",
                   "/work": "https://github.com/cartwmic/coordinator"}
        self.assertIn("merge-pr.sh", check("cd /repos/coord && ci-main-status --merge-gate coordinator && pr-body-check coordinator 1 && gh pr merge 1", origins=origins))
        self.assertIn("merge-pr.sh", check("ci-main-status --merge-gate coordinator && pr-body-check coordinator 1 && gh pr merge 1", origins=origins))  # the hook cwd
        self.assertIsNone(check("cd /repos/other && ci-main-status --merge-gate dotfiles && pr-body-check dotfiles 1 && gh pr merge 1", origins=origins))
        self.assertIsNone(check("cd /repos/coord && ci-main-status --merge-gate coordinator && pr-body-check coordinator 1 && cd /repos/other && gh pr merge 1", origins=origins))
        self.assertIsNone(check("ci-main-status --merge-gate x && pr-body-check x 1 && gh pr merge 1 -R cartwmic/dotfiles", origins=origins))  # -R decides, not the cwd
        self.assertIsNone(check("cd /nowhere && ci-main-status --merge-gate x && pr-body-check x 1 && gh pr merge 1", origins=origins))
        self.assertIsNone(check("cd $d && ci-main-status --merge-gate x && pr-body-check x 1 && gh pr merge 1", origins=origins))
        homelab = {"/repos/hl": "git@github.com:cartwmic/cartwmic-homelab-v2.git", "/repos/other": "https://github.com/cartwmic/dotfiles.git"}
        self.assertIn("cartwmic-homelab-v2/scripts/merge-pr.sh N SHA", check("cd /repos/hl && gh pr merge 1 --squash", origins=homelab))
        self.assertIn("cartwmic-homelab-v2/scripts/merge-pr.sh N SHA", check("cd /repos/hl && ci-main-status --merge-gate homelab && pr-body-check homelab 1 && gh pr merge 1", origins=homelab))
        self.assertIsNone(check("cd /repos/hl && ci-main-status --merge-gate x && pr-body-check x 1 && cd /repos/other && gh pr merge 1", origins=homelab))
        self.assertIsNone(check("cd /repos/hl && ci-main-status --merge-gate x && pr-body-check x 1 && gh pr merge 1 -R cartwmic/dotfiles", origins=homelab))  # -R decides

    def test_a_real_checkout_whose_origin_is_the_coordinator(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "-C", tmp, "init", "-q"], check=True)
            subprocess.run(["git", "-C", tmp, "remote", "add", "origin", "https://github.com/cartwmic/coordinator.git"], check=True)
            self.assertIn("merge-pr.sh", bash_rules.check("cd %s && ci-main-status --merge-gate coordinator && pr-body-check coordinator 1 && gh pr merge 1" % tmp,
                                                        bash_rules.Context(profile="axon-work-computer", env={}, cwd="/")))
            self.assertIsNone(bash_rules.origin_of(os.path.join(tmp, "missing")))
            self.assertIsNone(bash_rules.origin_of(None))
        with tempfile.TemporaryDirectory() as tmp:  # not a git checkout
            self.assertIsNone(bash_rules.origin_of(tmp))

    def test_a_coordinator_merge_takes_the_generic_gate_on_personal_and_the_merge_script_on_work(self):
        gated = "ci-main-status --merge-gate coordinator && pr-body-check coordinator 440 && gh pr merge 440 -R cartwmic/coordinator --merge"
        self.assertIsNone(check(gated, profile="personal", env={"LAND_RAW_MERGE": "0"}))
        self.assertIn("merge-pr.sh", check(gated, profile="axon-work-computer") or "")
        bare = check("gh pr merge 440 -R cartwmic/coordinator", profile="personal", env={"LAND_RAW_MERGE": "0"}) or ""  # no gates: still refused, with the generic text
        self.assertIn("ci-main-status --merge-gate", bare)
        self.assertNotIn("merge-pr.sh", bare)

    def test_the_other_pr_refusals_drop_the_coordinator_text_on_personal_and_keep_it_on_work(self):
        wrong_check = "ci-main-status --merge-gate acme/app && pr-body-check acme/app 5 && gh pr merge 6 -R acme/app"
        wrong_gate = "ci-main-status --merge-gate acme/app --pr 5 && pr-body-check acme/app 6 && gh pr merge 6 -R acme/app"
        for text in (wrong_check, wrong_gate):
            with self.subTest(text=text):
                personal = check(text, profile="personal", env={"LAND_RAW_MERGE": "0"}) or ""
                work = check(text, profile="axon-work-computer") or ""
                self.assertIn("ci-main-status --merge-gate", personal)
                for gone in ("merge-pr.sh", "git/coordinator", "ledger", "--owner-approved", "For cartwmic/coordinator"):
                    self.assertNotIn(gone, personal)
                self.assertIn("merge-pr.sh", work)

    def test_every_personal_merge_refusal_has_no_coordinator_playbook_or_ledger_text(self):
        bare = "gh pr merge 6 -R acme/app"
        wrong_check = "ci-main-status --merge-gate acme/app && pr-body-check acme/app 5 && gh pr merge 6 -R acme/app"
        wrong_gate = "ci-main-status --merge-gate acme/app --pr 5 && pr-body-check acme/app 6 && gh pr merge 6 -R acme/app"
        for text in (bare, wrong_check, wrong_gate):
            with self.subTest(text=text):
                personal = (check(text, profile="personal", env={"LAND_RAW_MERGE": "0"}) or "").lower()
                self.assertIn("ci-main-status --merge-gate", personal)
                self.assertIn("loop_engine_bump.py or agent_kit_bump.py", personal)
                for gone in ("coordinator", "playbook edit", "playbook/batch", "digest", "ledger", "owner-approved", "merge-pr.sh"):
                    self.assertNotIn(gone, personal)
                work = check(text, profile="axon-work-computer") or ""
                for kept in ("a playbook edit is made only by the coordinator", "daily digest", "--owner-approved ASK"):
                    self.assertIn(kept, work)

    def test_the_gated_paths_are_not_gh_commands_the_hook_sees(self):
        for text in ["~/git/coordinator/scripts/merge-pr.sh 440",
                     "COORDINATOR_STATE_DIR=$HOME/.local/share/coordinator node --experimental-strip-types ~/git/coordinator/src/playbook/cli.ts retire fab9b713 --pr",
                     "loop_engine_bump.py v0.49.1", "agent_kit_bump.py v1.4.0", "gh pr view 12", "gh pr list", "echo gh pr merge 12",
                     "git merge main"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_the_work_profile_runs_it_and_no_profile_or_termux_does_not(self):
        self.assertIsNotNone(check("gh pr merge 12", profile="axon-work-computer"))
        self.assertIsNone(check("ci-main-status --merge-gate acme/app && pr-body-check acme/app 12 && gh pr merge 12 -R acme/app", profile="axon-work-computer"))
        for profile in ("termux", None):
            self.assertIsNone(check("gh pr merge 12", profile=profile))


class PrBody(unittest.TestCase):
    # a name mktemp made: /tmp/pr-N-body.XXXXXX with the six X filled in (a digit or an uppercase letter among them)
    C = "/tmp/pr-new-body.aB3xY9"   # a create: no PR number yet
    E = "/tmp/pr-5-body.aB3xY9"     # an edit of PR 5

    def test_a_title_the_check_was_not_given_is_refused(self):
        c, e = self.C, self.E
        for text in ["pr-body-check --body-file %s && gh pr create --title t --body-file %s" % (c, c),
                     "pr-body-check --body-file %s --title other && gh pr create --title t --body-file %s" % (c, c),
                     "pr-body-check --body-file %s && gh pr edit 5 --title t --body-file %s" % (e, e)]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("was not given", message)
                self.assertIn("pr-body-check --body-file F --title T && gh pr", message)
        # a PR given no --title (an edit that keeps it) needs none on the check
        self.assertIsNone(check("pr-body-check --body-file %s && gh pr edit 5 --body-file %s" % (e, e)))

    def test_gh_short_title_flag_is_read_like_the_long_one(self):
        c, e = self.C, self.E
        for form in ("-t 'Fix task-12'", "-t='Fix task-12'", "-t'Fix task-12'", "--title='Fix task-12'"):
            for verb, f in (("create", c), ("edit 5", e)):
                text = "pr-body-check --body-file %s && gh pr %s %s --body-file %s" % (f, verb, form, f)
                with self.subTest(text=text):
                    self.assertIn("was not given", check(text))
        for form in ("-t t", "-t=t", "-tt"):
            text = "pr-body-check --body-file %s --title t && gh pr create %s --body-file %s" % (c, form, c)
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_a_title_only_edit_needs_a_check_that_saw_the_title(self):
        e = self.E
        for text in ["gh pr edit 5 --title t", "gh pr edit 5 -t t", "pr-body-check --body-file %s --title other && gh pr edit 5 --title t" % e,
                     "pr-body-check --body-file %s && gh pr edit 5 -t t" % e]:
            with self.subTest(text=text):
                self.assertIn("was not given", check(text))
        for text in ["pr-body-check --body-file %s --title t && gh pr edit 5 --title t" % e, "pr-body-check --body-file %s --title t && gh pr edit 5 -t t" % e,
                     "gh pr edit 5 --add-label x"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_one_check_must_have_seen_both_the_file_and_the_title(self):
        c, g = self.C, "/tmp/pr-new-body.zZ9yY8"
        text = "pr-body-check --body-file %s --title t && pr-body-check --body-file %s && gh pr create --title t --body-file %s" % (g, c, c)
        self.assertIn("was not given", check(text))
        self.assertIsNone(check("pr-body-check --body-file %s --title t && gh pr create --title t --body-file %s" % (c, c)))

    def test_a_create_or_edit_without_the_check_names_the_chained_form(self):
        for text in ["gh pr create --title t --body-file %s" % self.C, "gh pr edit 5 --body-file %s" % self.E, "gh pr create -F %s" % self.C,
                     "gh pr create --body-file=%s" % self.C, "gh pr new --body-file %s" % self.C, "gh -R cartwmic/dotfiles pr edit 5 -F %s" % self.E,
                     "sh -c 'gh pr create --body-file %s'" % self.C, "cd /tmp && gh pr create --body-file pr-new-body.aB3xY9",
                     "echo $(gh pr create --body-file %s)" % self.C]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("refused in agent sessions", message)
                self.assertIn("pr-body-check --body-file F --title T && gh pr", message)
                self.assertIn("agent bookkeeping", message)
                self.assertIn("the PR's agent record (`pr-record path <repo>#N` prints where; playbook 5a05bfe8)", message)
                self.assertIn("a Proven section as plain prose, playbook f5a367b5", message)  # the Proven section stays; only its tables and job ids move
                self.assertIn("a table in the Proven section", message)

    def test_the_check_chained_with_the_same_file_is_allowed(self):
        c, e = self.C, self.E
        for text in ["pr-body-check --body-file %s && gh pr create --body-file %s" % (c, c),
                     "pr-body-check --body-file %s --title t && gh pr create --title t --body-file %s" % (c, c),  # the form the refusal names
                     "pr-body-check --title t --body-file %s && gh pr edit 5 --title t --body-file %s" % (e, e),
                     "pr-body-check --body-file %s && gh pr edit 5 --body-file %s" % (e, e),
                     "pr-body-check --body-file=%s && gh pr create -F %s" % (c, c),
                     "pr-body-check --body-file %s && gh pr new --body-file=%s" % (c, c),
                     "cd /tmp && pr-body-check --body-file pr-new-body.aB3xY9 && gh pr create --body-file pr-new-body.aB3xY9 -R cartwmic/coordinator",
                     "pr-body-check --body-file %s && sh -c 'gh pr create --body-file %s'" % (c, c),
                     "pr-body-check --body-file %s &&\n gh pr create --body-file %s" % (c, c),
                     "pr-body-check --body-file /tmp/pr-new-body.zZ9yY8 && pr-body-check --body-file %s && gh pr create --body-file %s" % (c, c)]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_a_different_file_or_a_broken_chain_is_refused(self):
        c, e, other = self.C, self.E, "/tmp/pr-new-body.zZ9yY8"
        for text in ["pr-body-check --body-file %s && gh pr create --body-file %s" % (other, c),
                     "pr-body-check --body-file %s && gh pr edit 5 -F %s" % (other, e),
                     "pr-body-check --body-file %s; gh pr create --body-file %s" % (c, c),
                     "pr-body-check --body-file %s || gh pr create --body-file %s" % (c, c),
                     "pr-body-check --body-file %s & gh pr create --body-file %s" % (c, c),
                     "gh pr create --body-file %s && pr-body-check --body-file %s" % (c, c),
                     "pr-body-check cartwmic/dotfiles 5 && gh pr create --body-file %s" % c,  # the saved-PR form reads no file
                     "ci-main-status x && gh pr create --body-file %s" % c]:
            with self.subTest(text=text):
                self.assertIn("pr-body-check --body-file F", check(text))

    def test_a_body_that_is_not_a_checked_file_is_refused(self):
        c = self.C
        for text in ["gh pr create --title t --body 'text'", "gh pr create -b text", "gh pr create --body=text", "gh pr edit 5 --body text",
                     "gh pr create --fill", "gh pr create --title t", "gh pr create", "gh pr create --web",
                     "pr-body-check --body-file - && gh pr create --body-file -", "gh pr create --body-file -",
                     "pr-body-check --body-file %s && gh pr create --title t --body 'text'" % c]:
            with self.subTest(text=text):
                self.assertIn("pr-body-check --body-file F", check(text))

    def test_a_refused_edit_names_pr_redact_for_a_merged_or_closed_description(self):
        for text in ["gh pr edit 5 --body text", "gh api -X PATCH repos/o/r/pulls/5 -f body=x"]:
            with self.subTest(text=text):
                self.assertIn("`pr-redact --repo OWNER/REPO --pr N --replacements FILE`", check(text))
        self.assertNotIn("pr-redact", check("gh pr create --title t --body 'text'"))  # a create has no merged pull request to redact

    def test_an_edit_that_sets_no_body_and_other_pr_commands_pass(self):
        for text in ["gh pr edit 5 --add-label x", "gh pr view 5", "gh pr list", "gh pr merge 5 --body-file x",
                     "echo gh pr create", "gh issue create --body-file /tmp/pr-body.md", "gh issue edit 5 --body-file /tmp/pr-body.md"]:
            with self.subTest(text=text):
                self.assertNotIn("pr-body-check --body-file F", check(text) or "")
                self.assertNotIn("mktemp", check(text) or "")

    def test_the_coordinator_is_not_exempt(self):
        c = self.C
        self.assertIn("pr-body-check --body-file F", check("gh pr create -R cartwmic/coordinator --body-file %s" % c))
        self.assertIsNone(check("pr-body-check --body-file %s && gh pr create -R cartwmic/coordinator --body-file %s" % (c, c)))

    def test_the_work_profile_runs_it_and_no_profile_or_termux_does_not(self):
        for text in ("gh pr create --body 'x'", "gh pr edit 5 --body-file /tmp/pr-body.md", "gh pr create --body-file /tmp/pr-body.md"):
            self.assertIsNotNone(check(text, profile="axon-work-computer"))
            for profile in ("termux", None):
                self.assertIsNone(check(text, profile=profile))


class PrBodyNamesPrOpen(unittest.TestCase):
    """The refusal names `pr-open` as the shortest path, with its exact command form, and `pr-open` itself is not refused."""

    def test_a_create_refusal_names_the_pr_open_create_form(self):
        for text in ["gh pr create --title t --fill", "gh pr create --title t --body-file /tmp/pr-body.md", "gh pr new --body 'x'"]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("Shortest path: `pr-open --title T --body-file F [--draft]`", message)
                self.assertIn("never reads the agent record", message)
                self.assertIn("pr-body-check <owner/repo> <pr> --skip-intent-review", message)
                self.assertIn("pr-body-check --body-file F --title T && gh pr create --title T", message)  # the chained form is still named

    def test_an_edit_refusal_names_the_pr_open_edit_form(self):
        for text in ["gh pr edit 5 --body 'x'", "gh pr edit 5 --body-file /tmp/pr-5-body.md"]:
            with self.subTest(text=text):
                self.assertIn("`pr-open --edit N --body-file F`", check(text))

    def test_the_body_file_name_refusal_names_it_too(self):
        self.assertIn("Or use `pr-open --title T --body-file F [--draft]`", check("pr-body-check --body-file /tmp/pr-body.md && gh pr create --body-file /tmp/pr-body.md"))
        self.assertIn("Or use `pr-open --edit N --body-file F`", check("pr-body-check --body-file /tmp/pr-body.md && gh pr edit 5 --body-file /tmp/pr-body.md"))

    def test_pr_open_itself_passes_the_hook(self):
        for text in ["pr-open --title t --body-file /tmp/pr-body.md", "pr-open --edit 5 --body-file /tmp/pr-body.md", "pr-open --title t --body-file - --draft"]:
            with self.subTest(text=text):
                self.assertIsNone(check(text))


@on_work
class IssueBody(unittest.TestCase):
    """`gh issue create` is refused and names `issue-open`, where the profile's coordinator checkout holds the claims command (src/claims/cli.ts)."""
    REFUSED = ["gh issue create --title t --body x", "gh issue create -t t -F body.md", "gh issue new --title t", "gh -R cartwmic/x issue create --title t", "gh issue -R cartwmic/x create",
               "gh issue create --repo cartwmic/x --title t --body-file /tmp/b.md --label bug", "cd /tmp && gh issue create --title t", "echo x | gh issue create --title t --body-file -",
               "sh -c 'gh issue create --title t'", "sudo gh issue create --title t", "gh api repos/cartwmic/x/issues -f title=t -f body=b", "gh api -X POST repos/cartwmic/x/issues --input /tmp/i.json",
               "gh api --method=POST https://api.github.com/repos/cartwmic/x/issues -F title=t"]
    PASSES = ["gh issue edit 5 --add-label bug", "gh issue comment 5", "gh issue list", "gh issue view 5", "gh issue close 5", "gh issue status",
              "issue-open --title t --body-file /tmp/b.md", "issue-open --title t --body-file - --dry-run", "echo gh issue create", "grep 'gh issue create' notes.md",
              "gh api repos/cartwmic/x/issues", "gh api repos/cartwmic/x/issues/5/comments -f body=hi", "gh api -X GET repos/cartwmic/x/issues -f labels=bug", "gh pr list"]

    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        (Path(self.repo) / "src/claims").mkdir(parents=True)
        (Path(self.repo) / "src/claims/cli.ts").write_text("// stub\n")

    def issue_check(self, text, **kw):
        kw.setdefault("coordinator_repo", self.repo)
        return check(text, **kw)

    def test_each_form_is_refused_and_names_issue_open(self):
        for text in self.REFUSED:
            with self.subTest(text=text):
                message = self.issue_check(text)
                self.assertIn("issue-open --title T --body-file F", message or "")
                self.assertIn("refused in agent sessions", message)

    def test_other_issue_commands_and_issue_open_pass(self):
        for text in self.PASSES:
            with self.subTest(text=text):
                self.assertIsNone(self.issue_check(text))

    def test_the_refusal_does_not_borrow_the_pr_body_text(self):
        message = self.issue_check("gh issue create --title t")
        for text in ("pr-body-check --body-file F", "mktemp", "pr-open"):
            self.assertNotIn(text, message)
        self.assertIn("`claims ran --expect-exit N -- <cmd>`", message)

    def test_the_work_profile_runs_it_and_personal_termux_and_no_profile_do_not(self):
        """The personal profile reads no coordinator checkout, so it never arms the rule (the claims command is the coordinator's)."""
        self.assertIsNotNone(self.issue_check("gh issue create --title t", profile="axon-work-computer"))
        for profile in ("personal", "termux", None):
            self.assertIsNone(self.issue_check("gh issue create --title t", profile=profile))

    def test_it_waits_until_the_claims_command_is_in_the_checkout(self):
        (Path(self.repo) / "src/claims/cli.ts").unlink()
        for text in ("gh issue create --title t", "gh api repos/cartwmic/x/issues -f title=t"):
            self.assertIsNone(self.issue_check(text))
        self.assertIsNone(self.issue_check("gh issue create --title t", coordinator_repo=str(Path(self.repo) / "missing")))

    def test_with_no_instance_file_it_looks_in_git_coordinator_under_home(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        self.assertIsNone(check("gh issue create --title t", env={"HOME": home}))
        (Path(home) / "git/coordinator/src/claims").mkdir(parents=True)
        (Path(home) / "git/coordinator/src/claims/cli.ts").write_text("// stub\n")
        self.assertIn("issue-open", check("gh issue create --title t", env={"HOME": home}))

    def test_the_issue_create_flags_are_read_so_a_value_is_not_taken_for_an_operand(self):
        gh = bash_rules.gh_command(["issue", "new", "--type", "bug", "-t", "T", "-F", "f", "-R", "o/r"])
        self.assertEqual((gh.group, gh.verb, gh.operands), ("issue", "create", []))
        self.assertEqual([gh.argv.value(n) for n in ("type", "title", "body-file", "repo")], ["bug", "T", "f", "o/r"])  # `type` is on the issue row only, not the pr one

    def test_the_refusal_writes_a_reason_for_the_guard_log(self):
        found = bash_rules.refusal("gh issue create --title t", bash_rules.Context(**dict(ctx(coordinator_repo=self.repo)._asdict(), platform="linux")))
        self.assertEqual(found[0], "issue_body")
        self.assertEqual(found[1].log, {"reason": "issue created without issue-open", "effects": "body issue-create title"})
        self.assertEqual(found[2], "gh issue create")
        api = bash_rules.refusal("gh api repos/cartwmic/x/issues -f title=SECRETVALUE", bash_rules.Context(**dict(ctx(coordinator_repo=self.repo)._asdict(), platform="linux")))
        self.assertNotIn("SECRETVALUE", json.dumps(api[1].log))

    def test_the_api_route_refusal_teaches_the_expected_exit_too(self):
        api = bash_rules.refusal("gh api repos/cartwmic/x/issues -f title=t", bash_rules.Context(**dict(ctx(coordinator_repo=self.repo)._asdict(), platform="linux")))
        self.assertIn("`claims ran --expect-exit N -- <cmd>`", api[1])


class PublicComment(unittest.TestCase):
    """A comment or review that carries text goes through `public-text-check` first, unless its repository is known to be private."""
    ORIGINS = {"/work": "https://github.com/cartwmic/dotfiles.git"}
    F = "/tmp/comment.aB3xY9"

    def comment(self, text, visible="public", **kw):
        asked = []
        message = check(text, origins=self.ORIGINS, visibility=lambda repo: asked.append(repo) or visible, **kw)
        return message, asked

    def test_text_posted_without_the_check_is_refused_and_names_the_check(self):
        for text in ("gh pr comment 5 --body hi", "gh issue comment 5 -b hi", "gh pr review 5 --comment --body hi", "gh pr comment 5 --body-file %s" % self.F,
                     "gh pr comment 5 --body-file - < /tmp/x", "sh -c 'gh issue comment 5 --body hi'", "gh -R cartwmic/x pr comment 5 --body hi"):
            with self.subTest(text=text):
                message, _ = self.comment(text)
                self.assertIn("public-text-check --repo", message or "")
                self.assertIn("PUBLIC_TEXT_SKIP", message)

    def test_a_check_of_that_file_for_that_repository_earlier_in_the_and_list_passes(self):
        for text in ("public-text-check --repo cartwmic/dotfiles --file comment=%s && gh pr comment 5 --body-file %s" % (self.F, self.F),
                     "public-text-check --repo=cartwmic/x --file comment=%s && gh issue comment 5 --repo cartwmic/x --body-file %s" % (self.F, self.F),
                     "PUBLIC_TEXT_SKIP=x public-text-check --repo cartwmic/dotfiles --file comment=%s && gh pr review 5 --body-file %s" % (self.F, self.F)):
            with self.subTest(text=text):
                self.assertIsNone(self.comment(text)[0])

    def test_a_check_of_another_file_or_another_repository_or_a_body_surface_does_not_count(self):
        for text in ("public-text-check --repo cartwmic/dotfiles --file comment=/tmp/other && gh pr comment 5 --body-file %s" % self.F,
                     "public-text-check --repo cartwmic/x --file comment=%s && gh pr comment 5 --body-file %s" % (self.F, self.F),
                     "public-text-check --repo cartwmic/dotfiles --file body=%s && gh pr comment 5 --body-file %s" % (self.F, self.F),
                     "public-text-check --repo cartwmic/dotfiles --file comment=%s ; gh pr comment 5 --body-file %s" % (self.F, self.F),
                     "public-text-check --repo cartwmic/dotfiles --file comment=%s || gh pr comment 5 --body-file %s" % (self.F, self.F)):
            with self.subTest(text=text):
                self.assertIsNotNone(self.comment(text)[0])

    def test_a_url_names_the_repository_whatever_the_checkout_is(self):
        message, asked = self.comment("gh pr comment https://github.com/someone/else/pull/5 --body hi", visible="public")
        self.assertIsNotNone(message)
        self.assertEqual(asked, ["someone/else"])
        message, asked = self.comment("gh issue comment https://github.com/someone/else/issues/5 --body hi", visible="private")
        self.assertEqual((message, asked), (None, ["someone/else"]))
        checked = "public-text-check --repo someone/else --file comment=%s && gh pr comment https://github.com/someone/else/pull/5 --body-file %s" % (self.F, self.F)
        self.assertIsNone(self.comment(checked)[0])

    def test_a_visibility_query_is_not_a_check_of_the_file(self):
        text = "public-text-check --repo cartwmic/dotfiles --visibility --file comment=%s && gh pr comment 5 --body-file %s" % (self.F, self.F)
        self.assertIsNotNone(self.comment(text)[0])

    def test_a_private_repository_is_not_refused_and_an_unknown_one_is(self):
        self.assertIsNone(self.comment("gh pr comment 5 --body hi", visible="private")[0])
        self.assertIsNotNone(self.comment("gh pr comment 5 --body hi", visible="unknown")[0])
        message, asked = self.comment("gh -R cartwmic/x issue comment 5 --body hi", visible="private")
        self.assertEqual((message, asked), (None, ["cartwmic/x"]))

    def test_a_command_that_posts_no_text_or_is_not_a_comment_passes(self):
        for text in ("gh pr review 5 --approve", "gh pr comment 5 --edit-last", "gh pr view 5", "gh pr list", "echo gh pr comment 5 --body hi", "gh issue comment 5"):
            with self.subTest(text=text):
                self.assertIsNone(self.comment(text)[0])

    def test_an_unknown_flag_is_refused_and_a_repo_that_cannot_be_told_is_refused(self):
        self.assertIn("--frobnicate", self.comment("gh pr comment 5 --frobnicate --body hi")[0])
        message = check("gh pr comment 5 --body hi", visibility=lambda repo: "public")  # no origin known here, no -R
        self.assertIsNotNone(message)

    def test_it_runs_where_the_other_gates_run_and_nowhere_else(self):
        for profile in ("personal", "axon-work-computer"):
            self.assertIsNotNone(self.comment("gh pr comment 5 --body hi", profile=profile)[0])
        for profile in ("termux", None):
            self.assertIsNone(self.comment("gh pr comment 5 --body hi", profile=profile)[0])


@on_work
class StatusWrite(unittest.TestCase):
    """An agent's `gh api` call that writes a commit status is refused on both desktop profiles: only CI should report its results."""
    REFUSED = ["gh api -X POST repos/cartwmic/x/statuses/0123abc -f state=success -f context=merge-gate/passed", "gh api --method POST repos/o/r/statuses/0123abc -f state=success",
               "gh api -X post repos/o/r/statuses/0123abc -f state=success", "gh api repos/o/r/statuses/0123abc -f state=success", "gh api repos/o/r/statuses/0123abc -F state=success",
               "gh api repos/o/r/statuses/0123abc --input /tmp/s.json", "gh api -X POST repositories/123/statuses/0123abc -f state=success",
               "gh api -X POST https://api.github.com/repos/o/r/statuses/0123abc -f state=success", "gh api -X POST repos/o/r/statuses/0123abc/ -f state=success",
               "gh api -XPOST repos/o/r/statuses/0123abc -f state=success", "gh api --method=POST repos/o/r/statuses/0123abc -f state=success",
               "gh api -X POST repos/o/r/statuses/0123abc --a-flag-gh-adds-later -f state=success", "cd /tmp && gh api -X POST repos/o/r/statuses/0123abc -f state=success",
               "sh -c 'gh api -X POST repos/o/r/statuses/0123abc -f state=success'", "GH_TOKEN=x gh api -X POST repos/o/r/statuses/0123abc -f state=success", "echo 1 | gh api repos/o/r/statuses/0123abc -f state=success",
               "gh api -X POST repos/o/r/statuses/0123%61bc -f state=success", "gh api -X POST repos/o/r/./statuses/0123abc -f state=success",
               "gh api -X POST repos/o/r/x/../statuses/0123abc -f state=success", "gh api -X POST repos/o/r/statuse%73/0123abc -f state=success"]
    PASSES = ["gh api repos/o/r/statuses/0123abc", "gh api repos/o/r/commits/0123abc/statuses", "gh api repos/o/r/commits/0123abc/status --jq .state", "gh api -X GET repos/o/r/statuses/0123abc -f per_page=1",
              "gh api -X POST repos/o/r/issues/5/comments -f body=hi", "gh api -X POST repos/o/r/check-runs -f name=x", "gh api user", "gh pr list", "gh pr view 5 --json statusCheckRollup",
              "echo gh api -X POST repos/o/r/statuses/0123abc", "grep 'repos/o/r/statuses' notes.md", "ci-main-status dotfiles", "ci-main-status --merge-gate dotfiles"]
    PROFILES = ("personal", "axon-work-computer")

    def test_each_spelling_is_refused_on_both_desktop_profiles_and_the_message_names_the_status_read(self):
        for profile in self.PROFILES:
            for text in self.REFUSED:
                with self.subTest(profile=profile, text=text):
                    message = check(text, profile=profile)
                    self.assertIn("gh api repos/<o>/<r>/commits/<sha>/status", message or "")
                    self.assertIn("Only CI should report its results", message)

    def test_reads_and_every_other_write_pass(self):
        for profile in self.PROFILES:
            for text in self.PASSES:
                with self.subTest(profile=profile, text=text):
                    self.assertIsNone(check(text, profile=profile))

    def test_termux_and_no_profile_have_no_pr_gates(self):
        for profile in ("termux", None):
            self.assertIsNone(check("gh api -X POST repos/o/r/statuses/0123abc -f state=success", profile=profile))

    def test_only_the_status_effect_is_acted_on_so_the_rest_of_the_surface_table_stays_off(self):
        """status_write_rule acts on the STATUS effect of gh_surface's verdict only. The other verdicts (a merge by `gh api`, a PR-text write, an issue delete) belong to the merge, PR-body and issue-body rules, so this rule does not refuse them."""
        for text in ("gh api -X PUT repos/o/r/pulls/5/merge -f merge_method=squash", "gh api -X POST repos/o/r/merges -f base=main -f head=t", "gh api -X POST repos/o/r/git/refs -f ref=refs/heads/x -f sha=y",
                     "gh issue delete 5", "gh pr revert 5", "gh api -X PATCH repos/o/r/issues/5 -f state=closed"):
            with self.subTest(text=text):
                found = bash_rules.refusal(text, bash_rules.Context(**dict(ctx(profile="personal")._asdict(), platform="linux")))
                self.assertNotEqual(found[0] if found else None, "status_write")

    def test_the_refusal_writes_a_reason_for_the_guard_log_and_never_the_field_values(self):
        found = bash_rules.refusal("gh api -X POST repos/o/r/statuses/0123abc -f state=success -f description=SECRETVALUE", bash_rules.Context(**dict(ctx(profile="personal")._asdict(), platform="linux")))
        self.assertEqual(found[0], "status_write")
        self.assertEqual(found[1].log, {"reason": "a commit status written by an agent"})
        self.assertNotIn("SECRETVALUE", json.dumps(found[1].log) + found[2])


class StatusWriteRealHook(unittest.TestCase):
    """The real hook script on each profile's render, as the Bash tool's JSON payload reaches it. The merge gate's own `gh` (in the workflow) and `ci-main-status`'s receipts are not an agent command line, so they are never seen."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hooks = {}
        for profile in StatusWrite.PROFILES:
            directory = Path(cls.tmp) / profile
            shutil.copytree(hooks_render.hooks_dir(profile), directory)
            (directory / "profile").write_text(profile + "\n")
            cls.hooks[profile] = directory
        cls.log = Path(cls.tmp) / "guard.jsonl"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_hook(self, profile, command):
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_PROFILE")}
        env.update(AGENT_HARNESS_GUARD_LOG=str(self.log))
        payload = {"tool_name": "Bash", "cwd": self.tmp, "tool_input": {"command": command}}
        return _run_hook_proc(self.hooks[profile] / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)

    def test_a_status_post_exits_2_on_both_profiles_and_a_read_exits_0(self):
        for profile in StatusWrite.PROFILES:
            with self.subTest(profile=profile):
                refused = self.run_hook(profile, "gh api -X POST repos/o/r/statuses/" + "a" * 40 + " -f state=success -f context=merge-gate/passed")
                self.assertEqual(refused.returncode, 2, refused.stderr)
                self.assertIn("refused in agent sessions", refused.stderr)
                self.assertIn("gh api repos/<o>/<r>/commits/<sha>/status", refused.stderr)
                for allowed in ("gh api repos/o/r/commits/" + "a" * 40 + "/statuses", "ci-main-status dotfiles", "gh pr merge 5"):
                    self.assertNotIn("commit status", self.run_hook(profile, allowed).stderr, allowed)

    def test_one_guard_log_line_for_the_refusal(self):
        self.log.unlink(missing_ok=True)
        self.run_hook("personal", "gh api repos/o/r/statuses/abc -f state=success")
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([l["rule"] for l in lines], ["status_write"])


class IssueBodyRealHook(unittest.TestCase):
    """The real hook script, as the Bash tool's JSON payload reaches it, with the coordinator checkout named by AGENT_HARNESS_COORDINATOR_REPO."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hooks = Path(cls.tmp) / "hooks"
        shutil.copytree(HOOKS, cls.hooks)
        (cls.hooks / "profile").write_text("axon-work-computer\n")
        cls.repo = Path(cls.tmp) / "coordinator"
        (cls.repo / "src/claims").mkdir(parents=True)
        (cls.repo / "src/claims/cli.ts").write_text("// stub\n")
        cls.log = Path(cls.tmp) / "guard.jsonl"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_hook(self, command, repo=None):
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_PROFILE", "AGENT_HARNESS_COORDINATOR_REPO")}
        env.update(AGENT_HARNESS_GUARD_LOG=str(self.log), AGENT_HARNESS_COORDINATOR_REPO=str(repo or self.repo))
        payload = {"tool_name": "Bash", "cwd": self.tmp, "tool_input": {"command": command}}
        return _run_hook_proc(self.hooks / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)

    def test_a_bare_issue_create_exits_2_naming_issue_open_and_issue_open_exits_0(self):
        refused = self.run_hook("gh issue create --title t --body-file /tmp/b.md")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("refused in agent sessions", refused.stderr)
        self.assertIn("issue-open --title T --body-file F", refused.stderr)
        for allowed in ("issue-open --title t --body-file /tmp/b.md", "gh issue list", "gh issue edit 5 --add-label bug"):
            self.assertEqual(self.run_hook(allowed).returncode, 0, allowed)
        edit = self.run_hook("gh issue edit 5 --body-file /tmp/b.md")  # reversed: an issue's text has no checked route until `issue-open --edit` (dotfiles issue 890)
        self.assertEqual(edit.returncode, 2)
        self.assertIn("dotfiles issue 890", edit.stderr)

    def test_one_guard_log_line_for_the_refusal(self):
        self.log.unlink(missing_ok=True)
        self.run_hook("gh issue create --title t")
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([(l["rule"], l["matched"]) for l in lines], [("issue_body", "gh issue create")])

    def test_it_passes_while_the_checkout_has_no_claims_command(self):
        self.assertEqual(self.run_hook("gh issue create --title t", repo=Path(self.tmp) / "none").returncode, 0)


class PrBodyViaApi(unittest.TestCase):
    """`gh api` that writes a pull request's title or body is refused (dotfiles#451, and every title since): gh_surface reads the endpoint, the method and the fields, and the refusal names `pr-open`."""
    REFUSED = ["gh api -X PATCH repos/cartwmic/x/pulls/1 -f body=hi",
               "gh api --method PATCH repos/cartwmic/x/pulls/1 -F body=@/tmp/b",
               "gh api --method=PATCH repos/cartwmic/x/pulls/1 --raw-field body=hi",
               "gh api repos/cartwmic/x/pulls -f title=t -f head=h -f base=main -f body=hi",
               "gh api repos/{owner}/{repo}/pulls --field body=hi",
               "gh api -X POST /repos/cartwmic/x/pulls --input /tmp/pr.json",
               "gh api -H 'Accept: application/json' repos/cartwmic/x/pulls/7/ -X PATCH -f body=hi",
               "sh -c 'gh api -X PATCH repos/cartwmic/x/pulls/1 -f body=hi'",
               "echo ok && gh api -X PATCH repos/cartwmic/x/pulls/1 -f body=hi",
               # attached shorthand values, which gh reads the same way (round-1 note n3)
               "gh api -XPATCH repos/cartwmic/x/pulls/1 -fbody=hi",
               "gh api -X PATCH repos/cartwmic/x/pulls/1 -f=body=hi",
               "gh api -X PATCH repos/cartwmic/x/pulls/1 -Fbody=@/tmp/b",
               "gh api -X PATCH repos/cartwmic/x/pulls/1 -F=body=@/tmp/b",
               "gh api -X PATCH repos/cartwmic/x/pulls/1 --field=body=hi",
               "gh api -X PATCH repos/cartwmic/x/pulls/1 --raw-field=body=hi",
               "gh api -X=PATCH repos/cartwmic/x/pulls/1 -f body=hi",
               # the endpoint spelled another way
               "gh api -X PATCH repositories/123/pulls/5 -f body=hi", "gh api -X PATCH https://api.github.com/repos/cartwmic/x/pulls/5 -f body=hi"]
    ISSUES_REFUSED = ["gh api -X PATCH repos/cartwmic/x/issues/1 -f body=hi",   # a PR is an issue: this can set a PR body (round-1 note n1)
                      "gh api repos/cartwmic/x/issues/12 -X PATCH -F body=@/tmp/b",
                      "gh api -XPATCH repos/cartwmic/x/issues/12 -fbody=hi",
                      "gh api --method PATCH /repos/cartwmic/x/issues/3/ --input /tmp/i.json"]
    PASSED = ["gh api repos/cartwmic/x/pulls/1",
              "gh api -X GET repos/cartwmic/x/pulls/1 -f body=hi", "gh api -XGET repos/cartwmic/x/pulls/1 -f body=hi",
              "gh api --method=get repos/cartwmic/x/pulls/1 -fbody=hi",
              "gh api repos/cartwmic/x/pulls/1/comments -f body=hi",
              "gh api repos/cartwmic/x/issues/1 -X PATCH -f state=closed",
              "gh api repos/cartwmic/x/issues/1/comments -f body=hi",
              "gh api repos/cartwmic/x/issues/1 -X GET -f body=hi",
              "gh api -X PATCH repos/cartwmic/x/pulls/1 -f state=closed", "gh api -X PATCH repos/cartwmic/x/pulls/1 -f base=main",
              "gh api -X GET repos/cartwmic/x/pulls/1 -f title=t", "gh api repos/cartwmic/x/issues/1 -X GET -f title=t",   # a read with fields is a query, not a write
              "gh api repos/cartwmic/x/pulls/1/comments -X POST -f title=t",
              "gh api repos/cartwmic/x/pulls --jq '.[].number'",
              "gh pr view 1", "echo gh api -X PATCH repos/cartwmic/x/pulls/1 -f body=hi",
              "pr-open --edit 1 --body-file /tmp/pr-1-body.md"]

    def test_a_pulls_call_that_sets_a_body_is_refused_and_names_pr_open(self):
        for text in self.REFUSED:
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("sets the title or body of a pull request without the check that `pr-open` runs", message)
                self.assertIn("`pr-open --title T --body-file F [--draft]`", message)
                self.assertIn("`pr-open --edit N --body-file F [--title T]`", message)

    def test_a_patch_on_an_issue_number_that_sets_a_body_is_refused_for_it_can_set_a_pr_body(self):
        for text in self.ISSUES_REFUSED:
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("the hook cannot tell a PR number from an issue number", message)
                self.assertIn("`pr-open --edit N --body-file F [--title T]`", message)
                self.assertIn("dotfiles issue 890", message)
                self.assertNotIn("gh issue edit N --body-file F", message)  # that route is refused too

    def test_other_gh_api_calls_pass(self):
        for text in self.PASSED:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    TITLE_REFUSED = ["gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t",
                     "gh api repos/cartwmic/x/pulls -f title=t -f head=h -f base=main",                 # a new PR
                     "gh api -X POST /repos/cartwmic/x/pulls -F title=t -f head=h -f base=main",
                     "gh api -X PATCH https://api.github.com/repos/cartwmic/x/pulls/1 --field=title=t",
                     "gh api -X PATCH repos/cartwmic/x/pulls/1/ -f state=open -f title=t",
                     "sh -c 'gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t'",
                     "echo ok && gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t",
                     # a check in front no longer lets a REST title through: the one checked route is `pr-open --edit N --body-file F --title T`
                     "pr-body-check --body-file /tmp/pr-1-body.aB3xY9 --title t && gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t",
                     "pr-body-check --body-file /tmp/pr-1-body.aB3xY9 --title other && gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t",
                     "pr-body-check --body-file /tmp/pr-1-body.aB3xY9 && gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=t"]
    TITLE_ISSUES_REFUSED = ["gh api -X PATCH repos/cartwmic/x/issues/1 -f title=t", "gh api repos/cartwmic/x/issues/12/ -XPATCH -Ftitle=t"]
    TITLE_FILE_REFUSED = ["gh api -X PATCH repos/cartwmic/x/pulls/1 -F title=@/tmp/t", "gh api -X PATCH repos/cartwmic/x/pulls/1 -Ftitle=@-", "gh api -X PATCH repos/cartwmic/x/pulls/1 --field=title=@/tmp/t"]

    def test_a_pulls_call_that_sets_a_title_is_refused_whatever_check_came_first(self):
        for text in self.TITLE_REFUSED:
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("sets the title or body of a pull request", message)
                self.assertIn("`pr-open --edit N --body-file F [--title T]`", message)

    def test_a_patch_on_an_issue_number_that_sets_a_title_is_refused_for_it_can_rename_a_pr(self):
        for text in self.TITLE_ISSUES_REFUSED:
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("the hook cannot tell a PR number from an issue number", message)
                self.assertIn("dotfiles issue 890", message)

    def test_a_title_read_from_a_file_is_refused_with_or_without_a_check_in_front(self):
        for text in self.TITLE_FILE_REFUSED:
            with self.subTest(text=text):
                title = text.split("title=")[1].split()[0]
                for chained in (text, "pr-body-check --body-file /tmp/pr-1-body.aB3xY9 --title %s && %s" % (title, text)):
                    self.assertIn("pr-open", check(chained) or "")

    def test_a_field_the_table_does_not_know_and_a_flag_it_does_not_know_are_refused(self):
        for text in ("gh api -X PATCH repos/cartwmic/x/pulls/1 -f subtitle=t", "gh api --newflag v -X PATCH repos/cartwmic/x/pulls/1 -f body=x", "gh api repos/cartwmic/x/contents/a --newflag"):
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("gh_surface.py", message)

    def test_the_title_rule_runs_on_the_work_profile_and_not_on_termux(self):
        self.assertIsNotNone(check(self.TITLE_REFUSED[0], profile="axon-work-computer"))
        self.assertIsNone(check(self.TITLE_REFUSED[0], profile="termux"))

    def test_the_work_profile_runs_it_and_no_profile_or_termux_does_not(self):
        self.assertIsNotNone(check(self.REFUSED[0], profile="axon-work-computer"))
        for profile in ("termux", None):
            self.assertIsNone(check(self.REFUSED[0], profile=profile))


class PrBodyViaApiLog(unittest.TestCase):
    """Each refusal of a gh api write is one JSON line in the guard log (principle 14): the route gh_surface read (method and path, no query), the effects, and whether the table lists
    the command. No field value, header, query string or file name reaches it. An allowed call writes none."""
    SECRET = "ghp_notARealToken123456789"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hooks = Path(self.tmp) / "hooks"
        shutil.copytree(HOOKS, self.hooks)
        (self.hooks / "profile").write_text("personal\n")
        self.log = Path(self.tmp) / "state" / "guard.jsonl"

    def run_hook(self, command):
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_GUARD_LOG", "AGENT_HARNESS_PROFILE")}
        env["AGENT_HARNESS_GUARD_LOG"] = str(self.log)
        payload = {"tool_name": "Bash", "cwd": self.tmp, "tool_input": {"command": command}}
        return _run_hook_proc(self.hooks / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_refusal_writes_one_line_and_an_allowed_call_writes_none(self):
        for allowed in ("gh api repos/cartwmic/x/pulls/1", "gh api -X PATCH repos/cartwmic/x/pulls/1 -f state=closed", "gh api -X GET repos/cartwmic/x/pulls/1 -f body=hi"):
            self.assertEqual(self.run_hook(allowed).returncode, 0)
        self.assertEqual(self.records(), [])
        run = self.run_hook("gh api -X PATCH repos/cartwmic/x/pulls/1 -f body=hello-body-text")
        self.assertEqual(run.returncode, 2)
        (record,) = self.records()
        self.assertEqual((record["action"], record["rule"], record["tool"], record["matched"]), ("refuse", "pr_body", "Bash", "gh api PATCH repos/cartwmic/x/pulls/1"))
        self.assertRegex(record["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")
        self.assertEqual((record["reason"], record["effects"]), ("refused by the gh_surface table", "body"))
        self.assertNotIn("hello-body-text", self.log.read_text())

    def test_a_title_refusal_logs_its_reason(self):
        run = self.run_hook("pr-body-check --body-file /tmp/pr-new-body.aB3xY9 && gh pr create --title t --body-file /tmp/pr-new-body.aB3xY9")
        self.assertEqual(run.returncode, 2)
        (record,) = self.records()
        self.assertEqual((record["rule"], record["reason"]), ("pr_body", "title not given to the check"))
        self.assertEqual(record["matched"], "gh pr create --title")
        run = self.run_hook("gh pr create --title t --body-file /tmp/pr-new-body.aB3xY9")  # a missing check is another refusal: no title reason
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("reason", self.records()[-1])

    def test_a_title_written_through_the_api_is_refused_with_or_without_a_check(self):
        for command in ("gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=hello-title-text -f state=open",
                        "pr-body-check --body-file /tmp/pr-1-body.aB3xY9 --title hello-title-text && gh api -X PATCH repos/cartwmic/x/pulls/1 -f title=hello-title-text"):
            self.assertEqual(self.run_hook(command).returncode, 2)
        self.assertEqual([(r["rule"], r["matched"], r["effects"]) for r in self.records()], [("pr_body", "gh api PATCH repos/cartwmic/x/pulls/1", "other title"),
                                                                                           ("pr_body", "gh api PATCH repos/cartwmic/x/pulls/1", "title")])
        self.assertNotIn("hello-title-text", self.log.read_text())

    def test_the_record_never_holds_a_body_a_header_a_token_or_a_query(self):
        for command in ("gh api -X PATCH repos/cartwmic/x/pulls/1 -H 'Authorization: token %s' -f body=%s -f title=%s" % ((self.SECRET,) * 3),
                        "GH_TOKEN=%s gh api repos/cartwmic/x/pulls -fbody=%s" % ((self.SECRET,) * 2),
                        "gh api -XPATCH 'repos/cartwmic/x/issues/4?access_token=%s' -F body=%s" % ((self.SECRET,) * 2),
                        "gh api -X PATCH repos/cartwmic/x/pulls/1 --raw-field=body=%s --field=title=%s" % ((self.SECRET,) * 2)):  # attached values: one word each
            self.assertEqual(self.run_hook(command).returncode, 2)
        self.assertNotIn(self.SECRET, self.log.read_text())
        self.assertEqual([r["matched"] for r in self.records()], ["gh api PATCH repos/cartwmic/x/pulls/1", "gh api POST repos/cartwmic/x/pulls", "gh api PATCH repos/cartwmic/x/issues/4",
                                                                   "gh api PATCH repos/cartwmic/x/pulls/1"])

    def test_an_input_file_refusal_logs_the_route_and_not_the_file(self):
        self.assertEqual(self.run_hook("gh api -X POST repos/cartwmic/x/pulls --input /tmp/pr.json").returncode, 2)
        (record,) = self.records()
        self.assertEqual((record["matched"], record["effects"]), ("gh api POST repos/cartwmic/x/pulls", "body issue-create pr-create title".replace("issue-create ", "")))
        self.assertNotIn("/tmp/pr.json", self.log.read_text())


class PrBodyNamesFileListFlags(unittest.TestCase):
    """The PR-body refusal names the file-list flags that let a playbook-only PR pass pr-body-check (dotfiles#454)."""

    def test_the_refusal_names_the_flags(self):
        for text in ["gh pr create --title t --fill", "gh pr edit 5 --body 'x'", "gh pr create --body-file /tmp/pr-body.md"]:
            with self.subTest(text=text):
                message = check(text)
                for flag in ("--files-file F", "--pr N [--repo R]", "--base REF"):
                    self.assertIn(flag, message)

    def test_the_wrapper_header_and_readme_name_them_too(self):
        for path in ("dot_local/bin/executable_pr-body-check.tmpl", "dot_local/share/agent-harness/README.md"):
            text = (ROOT / path).read_text()
            with self.subTest(path=path):
                for flag in ("--files-file", "--pr N", "--base REF"):
                    self.assertIn(flag, text)


class PrBodyFileName(unittest.TestCase):
    """The body file's name: not a fixed shared name, and for an edit it names the PR number (2026-11-15: /tmp/pr-body.md put #347's body on #345)."""
    FIX = "F=$(mktemp /tmp/pr-N-body.XXXXXX)"
    FIXED = ["/tmp/pr-body.md", "/tmp/body.md", "/tmp/pr-5-body.md", "/tmp/pr-5-body.markdown", "pr-body.md", "/tmp/pr345.md", "/tmp/pr-5-body"]

    def chained(self, verb, name):
        title = " --title t" if "--title t" in verb else ""  # the check gets the title the PR is given
        return "pr-body-check --body-file %s%s && gh pr %s --body-file %s" % (name, title, verb, name)

    def test_a_fixed_name_is_refused_for_create_and_edit_even_when_checked(self):
        for name in self.FIXED:
            for verb, n in (("create --title t", "N"), ("edit 5", "5")):
                with self.subTest(name=name, verb=verb):
                    message = check(self.chained(verb, name))
                    self.assertIn("F=$(mktemp /tmp/pr-%s-body.XXXXXX)" % n, message)
                    self.assertIn("a fixed name like /tmp/pr-body.md can be overwritten by another session", message)
                    self.assertIn("`%s`" % name, message)
                    self.assertNotIn("pr-body-check --body-file F --title T && gh pr", message)  # the chain is right; only the name is wrong

    def test_a_name_with_another_number_or_none_is_refused_for_an_edit(self):
        for name in ["/tmp/pr-4-body.aB3xY9", "/tmp/pr-45-body.aB3xY9", "/tmp/pr-55-body.aB3xY9", "/tmp/pr-body.aB3xY9", "/tmp/pr-345-body.aB3xY9"]:
            with self.subTest(name=name):
                message = check(self.chained("edit 5", name))
                self.assertIn("does not contain PR number 5", message)
                self.assertIn("F=$(mktemp /tmp/pr-5-body.XXXXXX)", message)

    def test_the_right_number_in_a_mktemp_name_is_allowed(self):
        for text in [self.chained("edit 345 --repo cartwmic/cartwmic-homelab-v2", "/tmp/pr-345-body.aB3xY9"),
                     self.chained("edit --repo x 345", "/tmp/pr-345-body.Qw9ErT"),
                     self.chained("edit https://github.com/o/r/pull/345", "/tmp/pr-345-body.aB3xY9"),
                     self.chained("edit 5", "/tmp/345-5-body.aB3xY9"),
                     self.chained("create --title t", "/tmp/pr-body.aB3xY9"),
                     self.chained("create --title t", "/tmp/pr-345-body.aB3xY9"),
                     self.chained("edit my-branch", "/tmp/pr-body.aB3xY9")]:  # no number to compare: only the mktemp shape counts
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_a_variable_from_mktemp_in_the_same_command_is_allowed(self):
        for text in ['F=$(mktemp /tmp/pr-345-body.XXXXXX); cat > "$F" <<\'EOF\'\nbody\nEOF\n'
                     'pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'F=$(mktemp /tmp/pr-345-body.XXXXXX) && pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'F=$(mktemp -t pr-345-body.XXXXXX) && pr-body-check --body-file ${F} && gh pr edit 345 -F ${F}',
                     'F=$(mktemp --suffix .md /tmp/pr-345-body.XXXXXX); pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'F="$(mktemp /tmp/pr-345-body.XXXXXXXX)"; pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'F=`mktemp /tmp/pr-345-body.XXXXXX`; pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'F=$(mktemp /tmp/pr-new-body.XXXXXX); pr-body-check --body-file "$F" --title t && gh pr create --title t --body-file "$F"',
                     'F=$(mktemp); pr-body-check --body-file "$F" --title t && gh pr create --title t --body-file "$F"',
                     'F=$(mktemp -p /tmp pr-345-body.XXXXXX); pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"']:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_a_variable_that_is_not_a_mktemp_name_is_refused(self):
        for text in ['F=$(mktemp /tmp/pr-4-body.XXXXXX); pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',  # wrong number
                     'F=$(mktemp); pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',  # tmp.XXXXXXXXXX names no number
                     'F=$(mktemp /tmp/pr-345-body.XXX); pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',  # too short
                     'F=/tmp/pr-345-body.md; pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',
                     'pr-body-check --body-file "$F" && gh pr edit 345 --body-file "$F"',  # F set in an earlier call: not known here
                     'F=$(mktemp /tmp/pr-345-body.XXXXXX); pr-body-check --body-file "$G" && gh pr edit 345 --body-file "$G"']:
            with self.subTest(text=text):
                self.assertIn("F=$(mktemp /tmp/pr-", check(text))

    def test_a_heredoc_that_quotes_the_fix_line_does_not_stand_in_for_the_assignment(self):
        body = "Fix: F=$(mktemp /tmp/pr-451-body.XXXXXX) and --body-file $F"
        real = 'F=$(mktemp /tmp/pr-4-body.XXXXXX); cat > "$F" <<\'EOF\'\n%s\nEOF\npr-body-check --body-file "$F" && gh pr edit 451 --body-file "$F"' % body
        self.assertIn("does not contain PR number 451", check(real))
        unassigned = 'cat > /tmp/x <<\'EOF\'\n%s\nEOF\npr-body-check --body-file "$F" && gh pr edit 451 --body-file "$F"' % body
        self.assertIn("F=$(mktemp /tmp/pr-451-body.XXXXXX)", check(unassigned))

    def test_the_real_2026_11_15_command_is_refused(self):
        real = "gh pr edit 345 --body-file /tmp/pr-body.md 2>&1 | tail -1; gh pr checks 345 2>&1 | head -3"
        for text in [real, "pr-body-check --body-file /tmp/pr-body.md && " + real]:
            with self.subTest(text=text):
                message = check(text)
                self.assertIn("F=$(mktemp /tmp/pr-345-body.XXXXXX)", message)
                self.assertIn("a fixed name like /tmp/pr-body.md can be overwritten by another session", message)


class Docker(unittest.TestCase):
    REFUSED = [
        ("docker run --rm alpine true", "docker run"),
        ("docker build -t x .", "docker build"),
        ("docker compose up -d", "docker compose up"),
        ("docker container run alpine", "docker container run"),
        ("docker image build .", "docker image build"),
        ("docker buildx build --push .", "docker buildx build"),
        ("docker builder build .", "docker builder build"),
        ("docker-compose up", "docker compose up"),
        ("docker-compose -f x.yml up -d", "docker compose up"),
        ("docker compose -f x.yml -p demo up", "docker compose up"),
        ("docker --context other run alpine", "docker run"),
        ("docker -H ssh://host build .", "docker build"),
        ("sudo docker run alpine", "docker run"),
        ("sudo -u root docker build .", "docker build"),
        ("env A=1 docker run alpine", "docker run"),
        ("timeout 200 docker run --rm alpine true", "docker run"),
        ("bash -c 'docker run alpine'", "docker run"),
        ("sh -lc \"cd /x && docker build .\"", "docker build"),
        ("cd /x && docker compose up", "docker compose up"),
        ("echo hi; docker run alpine", "docker run"),
        ("true || docker build .", "docker build"),
        ("which docker && docker run alpine | tail -3", "docker run"),
        ("x=$(docker run alpine)", "docker run"),
        ("find . -name x -exec docker build . \\;", "docker build"),
        ("run-and-wake -- docker build .", "docker build"),
    ]
    ALLOWED = [
        "docker ps", "docker ps -a --filter name=run", "docker images", "docker image ls", "docker inspect build",
        "docker manifest inspect ghcr.io/x/y@sha256:abc", "docker compose ps", "docker compose logs run", "docker compose down",
        "docker buildx ls", "docker buildx imagetools inspect x", "docker rmi x", "docker logs run", "docker version", "docker info",
        "docker-compose ps", "echo docker run", "grep 'docker run' notes.md", "git commit -m 'no docker build here'",
        "cat Dockerfile.build", "dockerd --version", "podman ps",
        "kgate -- docker build .", "run-and-wake -- kgate -- docker run alpine true", "kgate --cpu 4 -- sh -c 'docker build .'",
        "ssh kgate-host docker run alpine",
    ]

    def test_refused_with_the_fix_named(self):
        for text, spelling in self.REFUSED:
            with self.subTest(text=text):
                message = check(text) or ""
                self.assertIn("`%s` is refused in agent sessions" % spelling, message)
                self.assertIn("kgate", message)
                self.assertIn("throwaway namespace on the homelab cluster", message)

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(check(text))

    def test_only_personal_linux_runs_it(self):
        text = "docker run alpine true"
        for profile, platform, want in [("personal", "linux", True), ("personal", "darwin", False), ("axon-work-computer", "linux", False),
                                        ("axon-work-computer", "darwin", False), (None, "linux", False)]:
            with self.subTest(profile=profile, platform=platform):
                self.assertEqual(bool(check(text, profile=profile, platform=platform)), want)

    def test_the_hosts_own_platform_is_used_when_the_context_has_none(self):
        with mock.patch.object(bash_rules.sys, "platform", "darwin"):
            self.assertIsNone(bash_rules.check("docker run alpine", ctx()))
        with mock.patch.object(bash_rules.sys, "platform", "linux"):
            self.assertTrue(bash_rules.check("docker run alpine", ctx()))


class Heavy(unittest.TestCase):
    """In the agent host pod a test, journey or stress run is refused and kgate is named; kgate runs, light commands and every other machine pass."""
    REFUSED = [
        ("npx vitest run", "npx vitest"), ("vitest", "vitest"), ("vitest run --reporter=dot", "vitest"), ("bunx vitest", "bunx vitest"),
        ("pnpm exec vitest run", "pnpm exec vitest"), ("npm exec vitest", "npm exec vitest"), ("pnpm dlx vitest", "pnpm dlx vitest"),
        ("npm test", "npm test"), ("npm t", "npm t"), ("npm test -- --run foo", "npm test"), ("npm --prefix web test", "npm test"),
        ("npm run test", "npm run test"), ("npm run test:unit", "npm run test:unit"), ("npm run-script test", "npm run-script test"),
        ("npm run journeys", "npm run journeys"), ("npm run stress", "npm run stress"), ("npm run vitest", "npm run vitest"),
        ("pnpm test", "pnpm test"), ("pnpm run test:unit", "pnpm run test:unit"), ("pnpm test:unit", "pnpm test:unit"),
        ("yarn test", "yarn test"), ("yarn vitest", "yarn vitest"), ("bun test", "bun test"), ("bun run test", "bun run test"),
        ("python3 scripts/journeys.py --skip-evals", "python3 scripts/journeys.py"), ("python3 -u scripts/journeys.py", "python3 scripts/journeys.py"),
        ("stress --cpu 8", "stress"), ("stress-ng --cpu 4 --timeout 60s", "stress-ng"),
        ("timeout 900 npm test", "npm test"), ("sh -c 'cd x && npm test'", "npm test"), ("cd x && npx vitest run", "npx vitest"),
        ("run-and-wake -- npm test", "npm test"), ("heavy-gate npm test", "npm test"), ("nohup npm test &", "npm test"),
        ("sudo npm test", "npm test"), ("env CI=1 npm test", "npm test"), ("x=$(npm test)", "npm test"), ("echo hi; npm test | tail -5", "npm test"),
        ("find . -name x -exec vitest run {} \\;", "vitest"),
        ("yarn workspace web test", "yarn test"), ("yarn workspace web run test:unit", "yarn run test:unit"),
        ("node node_modules/.bin/vitest run", "node vitest"), ("node node_modules/vitest/vitest.mjs run", "node vitest"),
        ("corepack pnpm test", "pnpm test"), ("corepack npm run test:unit", "npm run test:unit"),
        ("uv run scripts/journeys.py", "journeys.py"), ("uv run python3 scripts/journeys.py --skip-evals", "python3 scripts/journeys.py"),
        # Python suites: a discover run, a run with no test names (it discovers), a module, class or file name (more than one test), a whole pytest run.
        ("python3 -m unittest discover", "python3 -m unittest discover"), ("python3 -m unittest discover -s tests/x", "python3 -m unittest discover"),
        ("python3 -m unittest discover -s tests/heavy-gate -p 'test_*.py' -v", "python3 -m unittest discover"),
        ("python3 -m unittest -v discover -s tests/x", "python3 -m unittest discover"), ("python -m unittest discover tests", "python -m unittest discover"),
        ("python3.14 -m unittest discover -s tests/x", "python3.14 -m unittest discover"), ("python3 -I -m unittest discover -s tests/x", "python3 -m unittest discover"),
        ("python3 -W ignore -m unittest discover -s tests/x", "python3 -m unittest discover"), ("python3 -munittest discover", "python3 -m unittest discover"),
        ("python3 -m unittest", "python3 -m unittest"), ("python3 -m unittest -v", "python3 -m unittest"), ("python3 -m unittest -b -f -c --locals", "python3 -m unittest"),
        ("python3 -m unittest -k foo", "python3 -m unittest"), ("python3 -m unittest --durations 5", "python3 -m unittest"),
        ("python3 -m unittest tests.x", "python3 -m unittest"), ("python3 -m unittest pkg.module.Class", "python3 -m unittest"),
        ("python3 -m unittest tests/x/test_y.py", "python3 -m unittest"),
        ("python3 -m unittest pkg.module.Class.test_a pkg.other", "python3 -m unittest"),
        ("pytest", "pytest"), ("pytest -q", "pytest"), ("pytest tests/", "pytest"), ("pytest tests/x/test_y.py", "pytest"), ("pytest -x -p no:cacheprovider tests", "pytest"),
        ("py.test tests", "pytest"), ("python3 -m pytest", "python3 -m pytest"), ("python3 -m pytest tests -x", "python3 -m pytest"), ("python -m pytest -q tests/x", "python -m pytest"),
        ("uv run pytest", "pytest"), ("uv run python3 -m pytest tests", "python3 -m pytest"), ("uv run python3 -m unittest discover -s tests/x", "python3 -m unittest discover"),
        ("PYTHONPATH=x python3 -m unittest discover -s tests/x", "python3 -m unittest discover"),
        ("timeout 900 python3 -m unittest discover -s tests/x", "python3 -m unittest discover"),
        ("cd tests/x && python3 -m unittest discover", "python3 -m unittest discover"), ("sh -c 'python3 -m unittest discover -s tests/x'", "python3 -m unittest discover"),
        ("run-and-wake -- python3 -m unittest discover -s tests/x", "python3 -m unittest discover"), ("env CI=1 python3 -m pytest", "python3 -m pytest"),
        # This repo's own suite drivers.
        ("scripts/ci-linux.sh", "ci-linux.sh"), ("./scripts/ci-linux.sh", "ci-linux.sh"), ("sh scripts/ci-linux.sh", "ci-linux.sh"), ("bash -e scripts/ci-linux.sh", "ci-linux.sh"),
        ("run-and-wake -- scripts/ci-linux.sh", "ci-linux.sh"),
        ("python3 scripts/ci-par.py tests/x", "ci-par.py"), ("scripts/ci-par.py --per-test tests/heavy-gate", "ci-par.py"), ("python3 -u scripts/ci-par.py", "ci-par.py"),
        ("scripts/test-changed", "test-changed"), ("scripts/test-changed --slow origin/main", "test-changed"), ("python3 scripts/test-changed", "test-changed"),
        # scripts/ci-suite runs a selected suite through ci-par.py: a bare run is heavy, like ci-par.py itself.
        ("scripts/ci-suite tests/agent-events", "ci-suite"), ("python3 scripts/ci-suite tests/x", "ci-suite"),
        # A runner script by its name, and a parallel run over a test folder by any program. 2026-11-30: `python3 tools/linux_check.py --jobs 6` (tests/t3-hub six times at once) took the host load to 42.
        ("python3 tools/linux_check.py --jobs 6", "linux_check.py"), ("python3 tools/linux_check.py", "linux_check.py"), ("tools/linux_check.py --jobs 6", "linux_check.py"),
        ("python3 -u tools/linux_check.py --jobs=6", "linux_check.py"), ("timeout 3000 python3 tools/linux_check.py --jobs 6", "linux_check.py"),
        ("cd tools/.. && python3 tools/linux_check.py --jobs 6", "linux_check.py"), ("run-and-wake -- python3 tools/linux_check.py --jobs 6", "linux_check.py"),
        ("python3 scripts/run_tests.py", "run_tests.py"), ("sh scripts/run-tests.sh", "run-tests.sh"), ("python3 scripts/ci-check.py --quick", "ci-check.py"),
        ("python3 scripts/test_all.py", "test_all.py"), ("uv run python3 tools/linux_check.py --jobs 6", "linux_check.py"),
        ("python3 tools/x.py --jobs 6 tests/t3-hub", "--jobs N over a test folder"), ("python3 tools/x.py --jobs=8 tests", "--jobs N over a test folder"),
        ("python3 tools/x.py -j 4 tests/t3-hub tests/qmd", "--jobs N over a test folder"), ("./go.sh --jobs 2 tests/t3-hub", "--jobs N over a test folder"),
        ("python3 tools/x.py tests/t3-hub --jobs 6", "--jobs N over a test folder"), ("node tools/x.js --jobs 6 ./test/unit", "--jobs N over a test folder"),
        ("run-and-wake -- python3 tools/x.py --jobs 6 tests/t3-hub", "--jobs N over a test folder"),
        # `-j N` with a bare `test` or `tests` word is a parallel test run whatever the program is (make, cargo, ninja).
        ("make -j4 test", "--jobs N over a test folder"), ("make -j 8 -C tests", "--jobs N over a test folder"), ("cargo test -j 4", "--jobs N over a test folder"),
        # The old docs named one file as `unittest discover -s tests/x -p test_y.py`; the hook refuses that and the docs now name the direct file form below.
        ("python3 -m unittest discover -s tests/agent-browser -p test_login_unit.py", "python3 -m unittest discover"),
        ("python3 -m unittest discover -s tests/leak-guard -p 'test_gh_policy.py'", "python3 -m unittest discover"),
    ]
    ALLOWED = [
        "kgate -- npm test", "run-and-wake -- kgate -- npx vitest run", "kgate --cpu 4 -- sh -c 'npm ci && npm test'",
        "run-and-wake -- scripts/kgate-journeys.sh", "scripts/kgate-journeys.sh", "scripts/main-journeys.sh",
        "git status", "git log --oneline -5", "npm run typecheck", "npm run lint", "npm ci", "npm install", "npm run build", "npm view vitest version",
        "npm install vitest", "npx tsc --noEmit src/x.ts", "node scripts/x.ts", "node --experimental-strip-types scripts/check-close-commands.ts",
        "pnpm install", "pnpm lint", "yarn build", "bun install", "python3 scripts/other.py",
        "echo npm test", "git commit -m 'npm test and vitest'", "grep -rn vitest package.json", "cat vitest.config.ts", "ls scripts/journeys",
        "ssh kgate-host npm test",
        "npm run typecheck:test", "npm run lint:test", "pnpm typecheck:test", "pnpm lint:test", "yarn run typecheck:test",  # light checks that mention test
        "npx playwright test", "make test", "yarn workspace web build", "corepack enable", "corepack pnpm install", "uv run scripts/other.py",
        "node node_modules/.bin/tsc --noEmit", "node scripts/vitest-notes.ts",
        # One test while editing: a test method by its dotted name, a pytest node id or `-k`, and one test file run directly.
        "python3 -m unittest pkg.module.Class.test_name", "python3 -m unittest tests.x.Heavy.test_refused_with_kgate_named",
        "python3 -m unittest -v pkg.module.Class.test_a pkg.module.Class.test_b", "python3 -m unittest -b -f pkg.module.Class.test_a",
        "python3 -m unittest -k foo pkg.module.Class.test_a", "python3 -m unittest --durations 5 pkg.module.Class.test_a", "python3 -m unittest -v -k foo -b pkg.Class.test_a",
        "python3 -I -m unittest pkg.module.Class.test_a", "python3 -W ignore -m unittest pkg.module.Class.test_a", "python3 -munittest pkg.Class.test_a",
        "python3.14 -m unittest pkg.Class.test_a", "uv run python3 -m unittest pkg.module.Class.test_a", "PYTHONPATH=x python3 -m unittest pkg.module.Class.test_a",
        "cd tests/x && python3 -m unittest pkg.module.Class.test_a", "timeout 60 python3 -m unittest pkg.module.Class.test_a",
        "pytest tests/x/test_y.py::test_x", "pytest tests/x/test_y.py::Class::test_x", "python3 -m pytest tests/x/test_y.py::test_x -q", "pytest -k expr", "pytest tests -k expr",
        "pytest -k 'a and b' tests/x", "pytest -xk expr", "pytest -kexpr", "python3 -m pytest -k expr", "uv run pytest tests/x/test_y.py::test_x", "py.test -k expr",
        "python3 tests/x/test_y.py", "python3 tests/x/test_y.py Class.test_m", "python3 -I tests/zzz-sample/test_feed.py",
        "python3 tests/agent-browser/test_login_unit.py", "python3 tests/leak-guard/test_gh_policy.py", "python3 tests/leak-guard/test_gh_rewrite.py",   # the forms docs/kgate.md and docs/gh-wrapper.md give
        "python3 tests/mise/test_install_rust.py -v", "python3 dot_local/share/agent-alert/tests/test_core.py", "PYTHONDONTWRITEBYTECODE=1 python3 dot_local/share/agent-alert/tests/test_doorbell.py", "python3 -I tests/agent-kill-guard/test_bash_rules.py",
        "python3 -m json.tool x.json", "python3 -m venv .venv", "python3 -m pip install pytest", "pip install pytest", "python3 -m py_compile x.py", "python3 -m http.server",
        "scripts/test-changed --list", "scripts/test-changed --help", "cat scripts/ci-linux.sh", "git add scripts/ci-par.py", "grep -n discover scripts/ci-par.py",
        "git log -- scripts/test-changed", "ls tests/ci-par", "echo python3 -m unittest discover", "echo pytest", "git commit -m 'python3 -m unittest discover and pytest'",
        "ssh kgate-host python3 -m unittest discover -s tests/x", "ssh kgate-host scripts/ci-linux.sh",
        # on the cluster: the commands AGENTS.md and docs/kgate.md give
        "run-and-wake -- kgate -- sh -c 'python3 -m unittest discover -s tests/heavy-gate && python3 -m unittest discover -s tests/workstream-rank'",
        "run-and-wake -- kgate --cpu 4 --mem 4Gi --mem-limit 6Gi --wait 1800 -- scripts/ci-linux.sh", "kgate -- python3 scripts/ci-par.py tests/x", "kgate -- pytest tests",
        "kgate -- python3 -m unittest discover", "kgate -- scripts/test-changed", "run-and-wake -- kgate -- python3 -m pytest",
        # the selected-suite runs: ci-suite under kgate, and the list modes of test-changed (they only print)
        "kgate -- scripts/ci-suite tests/agent-events", "run-and-wake -- kgate -- scripts/ci-suite tests/agent-events",
        "scripts/test-changed --plain origin/main", "scripts/test-changed --plain --slow", "scripts/test-changed --commands tests/x",
        "run-and-wake -- kgate -- python3 tools/linux_check.py --jobs 6", "kgate --cpu 6 -- python3 tools/linux_check.py --jobs 6",
        "kgate -- python3 tools/x.py --jobs 6 tests/t3-hub", "ssh kgate-host python3 tools/linux_check.py --jobs 6",
        # not a runner and not a parallel run over a test folder
        "python3 tools/x.py --jobs 1 tests/t3-hub", "python3 tools/x.py --jobs 6", "python3 tools/x.py --jobs 6 src", "python3 tools/other_tool.py", "cat tools/linux_check.py",
        "git add tools/linux_check.py", "rg -j 6 foo tests/", "rg --threads 4 foo tests/t3-hub", "grep -rn --jobs foo tests", "git grep -n foo tests/", "make -j 6 build", "ls tests/t3-hub",
    ]

    def test_refused_with_kgate_named(self):
        for text, spelling in self.REFUSED:
            with self.subTest(text=text):
                message = check(text, container=True) or ""
                self.assertIn("`%s` is refused in agent sessions in the agent host pod" % spelling, message)
                self.assertIn("run-and-wake -- kgate -- <cmd>", message)

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(check(text, container=True))

    SUITE_RECEIPT = [
        "run-and-wake -- suite-receipt run --suite tests/x -- kgate -- python3 -m unittest discover -s tests/x",
        "SUITE_RECEIPT_RUN=my-run run-and-wake -- suite-receipt run --suite tests/x -- kgate -- python3 -m unittest discover -s tests/x",
        "run-and-wake -- suite-receipt run --run my-run --suite tests/x -- kgate --cpu 4 -- python3 -m unittest discover -s tests/x",
        "suite-receipt status",
    ]

    def test_the_suite_receipt_wrapper_around_a_kgate_job_is_allowed_on_personal_linux_and_in_the_pod(self):   # AGENT-38: the line the builder brief gives
        for text in self.SUITE_RECEIPT:
            for kw in ({}, {"container": True}):
                with self.subTest(text=text, **kw):
                    self.assertIsNone(check(text, **kw))

    def test_the_bare_suite_discovery_is_still_refused_for_a_builder_that_skips_the_wrapper(self):
        self.assertIn("python3 -m unittest discover", check("python3 -m unittest discover -s tests/x", container=True) or "")

    def test_a_refusal_tells_the_agent_which_single_python_tests_it_may_run_here(self):
        hint = "One Python test while editing is fine here: `python3 tests/<folder>/test_x.py Class.test_m` (the file run directly), `python3 -m unittest pkg.module.Class.test_name`, `pytest path.py::test_x` or `pytest -k expr`."
        self.assertIn(hint, check("python3 -m unittest discover", container=True))   # the pod's refusal
        outside = bash_rules.refusal("python3 -m unittest discover", bash_rules.Context(**dict(ctx()._asdict(), platform="linux")))
        self.assertIn(hint, outside[1])                                              # personal Linux outside the pod: the heavy-gate refusal

    def test_the_matched_name_is_a_fixed_spelling_never_the_directory_or_pattern_typed(self):
        for text in ("python3 -m unittest discover -s tests/secret-dir -p 'tok_*.py'", "pytest tests/secret-dir -p tok_plugin", "python3 -m unittest tests.secret-dir"):
            with self.subTest(text=text):
                found = bash_rules.refusal(text, ctx(container=True))
                self.assertEqual(found[0], "heavy")
                self.assertNotIn("secret", found[2])
                self.assertNotIn("tok_", found[2])

    def test_only_the_pod_runs_it(self):
        text = "heavy-gate -- npx vitest run"
        for profile, container, platform, want in [("personal", True, "linux", True), ("axon-work-computer", True, "linux", True), (None, True, "linux", True),
                                                   ("personal", False, "linux", True), ("personal", False, "darwin", False),
                                                   ("axon-work-computer", False, "linux", False), (None, False, "linux", False)]:
            with self.subTest(profile=profile, container=container, platform=platform):
                c = bash_rules.Context(**dict(ctx(profile=profile, container=container)._asdict(), platform=platform))
                self.assertEqual(bool(bash_rules.refusal(text, c)), want)

    def test_the_rule_is_named_in_the_refusal_record(self):
        full = bash_rules.Context(**dict(ctx(container=True)._asdict(), platform="linux"))
        self.assertEqual(bash_rules.refusal("npm test", full)[0], "heavy")
        self.assertEqual(bash_rules.refusal("docker run x", full)[0], "docker")
        self.assertIsNone(bash_rules.refusal("git status", full))
        self.assertEqual(bash_rules.refusal("npx vitest run", full)[2], "npx vitest")   # the matched name, for the guard log
        self.assertIsNone(bash_rules.refusal("docker run x", full)[2])


class DocumentedSingleTestRuns(unittest.TestCase):
    """A command the repo's own text gives for running ONE test file must pass the heavy rule, or an agent that follows it is refused (and the refusal is logged). The text read
    is every tracked Markdown and Python file (docs, READMEs, AGENTS.md, test docstrings), except this file and show_heavy_refusals.py, whose lists are the refused commands on purpose. A documented
    command for a whole suite (`unittest discover -s tests/x`) is not read: those are meant for kgate."""
    maxDiff = None   # a failure lists every file and line
    SINGLE_FILE_FORMS = [
        re.compile(r"python3? -m unittest discover [^`\n]*? -p '?(test_\w+\.py)'?[^`\n]*"),   # one file named by -p (a pattern with a wildcard is a set of files, not matched here)
        re.compile(r"python3? -m unittest (?!discover)(?:-\w+ )*[\w./-]+\.py\b[^`\n]*"),      # unittest given a file path
        re.compile(r"python3? -m unittest (?!discover)(?:-\w+ )*test_\w+(?: -\w+)*\b(?!\.)[^`\n]*"),  # unittest given a bare test module name
        re.compile(r"python3? (?:\./)?(?:[\w.-]+/)*test_\w+\.py\b[^`\n]*"),                      # the file run directly
    ]

    def tracked(self, *suffixes):
        run = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True)
        if run.returncode != 0:
            self.skipTest("not a git checkout")
        return [name for name in run.stdout.split("\0") if name.endswith(suffixes)]

    def test_every_documented_single_file_run_passes_the_heavy_rule(self):
        refused, seen = [], 0
        for name in self.tracked(".md", ".py"):
            if name in ("tests/agent-kill-guard/test_bash_rules.py", "tests/agent-kill-guard/show_heavy_refusals.py"):
                continue   # their lists hold the refused commands on purpose
            try:
                lines = (ROOT / name).read_text(errors="replace").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, 1):
                found = {m.group(0).strip() for form in self.SINGLE_FILE_FORMS for m in form.finditer(line)}
                for command in found:
                    command = re.split(r"\s+(?:\)|\(|[;&|]\s)", command)[0].rstrip(" .,;:'\"")
                    seen += 1
                    if check(command, container=True):
                        refused.append("%s:%d  %s" % (name, number, command))
        self.assertGreater(seen, 50)   # the scan finds the many direct-file lines, so it is reading something
        self.assertEqual(refused, [], "documented single-file commands the heavy rule refuses; give `python3 tests/<folder>/test_x.py`")

    def test_every_test_file_can_be_run_directly(self):
        silent = []
        for name in self.tracked(".py"):
            if re.fullmatch(r"tests/[^/]+/test_[^/]+\.py", name) and not re.search(r"if __name__ == [\"']__main__[\"']", (ROOT / name).read_text(errors="replace")):
                silent.append(name)
        self.assertEqual(silent, [], "run directly (the form the refusal's hint gives) these files run no test: add `if __name__ == \"__main__\": unittest.main()`")


class HeavyOutsideThePod(unittest.TestCase):
    WRAPS = ["kgate -- %s", "kgate --wait 60 -- %s", "run-and-wake -- kgate -- %s", "run-and-wake -- kgate --wait 7200 -- %s"]

    def outside(self, text, platform="linux", **kw):
        return bash_rules.refusal(text, bash_rules.Context(**dict(ctx(**kw)._asdict(), platform=platform)))

    def test_a_heavy_command_needs_kgate_outside_the_pod(self):
        for text, spelling in Heavy.REFUSED:
            with self.subTest(bare=text):
                rule, message, matched = self.outside(text)
                self.assertEqual((rule, matched), ("heavy", spelling))
                self.assertIn("run-and-wake -- kgate -- ", message)
            for wrap in self.WRAPS[:2]:
                with self.subTest(wrapped=wrap % text):
                    self.assertIsNone(self.outside(wrap % ("sh -c " + shlex.quote(text))))
        for text in ("npm test", "npx vitest run", "stress-ng --cpu 4", "'npm test'"):
            for wrap in self.WRAPS:
                with self.subTest(wrapped=wrap % text):
                    self.assertIsNone(self.outside(wrap % text))
        for text in ("run-and-wake -- npm test", "heavy-gate -- npm test", "heavy-gate --wait 7200 -- npm test", "heavy-gate npm test", "heavy-gate -- true; npm test", "timeout 900 npm test"):
            with self.subTest(still_local=text):
                self.assertEqual(self.outside(text)[0], "heavy")
        rule, message, matched = self.outside("heavy-gate --wait 7200 -- /tmp/p5-all.sh")
        self.assertEqual((rule, matched), ("heavy", "heavy-gate"))
        self.assertIn("run-and-wake -- kgate -- /tmp/p5-all.sh", message)
        self.assertIsNone(self.outside("heavy-gate priorities"))
        self.assertIsNone(self.outside("kgate -- heavy-gate --wait 7200 -- /tmp/p5-all.sh"))
        for text in Heavy.ALLOWED:
            with self.subTest(light=text):
                self.assertIsNone(self.outside(text))

    def test_macos_and_the_work_profile_answer_as_they_did(self):
        for text, spelling in Heavy.REFUSED:
            with self.subTest(macos=text):
                for profile in ("personal", "axon-work-computer", None):
                    self.assertIsNone(self.outside(text, platform="darwin", profile=profile))
                    self.assertIsNone(self.outside("heavy-gate -- sh -c %s" % shlex.quote(text), platform="darwin", profile=profile))
                for profile in ("axon-work-computer", None):
                    self.assertIsNone(self.outside(text, platform="linux", profile=profile))


@on_work
class LiveGit(unittest.TestCase):
    """Git that changes the live coordinator checkout (the daemon runs from it) is refused on every profile; reads, fetch, the deploy's
    `merge --ff-only <sha>`, the `reset --keep <sha>` rollback and worktrees are not. HOME comes from the Context, not the test machine."""
    LIVE = "/home/user/git/coordinator"
    SHA = "0123456789abcdef0123456789abcdef01234567"
    HOME = {"HOME": "/home/user"}

    def live(self, text, cwd="/home/user/tmp-home/x", **kw):
        return check(text, env=self.HOME, cwd=cwd, **kw)

    REFUSED = [
        # the real 2026-11-16 command, in each form the live checkout can be reached
        ("cd /home/user/git/coordinator && git merge origin/main", "git merge"),
        ("git -C /home/user/git/coordinator merge origin/main", "git merge"),
        ("cd ~/git/coordinator && git merge origin/main", "git merge"),
        ("cd $HOME/git/coordinator && git merge origin/main", "git merge"),
        ('cd "$HOME/git/coordinator" && git merge origin/main', "git merge"),
        ("cd ${HOME}/git/coordinator; git merge origin/main", "git merge"),
        ("cd ~/git/coordinator/ && git merge origin/main", "git merge"),
        ("cd ~/git/coordinator/src && git merge origin/main", "git merge"),
        ("cd ~/tmp-home && cd ../git/coordinator && git merge origin/main", "git merge"),
        ("pushd ~/git/coordinator && git merge origin/main", "git merge"),
        ("git -C ~/git/coordinator merge origin/main", "git merge"),
        ('git -C "$HOME/git/coordinator" merge origin/main', "git merge"),
        ("git -C $HOME/git/coordinator merge origin/main", "git merge"),
        ("cd ~ && git -C git/coordinator merge origin/main", "git merge"),
        ("cd ~/git && git -C coordinator merge origin/main", "git merge"),
        ("git -c core.editor=true -C ~/git/coordinator --no-pager merge origin/main", "git merge"),
        ("git --git-dir=$HOME/git/coordinator/.git merge origin/main", "git merge"),
        ("git --work-tree ~/git/coordinator reset --hard", "git reset"),
        ("GIT_WORK_TREE=~/git/coordinator git checkout main", "git checkout"),
        ("cd ~/tmp-home/x && git -C ~/git/coordinator merge origin/main", "git merge"),
        ("cd ~/git/coordinator && echo hi | git merge origin/main", "git merge"),
        ("bash -c 'cd ~/git/coordinator && git merge origin/main'", "git merge"),
        ("cd ~/git/coordinator && sudo git merge origin/main", "git merge"),
        ("cd ~/git/coordinator && x=$(git merge origin/main)", "git merge"),
        ("cd ~/git/coordinator && true || git merge origin/main", "git merge"),
        # the 2026-11-11 reviewer
        ("cd ~/git/coordinator && git fetch origin pull/438/head:pr438 && git checkout pr438", "git checkout"),
        ("cd ~/git/coordinator && git checkout pr438", "git checkout"),
        # `gh pr checkout` runs git fetch and checkout in the directory it runs in
        ("cd ~/git/coordinator && gh pr checkout 438", "gh pr checkout"),
        ("cd ~/git/coordinator && gh pr co 438", "gh pr checkout"),
        ("cd $HOME/git/coordinator && gh pr checkout https://github.com/cartwmic/coordinator/pull/438", "gh pr checkout"),
        ("cd ~/git/coordinator && gh pr checkout --detach 438", "gh pr checkout"),
        ("cd ~/git/coordinator && gh pr checkout 438 -R cartwmic/coordinator", "gh pr checkout"),
        ("cd ~/git/coordinator/src && gh pr checkout 438", "gh pr checkout"),
        ("cd ~/git/coordinator && echo go; timeout 60 gh pr checkout 438 | tail -1", "gh pr checkout"),
        ("bash -c 'cd ~/git/coordinator && gh pr checkout 438'", "gh pr checkout"),
        # every changing verb
        ("cd ~/git/coordinator && git pull", "git pull"),
        ("cd ~/git/coordinator && git pull --ff-only", "git pull"),
        ("cd ~/git/coordinator && git merge --no-ff x", "git merge"),
        ("cd ~/git/coordinator && git merge --ff-only origin/main", "git merge"),
        ("cd ~/git/coordinator && git merge --ff-only main", "git merge"),
        ("cd ~/git/coordinator && git merge --ff-only 0123abc extra", "git merge"),
        ("cd ~/git/coordinator && git merge --ff-only --squash 0123abc", "git merge"),
        ("cd ~/git/coordinator && git reset --hard origin/main", "git reset"),
        ("cd ~/git/coordinator && git reset", "git reset"),
        ("cd ~/git/coordinator && git reset --keep origin/main", "git reset"),
        ("cd ~/git/coordinator && git reset --keep HEAD~1", "git reset"),
        ("cd ~/git/coordinator && git reset --hard 0123abc", "git reset"),
        ("cd ~/git/coordinator && git switch main", "git switch"),
        ("cd ~/git/coordinator && git restore .", "git restore"),
        ("cd ~/git/coordinator && git commit -m x", "git commit"),
        ("cd ~/git/coordinator && git commit --amend", "git commit"),
        ("cd ~/git/coordinator && git rebase origin/main", "git rebase"),
        ("cd ~/git/coordinator && git cherry-pick abc1234", "git cherry-pick"),
        ("cd ~/git/coordinator && git revert abc1234", "git revert"),
        ("cd ~/git/coordinator && git clean -fd", "git clean"),
        ("cd ~/git/coordinator && git am x.patch", "git am"),
        ("cd ~/git/coordinator && git apply x.patch", "git apply"),
        ("cd ~/git/coordinator && git add -A", "git add"),
        ("cd ~/git/coordinator && git rm x", "git rm"),
        ("cd ~/git/coordinator && git mv a b", "git mv"),
        ("cd ~/git/coordinator && git branch -D old", "git branch"),
        ("cd ~/git/coordinator && git branch -f main origin/main", "git branch"),
        ("cd ~/git/coordinator && git branch newbranch", "git branch"),
        ("cd ~/git/coordinator && git update-ref refs/heads/main abc1234", "git update-ref"),
        ("cd ~/git/coordinator && git symbolic-ref HEAD refs/heads/x", "git symbolic-ref"),
    ]
    ALLOWED = [
        # the deploy, the rollback and the main-run start
        "cd ~/git/coordinator && git fetch origin && git merge --ff-only 0123456789abcdef0123456789abcdef01234567",
        "git -C ~/git/coordinator merge --ff-only 0123abc",
        "cd ~/git/coordinator && git merge --ff-only 0123abcDEF",
        "cd ~/git/coordinator && git merge -q --ff-only 0123456",
        "cd ~/git/coordinator && git merge --abort",
        "git -C ~/git/coordinator merge --abort",
        "cd ~/git/coordinator && git reset --keep 0123abc",
        "cd ~/git/coordinator && git reset --keep 0123456789abcdef0123456789abcdef01234567",
        "run-and-wake -- bash -c 'cd ~/git/coordinator && { git fetch -q origin main || git fetch -q origin main; } && s=$(git show origin/main:scripts/main-journeys.sh) && exec bash -c \"$s\" main-journeys.sh'",
        "cd ~/git/coordinator && { git fetch -q origin main || git fetch -q origin main; } && git show origin/main:scripts/main-journeys.sh",
        # fetch, worktrees and reads
        "cd ~/git/coordinator && git fetch origin",
        "cd ~/git/coordinator && git fetch origin main:refs/remotes/origin/main",
        "git -C ~/git/coordinator fetch",
        "cd ~/git/coordinator && git worktree add ~/tmp-home/x origin/main",
        "cd ~/git/coordinator && git worktree add -b feat/x ~/tmp-home/reset origin/main",
        "git -C ~/git/coordinator worktree add ~/tmp-home/merge origin/main",
        "cd ~/git/coordinator && git worktree remove ~/tmp-home/x",
        "cd ~/git/coordinator && git worktree remove --force ~/tmp-home/x",
        "cd ~/git/coordinator && git worktree prune",
        "cd ~/git/coordinator && git worktree list",
        "cd ~/git/coordinator && git show origin/main:scripts/main-journeys.sh",
        "cd ~/git/coordinator && git log --oneline -5",
        "cd ~/git/coordinator && git log --grep reset --grep merge",
        "cd ~/git/coordinator && git diff origin/main",
        "cd ~/git/coordinator && git status --short",
        "cd ~/git/coordinator && git rev-parse HEAD",
        "cd ~/git/coordinator && git show stash@{0}",
        "cd ~/git/coordinator && git stash list",
        "cd ~/git/coordinator && git stash show -p",
        "cd ~/git/coordinator && git merge-base HEAD origin/main",
        "cd ~/git/coordinator && git branch",
        "cd ~/git/coordinator && git branch -a",
        "cd ~/git/coordinator && git branch --show-current",
        "cd ~/git/coordinator && git branch --list 'feat/*'",
        "cd ~/git/coordinator && git branch --contains abc1234",
        "cd ~/git/coordinator && git describe --tags",
        "cd ~/git/coordinator && git blame README.md",
        "cd ~/git/coordinator && git ls-files",
        "cd ~/git/coordinator && git remote -v",
        "cd ~/git/coordinator && git config --get remote.origin.url",
        "cd ~/git/coordinator && git push origin HEAD",
        "cd ~/git/coordinator && echo git reset --hard",
        "cd ~/git/coordinator && grep -n 'git merge' docs/deploy.md",
        # gh in a worktree or another checkout, and the PR commands that change nothing here
        "cd ~/tmp-home/x && gh pr checkout 438",
        "cd ~/git/coordinator-notes && gh pr checkout 438",
        "cd ~/git/coordinator && gh pr view 438",
        "cd ~/git/coordinator && gh pr diff 438",
        "cd ~/git/coordinator && gh pr list",
        "cd ~/git/coordinator && gh pr status",
        "cd ~/git/coordinator && echo gh pr checkout 438",
        "cd ~/git/coordinator && cd ~/tmp-home/x && gh pr checkout 438",
        'cd "$WT" && gh pr checkout 438',
        # the same verbs in a worktree or another checkout
        "cd ~/tmp-home/x && git merge origin/main",
        "cd ~/tmp-home/x && git reset --hard origin/main",
        "git -C ~/tmp-home/x checkout feat/y",
        "git -C /home/user/tmp-home/x commit -m x",
        "cd ~/git/coordinator-notes && git commit -m x",
        "cd ~/git/coordinator.old && git checkout x",
        "cd ~/git && git -C other pull",
        "cd ~/git/coordinator && cd ~/tmp-home/x && git commit -m x",
        "cd ~/git/coordinator && git -C ~/tmp-home/x commit -m x",
        "git --git-dir=$HOME/tmp-home/x/.git --work-tree=$HOME/tmp-home/x checkout y",
        "cd /Users/other/git/coordinator && git merge origin/main",
        # a target the hook cannot know
        'cd "$WT" && git commit -m x',
        "git -C $WT reset --hard",
        "cd $(mktemp -d) && git commit -m x",
        "cd $COORD && git merge origin/main",
    ]

    def test_refused_with_the_fix_named(self):
        for text, spelling in self.REFUSED:
            with self.subTest(text=text):
                message = self.live(text) or ""
                self.assertIn("`%s` in the live coordinator checkout (~/git/coordinator) is refused in agent sessions" % spelling, message)
                self.assertIn("use a git worktree (git worktree add ~/tmp-home/<name> origin/main)".capitalize(), message)
                self.assertIn("the live checkout runs the daemon; only fetch and the deploy's `git merge --ff-only <sha>` are allowed there", message)
                self.assertIn('coordinator AGENTS.md, "The live checkout"', message)

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(self.live(text))

    def test_a_session_whose_directory_is_the_live_checkout(self):
        for text in ["git merge origin/main", "git checkout pr438", "git pull", "git commit -m x", "git reset --hard", "git -c a=b stash",
                     "gh pr checkout 438", "gh pr co 438"]:
            with self.subTest(text=text):
                self.assertTrue(self.live(text, cwd=self.LIVE))
        for text in ["git fetch origin", "git merge --ff-only " + self.SHA, "git reset --keep 0123abc", "git status", "git log -1",
                     "git worktree add ~/tmp-home/x origin/main", "git show origin/main:scripts/main-journeys.sh", "git merge --abort",
                     "gh pr view 438", "gh pr diff 438"]:
            with self.subTest(text=text):
                self.assertIsNone(self.live(text, cwd=self.LIVE))

    def test_leaving_the_live_checkout_is_not_refused(self):
        for text in ["cd ~/tmp-home/x && git commit -m x", "git -C /home/user/tmp-home/x reset --hard", 'cd "$WT" && git commit -m x',
                     "cd ~/tmp-home/x && gh pr checkout 438",
                     "cd ~/tmp-home/x && git merge origin/main"]:
            with self.subTest(text=text):
                self.assertIsNone(self.live(text, cwd=self.LIVE))

    def test_a_command_substitution_runs_in_the_directory_of_the_command_around_it(self):
        self.assertTrue(self.live("cd ~/git/coordinator && x=$(git merge origin/main)"))
        self.assertTrue(self.live("cd ~/tmp-home/x && cd ~/git/coordinator && echo `git merge origin/main`"))
        self.assertTrue(self.live("echo $(cd ~/git/coordinator && git merge origin/main)"))
        self.assertIsNone(self.live("cd ~/git/coordinator && cd ~/tmp-home/x && x=$(git commit -m x)"))
        self.assertIsNone(self.live("x=$(git commit -m x) && cd ~/git/coordinator", cwd="/home/user/tmp-home/x"))

    def test_the_work_profile_and_no_profile_run_it_and_personal_does_not(self):
        self.assertIsNone(self.live("cd ~/git/coordinator && git merge origin/main", profile="personal"))
        self.assertTrue(self.live("cd ~/git/coordinator && git merge origin/main", profile="personal", container=True))
        for profile in ("axon-work-computer", None):
            with self.subTest(profile=profile):
                self.assertTrue(self.live("cd ~/git/coordinator && git merge origin/main", profile=profile))
                self.assertIsNone(self.live("cd ~/git/coordinator && git merge --ff-only " + self.SHA, profile=profile))

    def test_the_agent_host_pod_keeps_coordinator_merge_and_issue_guards_on_personal(self):
        merge_cmd = "pr-body-check cartwmic/coordinator 1 && ci-main-status --merge-gate cartwmic/coordinator --pr 1 && gh pr merge 1 -R cartwmic/coordinator"
        self.assertIsNone(check(merge_cmd, profile="personal", env={"LAND_RAW_MERGE": "0"}, container=False))
        pod_merge = check(merge_cmd, profile="personal", env={"LAND_RAW_MERGE": "0"}, container=True)
        self.assertIsNotNone(pod_merge)
        self.assertIn("merge-pr", pod_merge)
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "src" / "claims" / "cli.ts"
            cli.parent.mkdir(parents=True)
            cli.write_text("")
            self.assertFalse(bash_rules._issue_open_armed(ctx(profile="personal", container=False, coordinator_repo=tmp)))
            self.assertTrue(bash_rules._issue_open_armed(ctx(profile="personal", container=True, coordinator_repo=tmp)))

    def test_home_comes_from_the_context_not_the_test_machine(self):
        text = "cd ~/git/coordinator && git merge origin/main"
        self.assertTrue(check(text, env={"HOME": "/Users/mac"}, cwd="/x"))
        self.assertIsNone(check("cd /home/user/git/coordinator && git merge origin/main", env={"HOME": "/Users/mac"}, cwd="/x"))
        self.assertTrue(check("cd /Users/mac/git/coordinator && git merge origin/main", env={"HOME": "/Users/mac"}, cwd="/x"))
        self.assertTrue(check("git -C $HOME/git/coordinator merge origin/main", env={"HOME": "/Users/mac"}, cwd="/x"))


class Stash(unittest.TestCase):
    """`git stash` that writes the stash list is refused in any directory and on every profile: every worktree of a repo shares one list
    (2026-11-24: two builders in coordinator worktrees took each other's stashes). `list` and `show` pass. The refusal names the fix."""
    REFUSED = [
        "git stash",
        "git stash push -m x",
        "git stash pop",
        "git stash save x",
        "git stash apply",
        "git stash drop",
        "git stash clear",
        "git stash store 0123abc",
        "git stash branch newbranch",
        "git stash -q",
        "git stash --keep-index",
        "git -C ~/tmp-home/x stash push -m x",
        "git -C ~/git/coordinator stash pop",
        "git -C ~/git/coordinator stash -Z",  # an unknown flag on a write: the stash rule answers before the flag table
        "git -C/home/user/tmp-home/x stash pop",
        "git --no-pager -C ~/tmp-home/x stash pop",
        "git --git-dir=/home/user/tmp-home/x/.git stash pop",
        "git -c a=b stash",
        "git --foo stash pop",
        "cd ~/tmp-home/x && git stash pop",
        "cd ~/tmp-home/x && git stash push -m x && echo done",
        "git status; git stash pop",
        "sh -c 'git stash pop'",
        "echo $(git stash pop)",
        "git stash pop || true",
        "cd ~/git/coordinator && git stash push -m x",
    ]
    ALLOWED = [
        "git stash list",
        "git stash list --oneline",
        "git stash show",
        "git stash show -p",
        "git stash show stash@{1} --stat",
        "git -C ~/tmp-home/x stash list",
        "git --no-pager stash list",
        "git -C ~/git/coordinator stash show -p",
        "cd ~/git/coordinator && git stash list",
        "git show stash@{0}",
        "git log stash@{0}",
        "git worktree add ~/tmp-home/x origin/main",
        "echo git stash pop",  # a word, not a command
    ]
    PROFILES = [{"profile": "personal"}, {"profile": "axon-work-computer"}, {"profile": "personal", "container": True}]
    WORKTREE = {"cwd": "/home/user/tmp-home/x", "env": {"HOME": "/home/user"}}

    def stash_refusal(self, text, **kw):
        return bash_rules.refusal(text, bash_rules.Context(**dict(ctx(**dict(self.WORKTREE, **kw))._asdict(), platform="linux")))

    def test_writes_are_refused_in_any_directory_and_on_every_profile(self):
        for text in self.REFUSED:
            for kw in self.PROFILES:
                with self.subTest(text=text, **kw):
                    found = self.stash_refusal(text, **kw)
                    self.assertEqual((found[0], found[2]) if found else None, ("stash", "git stash"))

    def test_read_only_forms_pass(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(self.stash_refusal(text))

    def test_the_refusal_names_the_fix(self):
        message = check("git -C ~/tmp-home/x stash push -m x", cwd="/x")
        self.assertIn("`git stash` is refused in agent sessions", message)
        self.assertIn("Commit your work in progress on your branch", message)
        self.assertIn("git worktree add <path> origin/main", message)
        self.assertIn("`git stash list` and `git stash show` are allowed", message)

    def test_the_live_checkout_gets_the_same_refusal(self):
        message = check("cd ~/git/coordinator && git stash pop", env={"HOME": "/home/user"}, cwd="/x")
        self.assertIn("`git stash` is refused in agent sessions", message)
        self.assertNotIn("live coordinator checkout", message)


class TokenRefresh(unittest.TestCase):
    """`session-cost --refresh` and the token-efficiency `collect.py` re-read every Claude Code log with a pool of worker processes that all wait on one disk
    (2026-12-05 and 2026-12-06: a scout ran one, the host load passed 40). They are refused on every profile; the commands that read the existing data, and text that only names them, pass.
    The tests hand command text to the rule: the real refresh and the real collect.py never start."""
    HOME = {"HOME": "/home/user"}
    EFFICIENCY = "/home/user/.local/share/token-efficiency"
    REFUSED_REFRESH = [
        "session-cost --refresh",
        "session-cost --days 7 --refresh",
        "session-cost --refresh --days 7",
        "session-cost --since 2026-12-01T00:00:00Z --until 2026-12-02T00:00:00Z --refresh",
        "session-cost --snapshot --refresh",
        "session-cost --snapshot /tmp/x --refresh",
        "session-cost --ref",
        "session-cost --r --days 3",
        "session-cost --refres",
        "~/.local/bin/session-cost --refresh",
        "python3 ~/.local/share/token-efficiency/session_cost.py --refresh",
        "python3 -u session_cost.py --days 3 --refresh",
        "python3 /x/session_cost.py --refresh",
        "sh ~/.local/bin/session-cost --refresh",
        "sh -c 'session-cost --refresh'",
        "env X=1 session-cost --refresh",
        "run-and-wake -- session-cost --refresh",
        "nohup python3 ~/.local/share/token-efficiency/session_cost.py --refresh &",
        "cd /x && session-cost --refresh",
        "echo hi; session-cost --refresh",
        "echo $(session-cost --refresh)",
    ]
    REFUSED_COLLECT = [
        "python3 ~/.local/share/token-efficiency/collect.py",
        "python3 ~/.local/share/token-efficiency/collect.py /tmp/x",
        "~/.local/share/token-efficiency/collect.py",
        "python3 dot_local/share/token-efficiency/collect.py /tmp/x",
        "cd ~/.local/share/token-efficiency && python3 collect.py",
        "cd ~/.local/share/token-efficiency && ./collect.py",
        "sh -c 'python3 /home/user/.local/share/token-efficiency/collect.py'",
        "run-and-wake -- python3 /x/token-efficiency/collect.py",
    ]
    PASSES = [
        "session-cost",
        "session-cost --days 7",
        "session-cost --since 2026-12-01T00:00:00Z --until 2026-12-02T00:00:00Z",
        "session-cost --snapshot",
        "session-cost --snapshot /tmp/x",
        "session-cost --help",
        "session-cost -h",
        "session-cost workstreams --since 2026-12-01 --no-collect",
        "python3 ~/.local/share/token-efficiency/session_cost.py --days 7",
        "python3 tests/session-cost/test_session_cost.py",
        "grep session_cost ~/notes.md",
        "git log --grep=refresh",
        "git log --grep=session-cost --oneline",
        "echo session-cost --refresh",
        "echo 'python3 ~/.local/share/token-efficiency/collect.py'",
        "rg -n refresh dot_local/share/token-efficiency/session_cost.py",
        "cat ~/.local/share/token-efficiency/collect.py",
        "python3 /home/user/git/other-tool/collect.py",
        "cd ~/git/other-tool && python3 collect.py",
    ]
    PROFILES = [{"profile": "personal"}, {"profile": "axon-work-computer"}]

    def found(self, text, **kw):
        return bash_rules.refusal(text, bash_rules.Context(**dict(ctx(**dict({"cwd": "/home/user/tmp-home/x", "env": self.HOME}, **kw))._asdict(), platform="linux")))

    def assert_refused(self, texts, matched, **kw):
        for text in texts:
            for profile in self.PROFILES:
                with self.subTest(text=text, **profile):
                    found = self.found(text, **dict(profile, **kw))
                    self.assertEqual((found[0], found[2]) if found else None, ("token_refresh", matched))

    def test_refresh_is_refused(self):
        self.assert_refused(self.REFUSED_REFRESH, "session-cost --refresh")

    def test_collect_is_refused(self):
        self.assert_refused(self.REFUSED_COLLECT, "collect.py")
        self.assert_refused(["python3 collect.py", "./collect.py /tmp/x"], "collect.py", cwd=self.EFFICIENCY)

    def test_reads_and_other_tools_pass(self):
        for text in self.PASSES:
            for profile in self.PROFILES:
                with self.subTest(text=text, **profile):
                    self.assertIsNone(self.found(text, **profile))
        with self.subTest(text="python3 collect.py in another tool's folder"):
            self.assertIsNone(self.found("python3 collect.py", cwd="/home/user/git/other-tool"))

    def test_message_points_to_the_existing_data(self):
        message = self.found("session-cost --refresh")[1]
        self.assertIn("`session-cost --refresh` is refused in agent sessions", message)
        self.assertIn("`session-cost` without `--refresh`", message)
        self.assertIn("session-cost workstreams --since DATE --no-collect", message)
        self.assertNotIn("day old", message)
        self.assertIn("'--no-collect'", (ROOT / "dot_local/share/token-efficiency/session_cost.py").read_text())
        self.assertIn("`collect.py` is refused in agent sessions", self.found("python3 ~/.local/share/token-efficiency/collect.py")[1])

    def test_the_real_hook_refuses_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks, log = Path(tmp) / "hooks", Path(tmp) / "guard.jsonl"
            hooks.mkdir()
            for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
                shutil.copy(HOOKS / name, hooks / name)
            env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_CONTAINER"}
            env.update(AGENT_HARNESS_PROFILE="personal", AGENT_HARNESS_GUARD_LOG=str(log))

            def run(command):
                payload = {"tool_name": "Bash", "cwd": tmp, "tool_input": {"command": command}}
                return _run_hook_proc(hooks / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)
            refused = run("session-cost --days 7 --refresh")
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("refused in agent sessions", refused.stderr)
            self.assertIn("session-cost workstreams --since DATE --no-collect", refused.stderr)
            record = json.loads(log.read_text().splitlines()[-1])
            self.assertEqual((record["action"], record["rule"], record["matched"]), ("refuse", "token_refresh", "session-cost --refresh"))
            before = log.read_text()
            allowed = run("session-cost --days 7")
            self.assertEqual((allowed.returncode, allowed.stderr), (0, ""))
            self.assertEqual(log.read_text(), before)


class Credential(unittest.TestCase):
    """Credential config read raw, or hidden by a line regex, is refused on every profile; the reader and checks that print no value are not.
    REFUSED holds the command shapes of 2026-11-16 (retro proposal 10): RustDesk key and password bytes printed after a regex redaction."""
    READER = "~/.local/share/agent-harness/bin/config-show"

    REFUSED = [
        'cat ~/.config/rustdesk/RustDesk.toml | sed -E "s/(password|salt|enc_id|key_pair|id) *=.*/\\1 = <hidden>/" | head -20',
        'sed -E "s/(password|key)( *=).*/\\1\\2 <hidden>/" ~/.config/rustdesk/peers/12345678.toml | head -30',
        "sed -E 's/(password|key|id)[^=]*=.*/\\1 = <redacted>/I' ~/.config/rustdesk/peers/1234567890.toml | head -50",
        'grep -i -E "keyboard|view_style" ~/.config/rustdesk/*.toml 2>/dev/null | grep -v -i -E "password|key_pair|enc_id" | head',
        'grep -n -E "^\\[|^[a-z_]+ *=" ~/.config/rustdesk/peers/1234567890.toml | grep -v -i -E "password|key" | head -30',
        "grep -i keyboard ~/.config/rustdesk/RustDesk2.toml",
        # other readers, other credential files, other ways to name the path
        "cat ~/.config/rclone/rclone.conf",
        "cat $HOME/.config/rustdesk/RustDesk.toml",
        'cat "${HOME}/.config/rustdesk/RustDesk.toml"',
        "cat /home/u/.config/rustdesk/peers/1.toml",
        "cat < ~/.config/rclone/rclone.conf",
        "cd ~/.config/rustdesk && cat peers/1.toml",
        "cd ~/.config/rustdesk/peers && head -5 1.toml",
        "cat ~/Library/Preferences/com.carriez.RustDesk/RustDesk.toml",
        "cat 'C:\\Windows\\ServiceProfiles\\LocalService\\AppData\\Roaming\\RustDesk\\config\\RustDesk.toml'",
        "cat .env", "cat app/.env.production", "tail -n 20 prod.env", "cat ~/.netrc", "head ~/.git-credentials", "less ~/.aws/credentials",
        "cat ~/.docker/config.json", "jq . ~/.config/gh/hosts.yml", "yq .token secrets.yaml", "awk '{print $2}' ~/.config/rclone/rclone.conf",
        "bat ~/.config/agent-harness/op-service-token", "sort ~/.pgpass", "strings ~/.npmrc",
        "sudo cat ~/.config/rustdesk/RustDesk.toml", "timeout 5 cat ~/.config/rustdesk/RustDesk.toml", "sh -c 'cat ~/.config/rustdesk/RustDesk.toml'",
        "echo $(cat ~/.config/rustdesk/RustDesk.toml)", "find ~ -name x -exec cat ~/.netrc {} \\;",
        "grep -rn password ~/.config/rclone", "grep -v '^#' ~/.config/rclone/rclone.conf",
        # the pattern is skipped, the files after it still count; a `<` input counts; an -e pattern leaves every word a file
        "grep -rn token .env", "grep -e token -e key .env", "grep -A3 token ~/.netrc", "rg -g '*.toml' key ~/.config/rustdesk",
        "jq .x ~/.config/gh/hosts.yml", "jq --arg a b .x secrets.json", "grep token < .env", "cat <.env", "sed 's/a/b/' < ~/.netrc",
        "cat foo > out.txt .env", "diff .env.example .env", "cat -- .env",
        # a regex redaction of secret words, on any input
        "cat app.log | sed -E 's/(token|password)=[^ ]*/\\1=<hidden>/g'",
        "env | sed 's/\\(.*KEY.*=\\).*/\\1***/'",
        "perl -pe 's/(secret\\s*=\\s*).*/$1<redacted>/' out.txt",
        "awk '{gsub(/password=[^ ]+/, \"password=XXXX\")}1' out.txt",
        "pwsh -c \"(Get-Content f.txt) -replace '(password|key)=.*','$1=<hidden>'\"",
    ]
    ALLOWED = [
        READER + " ~/.config/rustdesk/RustDesk.toml",
        READER + " ~/.config/rustdesk/peers/1.toml --show view_style",
        "config-show ~/.config/rclone/rclone.conf --format ini",
        "ls ~/.config/rustdesk ~/.config/rustdesk/peers", "stat ~/.config/rustdesk/RustDesk.toml", "wc -l ~/.config/rclone/rclone.conf",
        "grep -l keyboard ~/.config/rustdesk/*", "grep -c password ~/.config/rustdesk/RustDesk.toml", "grep -q token .env",
        "grep -rl token ~/.config/rclone", "test -f ~/.netrc", "cp ~/.config/rclone/rclone.conf /tmp/backup.conf", "chmod 600 ~/.netrc",
        "rm ~/.config/rustdesk/RustDesk2.toml", "sed -i 's/token/TOKEN/' ~/.netrc", "sed -i.bak 's/a=1/a=2/' .env",
        "cat README.md", "cat .env.example", "cat .env.sample", "cat config.toml", "cat ~/.config/hypr/hyprland.lua", "sed -n 1,5p ~/git/foo/main.py",
        "grep -rn password src/", "grep -n token docs/auth.md", "jq .name package.json", "yq .version Chart.yaml", "cat environment.md",
        "git commit -m \"never sed s/password/<hidden>/ a config\"", "sed -i 's/password/<password>/' app.py",
        "sed 's/foo/bar/' ~/git/x/config.toml", "sed -E 's/token/TOKEN/' notes.txt", "sed 's/password/passphrase/' doc.md",
        "cat > pr.md <<'EOF'\nrefused: sed 's/password/<hidden>/' ~/.config/rustdesk/RustDesk.toml\nEOF",
        "echo cat ~/.config/rustdesk/RustDesk.toml", "grep pkill ~/git/notes.md",
        # a search pattern, filter or script that names a credential file is not a file read (review round 1, f1)
        "grep -rn '\\.env' src/", "grep -rn rclone.conf docs/", "rg RustDesk.toml ~/notes", "jq .env package.json",
        "grep -rn 'credentials.json' .", "grep -n -e .netrc README.md", "rg -g '*.env' token src/", "sed -n '/.env/p' notes.md",
        "awk '/rclone.conf/' notes.md", "yq .env.example config.yaml", "grep -rn -A3 .pgpass docs/", "jq --arg f .env '.x' package.json",
        # a `>` or `>>` target is written, not read (f2)
        "cat > .env <<'EOF'\nA=1\nEOF", "cat foo.txt > .env", "cat > ~/.netrc", "cat foo >> .env", "cat foo >.env", "cat foo 2>/dev/null >> ~/.netrc",
        "cat foo &> ~/.config/rclone/rclone.conf", "cat <<'EOF' >.env\nA=1\nEOF", "echo hi | tee .env", "sed 's/a/b/' in.txt > ~/.config/rclone/rclone.conf",
    ]

    def test_refused_shapes_name_the_reader_on_every_profile(self):
        for profile in ("personal", "axon-work-computer", None):
            for text in self.REFUSED:
                with self.subTest(profile=profile, text=text):
                    message = check(text, profile=profile, env={"HOME": "/home/u"})
                    self.assertTrue(message)
                    self.assertIn("refused in agent sessions", message)
                    self.assertIn(self.READER + " FILE", message)

    def test_allowed_shapes_pass_on_every_profile(self):
        for profile in ("personal", "axon-work-computer", None):
            for text in self.ALLOWED:
                with self.subTest(profile=profile, text=text):
                    self.assertIsNone(check(text, profile=profile, env={"HOME": "/home/u"}))

    def test_the_refusal_suggests_diffing_two_reader_outputs(self):
        self.assertIn("diff their `config-show` outputs", check("diff .env.example .env", env={"HOME": "/home/u"}))

    def test_the_read_refusal_names_the_file_and_the_show_flag(self):
        message = check("cat ~/.config/rustdesk/RustDesk.toml", env={"HOME": "/home/u"})
        self.assertIn("`cat` on credential config (RustDesk.toml)", message)
        self.assertIn("--show KEY", message)

    def test_the_refusal_never_repeats_a_secret_from_the_command(self):
        message = check("sed -E 's/(password)=hunter2/\\1=<hidden>/' ~/.config/rustdesk/RustDesk.toml", env={"HOME": "/home/u"})
        self.assertNotIn("hunter2", message)

    def test_a_relative_path_uses_the_commands_directory(self):
        self.assertTrue(check("cat peers/1.toml", cwd="/home/u/.config/rustdesk"))
        self.assertIsNone(check("cat peers/1.toml", cwd="/home/u/git/app"))


class DoorDelivery(unittest.TestCase):
    """Rule `door`: a command named by a playbook rule's `At:` line is refused once with the rule text, by asking the coordinator's renderer (here a stub script).
    The real script and `bash_rules.py` are copied beside a `door.json` that points at the stub and an index of the prefixes the renderer answers for."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hooks = Path(self.tmp) / "hooks"
        self.hooks.mkdir()
        for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
            shutil.copy(HOOKS / name, self.hooks / name)
        self.state = Path(self.tmp) / "state"
        (self.state / "t3-hook").mkdir(parents=True)
        self.calls = Path(self.tmp) / "calls.jsonl"
        self.log = Path(self.tmp) / "guard.jsonl"
        self.stub = Path(self.tmp) / "stub.py"
        self.set_renderer('print(json.dumps({"text": "This call is refused in agent sessions this once (door cmd:gh pr create): rule 1234abcd"}))')
        self.set_index(["gh pr create", "kubectl"])
        self.set_config({"enabled": True, "command": [sys.executable, str(self.stub)], "state": str(self.state)})

    def set_renderer(self, body):
        self.stub.write_text("import json, sys\nask = json.load(sys.stdin)\nopen(%r, 'a').write(json.dumps(ask) + '\\n')\n%s\n" % (str(self.calls), body))

    def set_index(self, cmds):
        (self.state / "t3-hook" / "door-index.json").write_text(json.dumps({"cmds": cmds, "tools": []}))

    def set_config(self, config):
        (self.hooks / "door.json").write_text(json.dumps(config))

    def asked(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def run_hook(self, command, payload=None, profile=None):
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_DOOR", "AGENT_HARNESS_PROFILE", "COORDINATOR_STATE_DIR")}
        if profile:
            env["AGENT_HARNESS_PROFILE"] = profile
        env["AGENT_HARNESS_GUARD_LOG"] = str(self.log)
        body = {"tool_name": "Bash", "cwd": self.tmp, "session_id": "run-1", "tool_input": {"command": command}}
        body.update(payload or {})
        return _run_hook_proc(self.hooks / "refuse_pattern_kill.py", input=json.dumps(body), env=env)

    def test_a_command_at_a_door_is_refused_with_the_rule_text_and_names_the_run(self):
        run = self.run_hook("gh pr create --title x")
        self.assertEqual(run.returncode, 2)
        self.assertIn("refused in agent sessions", run.stderr)
        self.assertIn("1234abcd", run.stderr)
        (ask,) = self.asked()
        self.assertEqual((ask["run"], ask["kind"], ask["value"], ask["adapter"]), ("run-1", "cmd", "gh pr create --title x", "claude"))

    def test_the_renderer_is_not_started_for_a_command_no_door_names(self):
        for command in ("ls -la", "gh pr view 3", "git status && echo hi", "gh pr"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 0)
        self.assertEqual(self.asked(), [])

    def test_a_prefix_matches_by_words_and_through_a_path_a_pipe_and_a_compound(self):
        for command in ("/usr/bin/kubectl get pods", "echo x | kubectl apply -f -", "cd /tmp && gh pr create"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command).returncode, 2)
        self.assertEqual(self.run_hook("kubectlx get pods").returncode, 0)

    def test_a_repo_flag_before_the_gh_subcommand_does_not_hide_the_door(self):
        for command in ("gh -R owner/repo pr create --title x", "gh --repo owner/repo pr create", "gh --repo=owner/repo pr create", "gh -R=owner/repo pr create"):
            with self.subTest(command=command):
                self.assertEqual(self.run_hook(command, {"session_id": "run-" + str(abs(hash(command)))}).returncode, 2)
        self.assertEqual([ask["value"] for ask in self.asked()].count("gh pr create --title x"), 1)
        self.assertEqual({ask["value"] for ask in self.asked()}, {"gh pr create --title x", "gh pr create"})
        # only the flag straight after gh is dropped: a `-R` elsewhere, and other gh commands, are as typed
        self.assertEqual(self.run_hook("gh -R owner/repo pr view 3").returncode, 0)

    def test_pr_open_reaches_its_door_on_both_profiles(self):
        self.set_index(["gh pr create", "pr-open", "kubectl"])
        self.set_renderer('print(json.dumps({"text": "This call is refused in agent sessions this once (door cmd:pr-open): rule 1234abcd"}))')
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                run = self.run_hook("pr-open --edit 5 --body-file /tmp/pr-5-body.AbCdEf", {"session_id": "run-" + profile}, profile=profile)
                self.assertEqual(run.returncode, 2)
                self.assertIn("door cmd:pr-open", run.stderr)
        self.assertEqual({ask["value"] for ask in self.asked()}, {"pr-open --edit 5 --body-file /tmp/pr-5-body.AbCdEf"})

    def test_the_told_refusal_writes_no_guard_log_line_of_its_own(self):
        self.assertEqual(self.run_hook("gh pr create").returncode, 2)
        self.assertFalse(self.log.exists())

    def test_a_renderer_with_nothing_to_tell_lets_the_command_run(self):
        self.set_renderer("print('{}')")
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(len(self.asked()), 1)

    def test_a_renderer_that_fails_or_prints_rubbish_lets_the_command_run(self):
        for body in ("sys.exit(3)", "print('not json')", "print(json.dumps({'text': 5}))"):
            with self.subTest(body=body):
                self.set_renderer(body)
                self.assertEqual(self.run_hook("gh pr create").returncode, 0)

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_a_renderer_that_fails_is_one_door_failed_line_that_names_the_failure_and_never_the_command(self):
        for body, want in (("sys.exit(3)", "exited 3"), ("print('not json')", "not readable"), ("sys.stderr.write('t3-hook --door: no playbook\\n')", "no playbook"), ("sys.stderr.write('boom\\n'); sys.exit(1)", "exited 1: boom")):
            with self.subTest(body=body):
                self.log.unlink(missing_ok=True)
                self.set_renderer(body)
                self.assertEqual(self.run_hook("gh pr create --body SECRET-VALUE").returncode, 0)
                (record,) = self.records()
                self.assertEqual((record["action"], record["run"], record["adapter"]), ("door-failed", "run-1", "claude"))
                self.assertIn(want, record["reason"])
                self.assertNotIn("SECRET-VALUE", self.log.read_text())

    def test_the_callers_wait_longer_than_the_renderer_so_a_hang_is_logged_not_killed(self):
        # A renderer that hangs is cut off after DOOR_TIMEOUT seconds and logged as a `door-failed` line. The hosts that run this script (Pi's extension, the Codex hook, Cursor's shell_guard) must not stop it first.
        inner = int(re.search(r"timeout=(\d+),\s*env=dict\(self\.env, COORDINATOR_STATE_DIR", (HOOKS / "refuse_pattern_kill.py").read_text()).group(1))
        pi = re.search(r"timeout:\s*(\d+)_(\d{3})", (ROOT / "dot_pi/private_agent/extensions/refuse-pattern-kill/index.ts").read_text())
        codex = re.search(r"timeout:\s*(\d+)\}", (ROOT / "dot_codex/modify_hooks.json.tmpl").read_text())
        cursor = re.search(r"timeout\s*=\s*(\d+)", (ROOT / "dot_cursor/hooks/executable_shell_guard.py").read_text())
        for name, outer in (("Pi", int(pi.group(1)) if pi.group(2) == "000" else None), ("Codex", int(codex.group(1))), ("Cursor", int(cursor.group(1)))):
            self.assertIsNotNone(outer, name)
            self.assertGreater(outer, inner, "%s stops the classifier after %s s, before its %s s renderer wait" % (name, outer, inner))

    def test_nothing_to_tell_and_a_told_refusal_write_no_failure_line(self):
        self.set_renderer("print('{}')")
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.set_renderer("print(json.dumps({'text': 'This call is refused in agent sessions this once: x'}))")
        self.assertEqual(self.run_hook("gh pr create").returncode, 2)
        self.set_renderer("pass")
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(self.records(), [])

    def test_no_session_id_no_config_or_a_disabled_config_means_no_door(self):
        self.assertEqual(self.run_hook("gh pr create", {"session_id": ""}).returncode, 0)
        self.set_config({"enabled": False, "command": [sys.executable, str(self.stub)], "state": str(self.state)})
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        (self.hooks / "door.json").unlink()
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(self.asked(), [])

    def test_a_missing_or_broken_index_means_no_door_and_a_broken_one_is_in_the_log(self):
        (self.state / "t3-hook" / "door-index.json").write_text("{not json")
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        (record,) = self.records()
        self.assertEqual((record["action"], record["run"]), ("door-failed", "run-1"))
        self.assertIn("index could not be read", record["reason"])
        self.log.unlink()
        (self.state / "t3-hook" / "door-index.json").unlink()
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(self.asked(), [])
        self.assertEqual(self.records(), [])  # no index yet is not a failure

    def test_a_door_json_that_is_there_and_broken_is_in_the_log_and_a_missing_one_is_not(self):
        for text in ("{not json", "[1]", json.dumps({"enabled": True}), json.dumps({"enabled": True, "command": ["x"]})):
            with self.subTest(text=text):
                self.log.unlink(missing_ok=True)
                (self.hooks / "door.json").write_text(text)
                self.assertEqual(self.run_hook("gh pr create").returncode, 0)
                (record,) = self.records()
                self.assertEqual(record["action"], "door-failed")
                self.assertIn("door.json", record["reason"])
        self.log.unlink(missing_ok=True)
        (self.hooks / "door.json").unlink()
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(self.records(), [])

    def test_cursor_is_named_by_its_conversation_id(self):
        run = self.run_hook("gh pr create", {"session_id": None, "conversation_id": "conv-9"})
        self.assertEqual(run.returncode, 2)
        (ask,) = self.asked()
        self.assertEqual((ask["run"], ask["adapter"]), ("conv-9", "cursor"))

    def test_the_adapter_is_taken_from_the_payload_when_the_caller_names_it(self):
        self.assertEqual(self.run_hook("gh pr create", {"adapter": "pi"}).returncode, 2)
        self.assertEqual(self.asked()[0]["adapter"], "pi")

    def test_another_rule_refuses_first_and_the_renderer_is_not_asked(self):
        self.set_index(["gh pr create", "gh pr merge"])
        run = self.run_hook("gh pr merge 3 && gh pr create", profile="personal")
        self.assertEqual(run.returncode, 2)
        self.assertNotIn("1234abcd", run.stderr)
        self.assertEqual(self.asked(), [])

    def render(self, profile, extra=""):
        home = Path(self.tmp) / ("home-" + profile + str(len(extra)))
        home.mkdir()
        config = Path(self.tmp) / (profile + str(len(extra)) + ".yaml")
        config.write_text("data:\n  profile: %s\n%s" % (profile, extra))
        run = subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(config), "--config-format", "yaml", "--destination", str(home), "execute-template"],
                             input=(HOOKS / "door.json.tmpl").read_text(), capture_output=True, text=True, env=dict(os.environ, HOME=str(home)), timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return home, json.loads(run.stdout)

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
    def test_the_rendered_file_names_each_profiles_own_renderer_and_state_directory(self):
        home, personal = self.render("personal")
        self.assertEqual(personal["state"], str(home / ".local/share/coordinator"))
        self.assertEqual(personal["command"][-2:], [str(home / "git/coordinator/src/t3-hook/hook.ts"), "--door"])
        home, work = self.render("axon-work-computer")
        self.assertEqual(work["state"], str(home / ".local/share/coordinator-work"))
        self.assertEqual(work["command"][-2:], [str(home / "coordinator-work/src/t3-hook/hook.ts"), "--door"])
        self.assertIs(work["enabled"], True)
        self.assertIs(personal["enabled"], False)   # the personal desktop installs none of the coordinator's hooks by default (coordinator_hook_off)
        _, named = self.render("personal", "  instances:\n    coordinator:\n      repo: /srv/coordinator\n")
        self.assertIs(named["enabled"], True)   # on when local data names a checkout on purpose

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
    def test_remove_coordinator_hook_renders_the_door_off(self):
        _, off = self.render("personal", "  agentHost:\n    removeCoordinatorHook: true\n")
        self.assertIs(off["enabled"], False)
        _, on = self.render("personal", "  agentHost:\n    removeCoordinatorHook: false\n  instances:\n    coordinator:\n      repo: /srv/coordinator\n")
        self.assertIs(on["enabled"], True)
        _, wins = self.render("personal", "  agentHost:\n    removeCoordinatorHook: true\n  instances:\n    coordinator:\n      repo: /srv/coordinator\n")
        self.assertIs(wins["enabled"], False)
        _, work = self.render("axon-work-computer", "  agentHost:\n    removeCoordinatorHook: false\n")
        self.assertIs(work["enabled"], True)

    def test_a_renderer_that_tells_once_per_run_lets_the_same_command_pass_the_second_time(self):
        told = Path(self.tmp) / "told.json"
        self.set_renderer("""
import os
told = %r
seen = json.load(open(told)) if os.path.exists(told) else []
if ask["run"] in seen:
    print("{}")
else:
    json.dump(seen + [ask["run"]], open(told, "w"))
    print(json.dumps({"text": "This call is refused in agent sessions this once (door cmd:gh pr create): rule 1234abcd"}))
""" % str(told))
        self.assertEqual(self.run_hook("gh pr create").returncode, 2)
        self.assertEqual(self.run_hook("gh pr create").returncode, 0)
        self.assertEqual(self.run_hook("gh pr create", {"session_id": "run-2"}).returncode, 2)


class Hook(unittest.TestCase):
    """The real script, copied beside a `profile` file in a temp dir."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.hooks = Path(cls.tmp) / "hooks"
        cls.hooks.mkdir()
        for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
            shutil.copy(HOOKS / name, cls.hooks / name)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_hook(self, command, tool="Bash", profile=None, argv=None, hooks=None, cwd=None, extra_env=None):
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        if profile:
            env["AGENT_HARNESS_PROFILE"] = profile
        env.update(extra_env or {})
        payload = {"tool_name": tool, "cwd": cwd or self.tmp, "tool_input": {"command": command}}
        if tool is None:
            del payload["tool_name"]
        return _run_hook_proc((hooks or self.hooks) / "refuse_pattern_kill.py", *(argv or []), input=json.dumps(payload), env=env)

    def set_profile_file(self, text):
        path = self.hooks / "profile"
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text)

    def test_the_profile_comes_from_the_file_beside_the_script(self):
        merge = "gh pr merge 12"
        for text, want in [("personal\n", 2), ("axon-work-computer\n", 2), ("termux\n", 0), (None, 0), ("", 0)]:
            with self.subTest(profile_file=text):
                self.set_profile_file(text)
                self.assertEqual(self.run_hook(merge).returncode, want)
        self.set_profile_file(None)

    def test_the_env_var_overrides_the_file(self):
        self.set_profile_file("termux\n")
        self.assertEqual(self.run_hook("gh pr merge 12", profile="personal").returncode, 2)
        self.set_profile_file("personal\n")
        self.assertEqual(self.run_hook("gh pr merge 12", profile="termux").returncode, 0)
        self.set_profile_file(None)

    def test_poll_and_heredoc_run_with_no_profile_at_all(self):
        self.set_profile_file(None)
        self.assertEqual(self.run_hook("until ok; do sleep 1; done").returncode, 2)
        self.assertEqual(self.run_hook("cat <<EOF\n`date`\nEOF").returncode, 2)

    def test_monitor_skips_sleep_poll_only(self):
        self.assertEqual(self.run_hook("until ok; do sleep 1; done", tool="Monitor").returncode, 0)
        self.assertEqual(self.run_hook("until ok; do sleep 1; done", tool="Bash").returncode, 2)
        self.assertEqual(self.run_hook("until ok; do sleep 1; done", tool=None).returncode, 2)  # Pi sends no tool name
        self.assertEqual(self.run_hook("pkill x", tool="Monitor").returncode, 2)
        self.assertEqual(self.run_hook("gh pr merge 1", tool="Monitor", profile="personal").returncode, 2)

    def test_every_refusal_carries_the_phrase_the_pi_extension_looks_for(self):
        for command, profile in [("until ok; do sleep 1; done", None), ("cat <<EOF\n`x`\nEOF", None), ("gh pr merge 1", "personal"),
                                 ("gh pr create --body-file b.md", "personal"),
                                 ("kubectl --context a get no", "personal"), ("pkill x", None),
                                 ("cd ~/git/coordinator && git merge origin/main", None),
                                 ("cat ~/.config/rustdesk/RustDesk.toml", None)] + (
                [("docker build .", "personal")] if sys.platform.startswith("linux") else []):
            with self.subTest(command=command):
                run = self.run_hook(command, profile=profile)
                self.assertEqual(run.returncode, 2)
                self.assertIn("refused in agent sessions", run.stderr)

    def test_the_command_flag_works_too(self):
        run = self.run_hook("", argv=["--command", "until ok; do sleep 1; done"])
        self.assertEqual(run.returncode, 2)
        self.assertIn("run-and-wake", run.stderr)

    def test_an_error_inside_the_new_rules_allows_the_command(self):
        broken = Path(self.tmp) / "broken"
        broken.mkdir()
        shutil.copy(HOOKS / "refuse_pattern_kill.py", broken / "refuse_pattern_kill.py")
        (broken / "bash_rules.py").write_text("def refusal(text, ctx):\n    raise RuntimeError('boom')\nContext = lambda **kw: None\n")
        run = self.run_hook("until ok; do sleep 1; done", hooks=broken)
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(self.run_hook("pkill x", hooks=broken).returncode, 2)  # the old check still works
        (broken / "bash_rules.py").unlink()  # a missing sibling allows too
        self.assertEqual(self.run_hook("until ok; do sleep 1; done", hooks=broken).returncode, 0)

    def set_container_file(self, text):
        path = self.hooks / "container"
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(text)

    def run_pod_hook(self, command, container_env=None, log=None):
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_HARNESS_CONTAINER", "AGENT_HARNESS_GUARD_LOG")}
        if container_env is not None:
            env["AGENT_HARNESS_CONTAINER"] = container_env
        env["AGENT_HARNESS_GUARD_LOG"] = str(log or os.devnull)
        payload = {"tool_name": "Bash", "cwd": self.tmp, "tool_input": {"command": command}}
        return _run_hook_proc(self.hooks / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)

    def test_the_pod_comes_from_the_container_file_beside_the_script(self):
        for text, want in [("true\n", 2), ("false\n", 0), (None, 0), ("", 0)]:
            with self.subTest(container_file=text):
                self.set_container_file(text)
                run = self.run_pod_hook("npx vitest run" if want else "kgate -- npx vitest run")
                self.assertEqual(run.returncode, want)
                if want:
                    self.assertIn("kgate", run.stderr)
        self.set_container_file(None)

    def test_the_container_env_var_overrides_the_file(self):
        self.set_container_file("false\n")
        self.assertEqual(self.run_pod_hook("npm test", container_env="true").returncode, 2)
        self.set_container_file("true\n")
        self.assertEqual(self.run_pod_hook("kgate -- npm test", container_env="false").returncode, 0)
        self.set_container_file(None)

    def test_the_heavy_refusal_carries_the_phrase_the_pi_extension_blocks_on(self):   # refuse-pattern-kill/index.ts REFUSAL_MARK
        self.set_container_file("true\n")
        run = self.run_pod_hook("npx vitest run")
        self.assertEqual(run.returncode, 2)
        self.assertIn("refused in agent sessions", run.stderr)
        self.set_container_file(None)

    def test_a_python_suite_is_refused_and_one_test_passes_through_the_real_script(self):
        self.set_container_file("true\n")
        for command in ("python3 -m unittest discover -s tests/x", "python3 -m unittest", "pytest tests", "scripts/ci-linux.sh", "python3 tools/linux_check.py --jobs 6",
                        "python3 tools/x.py --jobs 6 tests/t3-hub"):
            with self.subTest(refused=command):
                run = self.run_pod_hook(command)
                self.assertEqual(run.returncode, 2)
                self.assertIn("run-and-wake -- kgate -- <cmd>", run.stderr)
        for command in ("python3 -m unittest pkg.module.Class.test_name", "pytest tests/x/test_y.py::test_z", "pytest -k expr", "python3 tests/x/test_y.py",
                        "kgate -- python3 -m unittest discover -s tests/x", "run-and-wake -- kgate -- python3 tools/linux_check.py --jobs 6"):
            with self.subTest(allowed=command):
                self.assertEqual(self.run_pod_hook(command).returncode, 0)
        self.assertEqual(self.run_pod_hook("kgate -- python3 -m unittest discover -s tests/x", container_env="false").returncode, 0)
        self.set_container_file(None)

    def test_in_the_pod_kgate_runs_and_light_commands_pass_through_the_real_script(self):
        self.set_container_file("true\n")
        for command in ("kgate -- npm test", "run-and-wake -- kgate -- npx vitest run", "git status", "npm run typecheck"):
            with self.subTest(command=command):
                self.assertEqual(self.run_pod_hook(command).returncode, 0)
        self.set_container_file(None)

    def test_a_refusal_is_one_json_line_in_the_guard_log(self):
        log = Path(self.tmp) / "state" / "guard.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.unlink(missing_ok=True)
        self.assertEqual(self.run_pod_hook("npm test", container_env="true", log=log).returncode, 2)
        self.assertEqual(self.run_pod_hook("git status", container_env="true", log=log).returncode, 0)  # an allowed command writes nothing
        self.assertEqual(self.run_pod_hook("kgate -- npm test", container_env="false", log=log).returncode, 0)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["action"], records[0]["rule"], records[0]["tool"]), ("refuse", "heavy", "Bash"))
        self.assertNotIn("command", records[0])  # a refused command can hold a token
        self.assertRegex(records[0]["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d")

    def test_the_record_holds_the_matched_command_and_the_directory_but_not_the_rest_of_the_command(self):
        log = Path(self.tmp) / "state" / "guard.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.unlink(missing_ok=True)
        secret = "ghp_notARealToken123456789"
        self.assertEqual(self.run_pod_hook("API_KEY=%s npx vitest run --reporter=%s" % (secret, secret), container_env="true", log=log).returncode, 2)
        self.assertEqual(self.run_pod_hook("npm run test:unit -- --token %s" % secret, container_env="true", log=log).returncode, 2)
        self.assertEqual(self.run_pod_hook("until ok; do sleep 1; done", container_env="true", log=log).returncode, 2)  # a rule with no fixed list
        text = log.read_text()
        self.assertNotIn(secret, text)
        self.assertNotIn("--reporter", text)
        self.assertNotIn("--token", text)
        records = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([(r["rule"], r["matched"]) for r in records], [("heavy", "npx vitest"), ("heavy", "npm run test:unit"), ("poll", None)])
        for record in records:
            self.assertEqual(record["cwd"], self.tmp)

    def test_a_record_without_a_tool_name_is_still_logged(self):   # the Pi extension sends tool_name "bash"; other callers may send none
        log = Path(self.tmp) / "state" / "guard.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_GUARD_LOG"}
        env.update(AGENT_HARNESS_CONTAINER="true", AGENT_HARNESS_GUARD_LOG=str(log))
        for payload, tool in (({"tool_name": "bash", "tool_input": {"command": "npm test"}}, "bash"), ({"tool_input": {"command": "npm test"}}, None)):
            run = subprocess.run([sys.executable, str(self.hooks / "refuse_pattern_kill.py")], input=json.dumps(payload),
                                 capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(run.returncode, 2)
        self.assertEqual([json.loads(line)["tool"] for line in log.read_text().splitlines()], ["bash", None])

    @unittest.skipUnless(sys.platform.startswith("linux"), "the docker rule runs on Linux only")
    def test_the_reviewers_real_docker_runs_are_refused_through_the_real_script(self):
        """Homelab#288 round 2: the reviewer ran the pinned Yamtrack image with `docker run` (recorded tool calls in fixtures/)."""
        for name in ("docker-run-yamtrack-reviewer-1.json", "docker-run-yamtrack-reviewer-2.json"):
            payload = json.loads((Path(__file__).parent / "fixtures" / name).read_text())
            env = dict(os.environ, AGENT_HARNESS_PROFILE="personal")
            with self.subTest(fixture=name):
                run = subprocess.run([sys.executable, str(self.hooks / "refuse_pattern_kill.py")], input=json.dumps(payload),
                                     capture_output=True, text=True, env=env, timeout=30)
                self.assertEqual(run.returncode, 2)
                self.assertIn("`docker run` is refused in agent sessions", run.stderr)
                self.assertIn("kgate", run.stderr)
                self.assertIn("throwaway namespace", run.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the docker rule runs on Linux only")
    def test_docker_is_left_alone_on_the_work_profile_and_with_no_profile(self):
        self.set_profile_file(None)
        self.assertEqual(self.run_hook("docker run alpine", profile="personal").returncode, 2)
        self.assertEqual(self.run_hook("docker run alpine", profile="axon-work-computer").returncode, 0)
        self.assertEqual(self.run_hook("docker run alpine").returncode, 0)
        self.assertEqual(self.run_hook("docker ps", profile="personal").returncode, 0)

    def run_fixture(self, name, home="/home/user", profile=None):
        payload = json.loads((Path(__file__).parent / "fixtures" / name).read_text())
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        env["HOME"] = home
        if profile:
            env["AGENT_HARNESS_PROFILE"] = profile
        return _run_hook_proc(self.hooks / "refuse_pattern_kill.py", input=json.dumps(payload), env=env)

    def test_the_real_live_checkout_commands_are_refused_through_the_real_script(self):
        """2026-11-16: a builder ran `git merge origin/main` in ~/git/coordinator (and reset it 13 s later); 2026-11-11: a reviewer checked out
        PR #438 there and the daemon restarted onto PR code. The fixtures are hand-built in the hook's PreToolUse JSON shape from the
        command texts (no transcript of the 11-11 command survives, so both its likely forms are here: `git checkout` and `gh pr checkout`)."""
        for name, spelling in [("live-git-merge-cd.json", "git merge"), ("live-git-merge-C.json", "git merge"),
                               ("live-git-checkout-pr438.json", "git checkout"), ("live-gh-pr-checkout-438-cd.json", "gh pr checkout"),
                               ("live-gh-pr-checkout-438-cwd.json", "gh pr checkout")]:
            for profile in ("axon-work-computer", None):
                with self.subTest(fixture=name, profile=profile):
                    run = self.run_fixture(name, profile=profile)
                    self.assertEqual(run.returncode, 2)
                    self.assertIn("`%s` in the live coordinator checkout" % spelling, run.stderr)
                    self.assertIn("refused in agent sessions", run.stderr)
                    self.assertIn("git worktree add ~/tmp-home/<name> origin/main", run.stderr)

    def test_the_personal_profile_does_not_refuse_the_live_checkout_commands(self):
        """The personal profile has no coordinator daemon checkout: the same fixtures pass."""
        for name in ("live-git-merge-cd.json", "live-git-merge-C.json", "live-git-checkout-pr438.json", "live-gh-pr-checkout-438-cd.json", "live-gh-pr-checkout-438-cwd.json"):
            with self.subTest(fixture=name):
                self.assertEqual(self.run_fixture(name, profile="personal").returncode, 0)

    def test_the_deploy_and_the_main_run_start_pass_through_the_real_script(self):
        for name in ("live-git-ffonly-deploy.json", "live-git-main-run-start.json", "live-git-merge-abort.json"):
            with self.subTest(fixture=name):
                run = self.run_fixture(name)
                self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_the_fixture_home_decides_not_the_machine_it_runs_on(self):
        run = self.run_fixture("live-git-merge-cd.json", home="/Users/mac")
        self.assertEqual(run.returncode, 0)  # that command names /home/user/git/coordinator, which is no checkout of /Users/mac

    def test_the_real_rustdesk_commands_are_refused_through_the_real_script(self):
        """2026-11-16 (retro proposal 10): agents printed RustDesk key and password bytes after a line-regex redaction. The fixtures hold the
        command texts as the sessions ran them (no values in them), in the hook's PreToolUse JSON shape."""
        names = ("credential-rustdesk-cat-sed.json", "credential-rustdesk-sed-peer.json", "credential-rustdesk-grep-v.json",
                 "credential-powershell-replace.json")
        for profile in ("personal", "axon-work-computer"):
            for name in names:
                with self.subTest(fixture=name, profile=profile):
                    run = self.run_fixture(name, profile=profile)
                    self.assertEqual(run.returncode, 2)
                    self.assertIn("refused in agent sessions", run.stderr)
                    self.assertIn("agent-harness/bin/config-show FILE", run.stderr)

    def test_the_reader_and_an_ordinary_read_pass_through_the_real_script(self):
        for command in ("~/.local/share/agent-harness/bin/config-show ~/.config/rustdesk/RustDesk.toml", "cat README.md", "grep -l key ~/.config/rustdesk/*"):
            with self.subTest(command=command):
                run = self.run_hook(command, profile="personal")
                self.assertEqual((run.returncode, run.stderr), (0, ""))

    def test_the_rendered_profile_file_is_just_the_profile_name(self):
        text = (HOOKS / "profile.tmpl").read_text()
        self.assertEqual(text, "{{ .profile }}\n")

    def test_a_stash_write_is_refused_and_a_read_passes_through_the_real_script(self):
        """The commands of the 2026-11-24 incident, sent to the real script the way Claude Code sends them: JSON on stdin, from a worktree.
        Three writes are refused with the fix on stderr; `git stash list` passes. Every profile file gives the same answer."""
        worktree = f"{self.tmp}/wt-a"
        for profile in (None, "personal", "axon-work-computer"):
            for command, want in [("git stash", 2), ("git stash pop", 2), ("git -C %s stash push -m x" % worktree, 2), ("git stash list", 0)]:
                with self.subTest(profile=profile, command=command):
                    run = self.run_hook(command, profile=profile, cwd=worktree)
                    self.assertEqual(run.returncode, want, run.stderr)
                    if want == 2:
                        self.assertIn("refused in agent sessions", run.stderr)
                        self.assertIn("git worktree add <path> origin/main", run.stderr)

    def test_a_stash_refusal_writes_one_guard_log_line_naming_the_rule(self):
        log = Path(self.tmp) / "guard.jsonl"
        run = self.run_hook("git stash pop", extra_env={"AGENT_HARNESS_GUARD_LOG": str(log)})
        self.assertEqual(run.returncode, 2, run.stderr)
        record = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((record["action"], record["rule"], record["matched"]), ("refuse", "stash", "git stash"))


@on_work
class LiveGitWorkCheckout(unittest.TestCase):
    """The work coordinator runs from its own checkout (~/coordinator-work, or the path in local data), which the `coordinator-instance` file names:
    git that changes it is refused as in ~/git/coordinator, and the same file's other path stays protected."""
    HOME = {"HOME": "/Users/test"}
    WORK = "/Users/test/coordinator-work"

    def work(self, text, cwd="/Users/test/tmp-home/x", repo=WORK, **kw):
        return check(text, env=self.HOME, cwd=cwd, profile="axon-work-computer", coordinator_repo=repo, **kw)

    def test_the_work_checkout_is_refused(self):
        for text, spelling in [("cd /Users/test/coordinator-work && git merge origin/main", "git merge"),
                               ("git -C /Users/test/coordinator-work commit -m x", "git commit"),
                               ("cd ~/coordinator-work && git checkout main", "git checkout"),
                               ("cd /Users/test/coordinator-work/src && git add -A", "git add")]:
            with self.subTest(text=text):
                self.assertIn(spelling, self.work(text) or "")

    def test_gh_pr_checkout_in_the_work_checkout_is_refused(self):
        self.assertIn("gh pr checkout", self.work("gh pr checkout 5", cwd="/Users/test/coordinator-work") or "")
        self.assertIsNone(self.work("gh pr checkout 5", cwd="/Users/test/tmp-home/x"))

    def test_a_path_set_in_local_data_is_refused_too(self):
        self.assertIn("git merge", self.work("git -C /Volumes/Workshop/work/coordinator merge origin/main", repo="/Volumes/Workshop/work/coordinator") or "")

    def test_the_old_path_is_still_refused_on_work(self):
        self.assertIn("git merge", self.work("git -C /Users/test/git/coordinator merge origin/main") or "")

    def test_the_refusal_names_the_work_checkout_not_git_coordinator(self):
        msg = self.work("git -C /Users/test/coordinator-work merge origin/main") or ""
        self.assertIn("(/Users/test/coordinator-work)", msg)
        self.assertNotIn("~/git/coordinator", msg)
        self.assertIn("(/Users/test/coordinator-work)", self.work("gh pr checkout 5", cwd="/Users/test/coordinator-work") or "")

    def test_the_merge_refusals_name_the_work_merge_script(self):
        for text in ["gh pr merge 12 -R cartwmic/coordinator", "gh pr merge 12 -R acme/app"]:
            with self.subTest(text=text):
                msg = self.work(text) or ""
                self.assertIn("/Users/test/coordinator-work/scripts/merge-pr.sh", msg)
                self.assertNotIn("~/git/coordinator", msg)

    def test_the_other_pr_and_coordinator_merge_refusals_name_the_work_merge_script(self):
        script = "/Users/test/coordinator-work/scripts/merge-pr.sh"
        other = self.work("ci-main-status --merge-gate acme/app && pr-body-check acme/app 5 && gh pr merge 12 -R acme/app") or ""
        self.assertIn(script, other)
        self.assertNotIn("~/git/coordinator", other)
        coordinator = self.work("ci-main-status --merge-gate cartwmic/coordinator && pr-body-check cartwmic/coordinator 12 && gh pr merge 12 -R cartwmic/coordinator") or ""
        self.assertIn(script, coordinator)
        self.assertNotIn("~/git/coordinator", coordinator)

    def test_the_default_checkout_refusals_name_git_coordinator_on_the_work_profile_with_no_own_checkout(self):
        msg = check("git -C /Users/test/git/coordinator merge origin/main", env=self.HOME, cwd="/Users/test/tmp-home/x", profile="axon-work-computer") or ""
        self.assertIn("(~/git/coordinator)", msg)
        merge = check("gh pr merge 12 -R acme/app", env=self.HOME, cwd="/Users/test/tmp-home/x", profile="axon-work-computer") or ""
        self.assertIn("~/git/coordinator/scripts/merge-pr.sh", merge)

    def test_the_personal_profile_names_no_coordinator_checkout_or_script(self):
        self.assertIsNone(check("git -C /Users/test/git/coordinator merge origin/main", env=self.HOME, cwd="/Users/test/tmp-home/x", profile="personal"))
        merge = check("gh pr merge 12 -R acme/app", env={**self.HOME, "LAND_RAW_MERGE": "0"}, cwd="/Users/test/tmp-home/x", profile="personal") or ""
        self.assertIn("ci-main-status --merge-gate", merge)
        for gone in ("git/coordinator", "merge-pr.sh", "ledger", "--owner-approved", "For cartwmic/coordinator"):
            self.assertNotIn(gone, merge)
        work = check("gh pr merge 12 -R acme/app", env=self.HOME, cwd="/Users/test/tmp-home/x", profile="axon-work-computer") or ""
        self.assertEqual(work, bash_rules.MERGE_BARE)  # the work text is the constant, unchanged

    def test_reads_worktrees_and_other_checkouts_pass(self):
        for text in ["git -C /Users/test/coordinator-work log -3", "git -C /Users/test/coordinator-work fetch",
                     "git -C /Users/test/coordinator-work worktree add ~/tmp-home/x origin/main",
                     "git -C /Users/test/coordinator-work-notes commit -m x", "cd /Users/test/tmp-home/x && git commit -m x"]:
            with self.subTest(text=text):
                self.assertIsNone(self.work(text))

    def test_without_the_file_the_work_checkout_is_not_known(self):
        self.assertIsNone(self.work("git -C /Users/test/coordinator-work commit -m x", repo=None))


@on_work
class CheckMustGuard(unittest.TestCase):
    """A check counts only when the command it guards runs on the check's success. `! check && cmd` runs cmd when the check refused, and `true || check && cmd` runs
    it with the check skipped, so neither is a check; the plain `a && b && c` chain still is."""
    GATE, BODY, MERGE = "ci-main-status --merge-gate o/r", "pr-body-check o/r 5", "gh pr merge 5 --squash"
    F = "/tmp/comment.aB3xY9"
    CHECK, POST = "public-text-check --repo cartwmic/dotfiles --file comment=" + F, "gh pr comment 5 --body-file " + F
    ORIGINS = {"/work": "https://github.com/cartwmic/dotfiles.git"}

    def merge(self, text):
        return check(text)

    def comment(self, text):
        return check(text, origins=self.ORIGINS, visibility=lambda repo: "public")

    def shapes(self, first, second, last):
        """The shapes that must not count `first` (and, for a merge, `second`) as a check of `last`."""
        return [
            "! %s && %s && %s" % (first, second, last),                    # negated
            "%s && ! %s && %s" % (second, first, last),
            "%s && ! ! %s && %s" % (second, first, last),
            "! %s && %s" % (first, last),
            "%s || true && %s" % (first, last),                             # the exit status is dropped by `|| true`
            "true || %s && %s" % (first, last),                             # the check is skipped when the left side passes
            "%s && true || %s && %s" % (second, first, last),
            "%s; %s" % (first, last),                                       # a new statement
            "%s\n%s" % (first, last),
            "(%s) && %s" % (first, last),                                   # a subshell or group
            "( %s; true ) && %s" % (first, last),
            "{ %s; } && %s" % (first, last),
            "%s | cat && %s" % (first, last),                               # a pipe throws the exit status away
            "%s |& cat && %s" % (first, last),
            "%s | %s" % (first, last),                                      # the check runs beside the command, not before it
            "%s & %s" % (first, last),                                      # in the background
            "if ! %s; then %s; fi" % (first, last),                         # runs when the check refused
            "if %s; then %s; fi" % (first, last),
            "%s || %s" % (first, last),
            "sh -c '! %s && %s'" % (first, last),                           # the same, in a nested shell
            "%s && sh -c '! %s && %s'" % (second, first, last),
        ]

    def test_a_merge_after_a_check_that_does_not_guard_it_is_refused(self):
        for text in self.shapes(self.BODY, self.GATE, self.MERGE) + self.shapes(self.GATE, self.BODY, self.MERGE):
            with self.subTest(text=text):
                self.assertIsNotNone(self.merge(text))

    def test_the_refusal_says_what_makes_a_check_count(self):
        sentence = "A check counts only when the command it guards runs on the check's success"
        self.assertIn(sentence, self.merge("! %s && %s" % (self.BODY, self.MERGE)))
        self.assertIn(sentence, self.comment("! %s && %s" % (self.CHECK, self.POST)))

    def test_a_comment_after_a_check_that_does_not_guard_it_is_refused(self):
        for text in self.shapes(self.CHECK, "true", self.POST):
            with self.subTest(text=text):
                self.assertIsNotNone(self.comment(text))

    def test_the_plain_chain_and_the_shapes_that_guard_still_pass(self):
        for text in ["%s && %s && %s" % (self.GATE, self.BODY, self.MERGE),
                     "%s && %s && %s" % (self.BODY, self.GATE, self.MERGE),
                     "%s &&\n %s &&\n %s" % (self.GATE, self.BODY, self.MERGE),
                     "echo a || echo b && %s && %s && %s" % (self.GATE, self.BODY, self.MERGE),   # an earlier `||` is a different list
                     "echo a; %s && %s && %s" % (self.GATE, self.BODY, self.MERGE),
                     "(%s && %s && %s)" % (self.GATE, self.BODY, self.MERGE),
                     "%s && %s && %s | tee /tmp/out" % (self.GATE, self.BODY, self.MERGE),
                     "%s && %s && sh -c '%s'" % (self.GATE, self.BODY, self.MERGE)]:
            with self.subTest(text=text):
                self.assertIsNone(self.merge(text))
        self.assertIsNone(self.comment("%s && %s" % (self.CHECK, self.POST)))
        self.assertIsNone(self.comment("echo a || echo b && %s && %s" % (self.CHECK, self.POST)))

    def test_a_merge_at_the_end_of_a_pipeline_after_the_checks_is_guarded(self):
        self.assertIsNone(self.merge("%s && %s && echo x | %s" % (self.GATE, self.BODY, self.MERGE)))
        self.assertIsNotNone(self.merge("%s && echo x | %s" % (self.GATE, self.MERGE)))
        self.assertIsNotNone(self.merge("%s | %s" % (self.BODY, self.MERGE)))

    def test_the_guard_log_says_why_a_merge_or_comment_was_refused(self):
        def log(text, **kw):
            context = bash_rules.Context(**dict(ctx(**kw)._asdict(), platform="linux"))
            return bash_rules.refusal(text, context)[1].log
        unguarded, missing = bash_rules.MERGE_UNGUARDED, bash_rules.MERGE_MISSING
        for text, reason in [
                (self.MERGE, missing),                                                          # no check at all
                ("%s && %s" % (self.GATE, self.MERGE), missing),                                # the body check is absent; the gate there does guard
                ("%s && %s" % (self.BODY, self.MERGE), missing),
                ("%s >/dev/null && %s && %s" % (self.GATE, self.BODY, self.MERGE), missing),    # a check not in its real form is not a check seen
                ("sh -c '%s && %s' && %s" % (self.GATE, self.BODY, self.MERGE), missing),       # checks in a nested shell do not guard a merge outside it
                ("! %s && %s && %s" % (self.BODY, self.GATE, self.MERGE), unguarded),           # negated
                ("%s && %s || true && %s" % (self.GATE, self.BODY, self.MERGE), unguarded),
                ("%s; %s && %s" % (self.GATE, self.BODY, self.MERGE), unguarded),
                ("%s | cat && %s && %s" % (self.GATE, self.BODY, self.MERGE), unguarded)]:
            with self.subTest(text=text):
                self.assertEqual(log(text), {"reason": reason, "command": "gh pr merge"})
        self.assertIn("another pull request", log("%s && %s && gh pr merge 6" % (self.GATE, self.BODY))["reason"])
        self.assertEqual(log("%s && %s && gh pr merge 5 -R cartwmic/cartwmic-homelab-v2" % (self.GATE, self.BODY)),
                         {"reason": "homelab merge goes through its merge script", "command": "gh pr merge"})
        self.assertEqual(log("%s && %s && gh pr merge 5 -R cartwmic/coordinator" % (self.GATE, self.BODY)),
                         {"reason": "coordinator merge goes through its merge script", "command": "gh pr merge"})
        kw = dict(origins=self.ORIGINS, visibility=lambda repo: "public")
        self.assertEqual(log(self.POST, **kw)["reason"], "the comment check is missing, or is not in its real form")
        self.assertEqual(log("! %s && %s" % (self.CHECK, self.POST), **kw)["reason"], "the comment check is written before the comment but the comment does not run on its success")
        self.assertEqual(log("%s || true && %s" % (self.CHECK, self.POST), **kw)["reason"], "the comment check is written before the comment but the comment does not run on its success")

    def test_the_check_that_is_negated_in_one_place_still_fails_the_chain_in_a_nested_shell(self):
        self.assertIsNotNone(self.merge("%s && sh -c '! %s && %s'" % (self.GATE, self.BODY, self.MERGE)))


class ShartifactsLinkRuleTest(unittest.TestCase):
    """The `shartifacts-link` rule (work profile only): no link to shartifacts.internal.cartwmic.com in a pull request or issue title, body or comment, because its readers cannot open the host."""

    LINK = "https://shartifacts.internal.cartwmic.com/a/1234"
    PRIVATE = {"origins": {"/work": "https://github.com/cartwmic/dotfiles.git"}, "visibility": lambda repo: "private"}  # the public-comment rule allows a private repository, so the shartifacts rule is the one that answers

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def work(self, text, **kw):
        kw.setdefault("profile", "axon-work-computer")
        return check(text, **kw)

    def rule_of(self, text, **kw):
        """The name of the rule that refuses the command on the work profile, else None: the test asserts the rule, not only that something refused."""
        kw.setdefault("profile", "axon-work-computer")
        found = bash_rules.refusal(text, bash_rules.Context(**dict(ctx(**kw)._asdict(), platform="linux")))
        return found[0] if found else None

    def body_file(self, text):
        path = Path(self.tmp) / "body.md"
        path.write_text(text)
        return str(path)

    def test_shartifacts_work_refuses(self):
        body = self.body_file("notes\nsee %s\n" % self.LINK)
        cases = [
            ("gh pr create --title t --body 'see %s'" % self.LINK, {}),
            ("gh pr edit 5 --title 'notes at shartifacts.internal.cartwmic.com today'", {}),
            ("gh issue comment 5 --body 'see %s'" % self.LINK, self.PRIVATE),
            ("gh issue comment 5 --body 'see HTTPS://SHARTIFACTS.INTERNAL.CARTWMIC.COM/a/1'", self.PRIVATE),  # any letter case
            ("gh issue comment 5 --body-file - <<EOF\nsee %s\nEOF" % self.LINK, self.PRIVATE),  # a heredoc is in the command text
            ("gh pr review 5 --comment --body 'see %s'" % self.LINK, self.PRIVATE),
            ("gh api repos/acme/app/issues/5/comments -f body='see %s'" % self.LINK, {}),
            ("gh api repos/acme/app/issues/5/comments -f body='@alice see %s'" % self.LINK, {}),  # the host in the literal -f text
            ("gh api -X POST repos/acme/app/pulls/5/reviews -f body='see %s'" % self.LINK, {}),
            ("gh api repos/acme/app/pulls/5/comments/9/replies -F body=@%s" % body, {}),
            ("gh api repos/acme/app/issues/5/comments --input %s" % body, {}),
            ("gh api -X PATCH repos/acme/app/issues/comments/12 -f body='see %s'" % self.LINK, {}),  # edits an existing issue comment
            ("gh api -X PATCH repos/acme/app/pulls/comments/7 -f body='see %s'" % self.LINK, {}),  # edits an existing review comment
            ("gh api -X PUT repos/acme/app/pulls/5/reviews/9 -f body='see %s'" % self.LINK, {}),  # edits an existing review
            ("gh api -X POST repos/acme/app/pulls/5/reviews/9/events -f body='see %s'" % self.LINK, {}),  # adds a pending review comment
            ("pr-open --title t --body-file %s" % body, {}),
            ("issue-open --title t --body-file %s" % body, {}),
        ]
        for text, kw in cases:
            with self.subTest(text=text):
                # a PR's title or body is refused by pr_body first (it is not checked); every other case is the shartifacts-link rule's
                expected = "pr_body" if text.startswith(("gh pr create", "gh pr edit")) else "shartifacts_link"
                self.assertEqual(self.rule_of(text, **kw), expected)

    def test_shartifacts_personal_allows(self):
        body = self.body_file("notes\nsee %s\n" % self.LINK)
        cases = [
            ("gh issue comment 5 --body 'see %s'" % self.LINK, self.PRIVATE),  # PRIVATE: the public-comment rule is not what this test checks
            ("gh api repos/acme/app/issues/5/comments -f body='see %s'" % self.LINK, {}),
            ("gh api repos/acme/app/pulls/5/comments/9/replies -F body=@%s" % body, {}),
            ("gh api -X PATCH repos/acme/app/issues/comments/12 -f body='see %s'" % self.LINK, {}),
            ("gh api -X PATCH repos/acme/app/pulls/comments/7 -f body='see %s'" % self.LINK, {}),
            ("gh api -X PUT repos/acme/app/pulls/5/reviews/9 -f body='see %s'" % self.LINK, {}),
            ("gh api -X POST repos/acme/app/pulls/5/reviews/9/events -f body='see %s'" % self.LINK, {}),
            ("pr-open --title t --body-file %s" % body, {}),
            ("issue-open --title t --body-file %s" % body, {}),
        ]
        for text, kw in cases:
            with self.subTest(text=text):
                self.assertIsNone(self.work(text, profile="personal", **kw))

    def test_shartifacts_work_allows_without_host(self):
        body = self.body_file("notes from the sprint review\n")
        cases = [
            ("gh issue comment 5 --body 'see the shartifacts page for the result'", self.PRIVATE),  # the word without the host
            ("gh issue comment 5 --body 'the shartifacts page has it'", self.PRIVATE),
            ("gh api repos/acme/app/issues/5/comments -f body='the hindsight-api.internal.cartwmic.com endpoint answered'", {}),  # another internal host
            ("gh issue comment 5 --body-file %s" % body, self.PRIVATE),
            ("gh api repos/acme/app/issues/5/comments -f body=hi", {}),
            ("gh api repos/acme/app/pulls/5/comments -f body=hi", {}),
            ("gh api repos/acme/app/issues/5/comments -f body='@alice thanks'", {}),  # -f posts the literal text; @alice is a mention, not a file
            ("gh api repos/acme/app/issues/5/comments --raw-field body=@alice", {}),  # -f/--raw-field never reads a file
            ("gh api -X PATCH repos/acme/app/issues/comments/12 -f body='the comment now reads differently'", {}),  # an edit without the host
            ("gh api -X PATCH repos/acme/app/pulls/comments/7 -f body='the comment now reads differently'", {}),
            ("gh api -X PUT repos/acme/app/pulls/5/reviews/9 -f body='the review now reads differently'", {}),
            ("gh api -X POST repos/acme/app/pulls/5/reviews/9/events -f body='the comment now reads differently'", {}),
            ("pr-open --title t --body-file %s" % body, {}),
            ("issue-open --title t --body-file %s" % body, {}),
            ("gh pr list", {}),
        ]
        for text, kw in cases:
            with self.subTest(text=text):
                self.assertIsNone(self.work(text, **kw))

    def test_shartifacts_unreadable_comment_refused(self):
        missing = str(Path(self.tmp) / "missing.md")
        for text in ["gh issue comment 5 --body-file -",
                     "gh issue comment 5 --body-file %s" % missing,
                     "gh pr review 5 --comment --body-file %s" % missing,
                     "gh api repos/acme/app/issues/5/comments --input -",
                     "gh api repos/acme/app/pulls/5/comments -F body=@%s" % missing]:
            with self.subTest(text=text):
                message = self.work(text, **self.PRIVATE)
                self.assertIsNotNone(message)
                self.assertIn("cannot read the text it would post", message)
                self.assertIn("cannot open", message)

    def test_shartifacts_message(self):
        text = "gh issue comment 5 --body 'see %s'" % self.LINK
        message = self.work(text, **self.PRIVATE)
        self.assertEqual(message, bash_rules.SHARTIFACTS_LINK)
        self.assertIn("`shartifacts-link`", message)
        self.assertIn("refused in agent sessions", message)
        self.assertIn("cannot open an internal host", message)
        self.assertIn("Describe the result in words or paste the content", message)
        self.assertNotIn(self.LINK, message)  # the refusal never repeats the body
        found = bash_rules.refusal(text, bash_rules.Context(**dict(ctx(profile="axon-work-computer", **self.PRIVATE)._asdict(), platform="linux")))
        self.assertEqual(found[0], "shartifacts_link")
        self.assertEqual(found[1].log, {"reason": "the internal shartifacts host in pull request or issue text"})
        self.assertNotIn(self.LINK, json.dumps(found[1].log))  # nor the log line

    def test_shartifacts_entry_point(self):
        hooks = Path(self.tmp) / "hooks"
        hooks.mkdir()
        for name in ("refuse_pattern_kill.py", "bash_rules.py", "gh_surface.py"):
            shutil.copy(HOOKS / name, hooks / name)
        command = "gh api repos/acme/app/issues/5/comments -f body='see %s'" % self.LINK
        payload = json.dumps({"tool_name": "Bash", "cwd": str(self.tmp), "tool_input": {"command": command}})
        env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
        (hooks / "profile").write_text("axon-work-computer\n")
        run = _run_hook_proc(hooks / "refuse_pattern_kill.py", input=payload, env=env)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("shartifacts-link", run.stderr)
        (hooks / "profile").write_text("personal\n")
        run = _run_hook_proc(hooks / "refuse_pattern_kill.py", input=payload, env=env)
        self.assertEqual(run.returncode, 0, run.stderr)


# The home-search rule treats `/home` and `/` as above the home directory and `/tmp` as another place, so these tests use a home under /home (the temp folder may be anywhere, and under /tmp it would put /tmp above the home).
HOME_FOR_SEARCH = "/home/home-search-test"


class HomeSearch(unittest.TestCase):
    """A search rooted at the home directory (or above it) is refused whatever the profile and platform; a search under a directory in the home, and the git readers, pass."""
    H = HOME_FOR_SEARCH
    REFUSED = [
        ("find ~ -name x", "find"), ("find ~/ -name x", "find"), ("find ~/* -name x", "find"), ("find $HOME -type f", "find"), ("find ${HOME} -name '*.py'", "find"),
        ("find \"$HOME\" -name x", "find"), ("find %s -name x" % H, "find"), ("find %s/ -name x" % H, "find"), ("find %s/. -name x" % H, "find"),
        ("find /home -name x", "find"), ("find / -name x", "find"), ("find ~ ~/git -name x", "find"), ("find ~/git ~ -name x", "find"), ("find -L ~ -name x", "find"),
        ("find ~", "find"), ("bfs ~ -name x", "bfs"), ("bfs -L ~ -type f", "bfs"), ("find / -name x -maxdepth 4", "find"),
        ("fd x ~", "fd"), ("fd -e py . ~", "fd"), ("fd x $HOME", "fd"), ("fd x ~/git ~", "fd"), ("fd --search-path ~ x", "fd"), ("fd --base-directory ~ x", "fd"), ("fdfind x ~", "fdfind"),
        ("fd x %s" % H, "fd"), ("fd x /home", "fd"),
        ("rg foo ~", "rg"), ("rg foo ~/", "rg"), ("rg -e foo ~", "rg"), ("rg -t py foo $HOME", "rg"), ("rg --files ~", "rg"), ("rg -g '*.py' foo %s" % H, "rg"),
        ("rg foo ~/git ~", "rg"), ("rg -e foo -e bar /home", "rg"), ("rg -j4 foo ~", "rg"),
        ("timeout 60 find ~ -name x", "find"), ("run-and-wake -- find ~ -name x", "find"), ("sh -c 'find ~ -name x'", "find"), ("cd /work && find ~ -name x", "find"),
        ("echo hi; rg foo ~ | head", "rg"), ("x=$(find ~ -name x)", "find"), ("sudo find ~ -name x", "find"), ("nohup rg foo ~ &", "rg"),
    ]
    IN_HOME = [  # no root: they search the directory they run in, which is the home directory
        ("find . -name x", "find"), ("find -name x", "find"), ("find", "find"), ("fd x", "fd"), ("fd", "fd"), ("rg foo", "rg"), ("rg -n foo .", "rg"), ("fd x .", "fd"), ("rg --files", "rg"),
    ]
    ALLOWED = [
        "find ~/git/repo -name x", "find ~/.cache -name x", "find %s/git -maxdepth 1 -name x" % H, "find . -name x", "find src tests -name x", "find /tmp -name x", "find /home/other -name x",
        "find /home/other/work -name x", "find ~/git ~/tmp-home -name x", "find ~/git -name x -newer ~", "find . -path ~ -prune", "bfs ~/git/repo -name x", "bfs . -name x",
        "fd x ~/git/repo", "fd x src", "fd x", "fd -e py . ~/git/repo", "fdfind x ~/git/repo", "rg foo src", "rg foo", "rg -e foo ~/git/repo", "rg --files ~/git/repo", "rg foo ~/git/repo/src ~/.cache/x",
        "rg -t py foo $HOME/git/repo", "rg -j4 foo ~/git/coordinator", "rg ~ notes.md", "rg '~' src", "rg foo -g '~'",
        "git ls-files", "git grep foo", "git -C ~/git/repo ls-files", "ls ~", "du -sh ~", "grep -rn foo ~/git/repo", "echo find ~", "echo 'rg foo ~'", "git commit -m 'find ~ -name x'", "cat ~/notes.md",
        "kgate -- find ~ -name x", "run-and-wake -- kgate -- rg foo ~", "ssh host find ~ -name x", "cd ~/git/repo && find . -name x", "cd ~/git/repo && rg foo",
    ]

    def ctx(self, **kw):
        return ctx(env={"HOME": self.H}, **kw)

    def test_refused_with_the_repository_route_named(self):
        for text, name in self.REFUSED:
            with self.subTest(text=text):
                found = bash_rules.refusal(text, self.ctx(cwd="/work"))
                self.assertEqual((found or ("", "", ""))[::2], ("home_search", name))
                self.assertIn("`%s over the home directory` is refused in agent sessions" % name, found[1])
                self.assertIn("git ls-files", found[1])

    def test_a_search_with_no_root_in_the_home_directory_is_refused_and_elsewhere_passes(self):
        for text, name in self.IN_HOME:
            with self.subTest(text=text):
                self.assertEqual(bash_rules.refusal(text, self.ctx(cwd=self.H))[::2], ("home_search", name))
                self.assertEqual(bash_rules.refusal(text, self.ctx(cwd=self.H + "/"))[::2], ("home_search", name))
                self.assertIsNone(bash_rules.refusal(text, self.ctx(cwd=self.H + "/git/repo")))
                self.assertIsNone(bash_rules.refusal(text, self.ctx(cwd="/work")))
                self.assertEqual(bash_rules.refusal("cd ~ && " + text, self.ctx(cwd="/work"))[::2], ("home_search", name))
                self.assertIsNone(bash_rules.refusal("cd ~/git/repo && " + text, self.ctx(cwd=self.H)))

    FED_BY_A_PIPE = [  # rg with no path reads its input when that is a pipe, so in the home directory it walks nothing
        "ps aux | rg foo", "git log | rg foo", "echo x | rg foo", "cat x | rg -n foo", "git log | rg -e foo | head", "sh -c 'ps aux | rg foo'", "ls | timeout 5 rg foo",
    ]
    STILL_REFUSED_FED = [  # the first command of a pipeline reads no pipe, `rg --files` and find and fd never read their input, and a root is a root
        ("rg foo | head", "rg"), ("rg foo && ps aux | rg bar", "rg"), ("ls | rg --files", "rg"), ("ls | xargs rg --files", "rg"), ("ls | xargs rg foo", "rg"), ("ls | xargs -n1 rg foo", "rg"), ("true | xargs rg foo", "rg"), ("git ls-files | xargs rg foo", "rg"), ("rg -l foo repo | xargs rg foo", "rg"), ("ls | find . -name x", "find"), ("ls | xargs find -name x", "find"),
        ("ls | fd x", "fd"), ("ps aux | rg foo ~", "rg"), ("ls | xargs rg foo ~", "rg"), ("ls | rg foo /home", "rg"),
    ]

    def test_rg_fed_by_a_pipe_passes_in_the_home_directory(self):
        for text in self.FED_BY_A_PIPE:
            with self.subTest(text=text):
                self.assertIsNone(bash_rules.refusal(text, self.ctx(cwd=self.H)))

    def test_the_first_command_of_a_pipeline_xargs_and_the_searchers_that_ignore_input_are_still_refused_in_the_home_directory(self):
        for text, name in self.STILL_REFUSED_FED:
            with self.subTest(text=text):
                self.assertEqual((bash_rules.refusal(text, self.ctx(cwd=self.H)) or ("", "", ""))[::2], ("home_search", name))

    FILES = {H + "/list", H + "/x"}
    DIRS = {H + "/sub", H + "/proj", H + "/src"}

    def home_ctx(self, cwd=None):
        """A context in the home directory where `list` and `x` are files (a `< file` proves input only when the file is there) and `sub`, `proj` and `src` are directories."""
        extra = {}
        if "is_file" in bash_rules.Context._fields:
            extra["is_file"] = lambda path: path in self.FILES
        if "is_dir" in bash_rules.Context._fields:
            extra["is_dir"] = lambda path: path in self.DIRS
        return bash_rules.Context(**dict(self.ctx(cwd=cwd or self.H)._asdict(), **extra))

    def verdict(self, text, cwd=None):
        found = bash_rules.refusal(text, self.home_ctx(cwd))
        return found[0] if found else None

    FAILS_CLOSED = [  # the 3c696f94 holes: a redirect word taken for a root, a stdin that proves nothing, a data runner, a root the rule cannot read. Each walks the home from the home directory.
        "xargs rg foo < list", "rg foo 2>/dev/null", "rg foo 2>&1", "rg foo > out.txt", "rg foo >> out.txt", "rg foo &> out.txt", "rg foo >| out.txt", "rg foo 3> out.txt", "fd x 2>/dev/null",
        "ps | { rg foo; } </dev/null", "ps | (rg foo) </dev/null", "ps | rg foo </dev/null", "rg foo </dev/null", "rg foo <&-", "rg foo < nothing", "rg foo < sub", "rg foo < $F", "{ rg foo; } < nothing",
        "( rg foo ) < nothing", "exec < list; rg foo", "for i in 1 2; do rg foo; done < list", "while read l; do rg foo; done < list",
        "cd $X && rg foo", "echo ~ | xargs rg foo", "busybox xargs rg foo", "env xargs rg foo", "command xargs rg foo", "nice xargs rg foo", "sudo xargs rg foo", "ls | parallel rg foo",
        "git ls-files | xargs rg foo", "xargs rg foo", "rg foo $X", "rg foo \"$(echo ~)\"", "rg foo ~/*/", "rg foo ~/*", "rg --type-add x:y foo", "rg --no-such-flag foo sub",
        "sh -c 'rg foo &> out.txt < list'", "ps | timeout 5 </dev/null rg foo", "timeout 5 2>/dev/null rg foo", "&> out.txt </dev/null rg foo",
        "xargs >| out.txt < list rg foo", "find sub -exec rg foo \\;", "fd x -x echo", "cd; rg foo", "popd; rg foo", "env -C ~ rg foo", "sudo -D ~ rg foo",
        "ps | sh -c 'rg foo'", "ps | { rg foo; } </dev/null | head", "ps | { true; rg foo; }", "ps | (true; rg foo)", "ps | for i in 1; do rg foo; done",
        # round 5: a cd that is not in the search's own command list, or is after a `!`, a `||`, a pipe or a function body, is a maybe
        "{ cd sub; }; rg foo", "if c; then cd sub; fi; rg foo", "if c; then cd sub; else rg foo; fi", "case x in a) cd sub;; b) rg foo;; esac", "if cd sub; then rg foo; fi", "while cd sub; do rg foo; done",
        "true || { cd sub; }; rg foo", "(cd sub && rg foo); rg foo", "{ cd sub; rg foo; } | cat; rg foo", "{ cd sub; rg foo; }; rg foo", "f() { cd sub; }; rg foo", "function f { cd sub; }; rg foo", "f() ( cd sub ); rg foo", "f() { cd sub; }; f; rg foo",
        "case x in y) cd sub;; esac; rg foo", "case x in x) cd sub;; esac; rg foo", "case $x in a|b) cd sub;; *) true;; esac; rg foo", "if true; then cd sub; fi; rg foo", "if false; then true; else cd sub; fi; rg foo",
        "if false; then true; elif true; then cd sub; fi; rg foo", "while false; do cd sub; done; rg foo", "until true; do cd sub; done; rg foo", "for i in 1; do cd sub; done; rg foo", "! cd sub; rg foo",
        "cd $X; cd ~; rg foo", "cd - && cd $HOME && rg foo", "cd $X; cd ${HOME}; rg foo", "cd sub; cd ~; rg foo", "env -C ~ rg foo",
        # round 4: a cd that never reaches the search leaves it in the home directory
        "(cd sub && true); rg foo", "(cd sub); rg foo", "cd sub & rg foo", "cd sub | true; rg foo", "cd nosuchdir; rg foo", "true && cd sub; rg foo", "true || cd sub; rg foo", "cd nosuchdir || true; rg foo",
        "cd -; rg foo", "popd; rg foo", "cd $X; rg foo", "source env; rg foo", ". ./env; rg foo", "cd ~; rg foo", "cd sub; cd ..; rg foo", "cd sub && cd ..; rg foo", "{ cd sub; } & rg foo", "cd nosuchdir && true; rg foo",
        # round 4: a program that is not a wrapper of the rules either gives rg a terminal or holds the search
        "ps | script -qc \"rg foo\" /dev/null", "ps | script -q /dev/null rg foo", "ps | unbuffer rg foo", "ps | sudo rg foo", "ps | doas rg foo",
        "strace -f rg foo", "flock f rg foo", "taskset -c 0 rg foo", "chrt 0 rg foo", "firejail rg foo", "uv run rg foo", "npx rg foo", "systemd-run --user rg foo", "direnv exec . rg foo", "tmux new -d \"rg foo\"",
        "tmux new -d -c sub \"rg foo\"", "ssh-agent rg foo", "setsid rg foo", "unshare -m rg foo", "ltrace rg foo", "script -qc \"rg foo\" /dev/null", "rg foo sub/{..,x}", "rg foo {src,..}", "rg foo .*",
    ]
    ALLOWED_FROM_HOME = [  # each walks nothing: it names a root under the home, or it reads its input (a pipe it is a direct member of, a file that is there, a here-string, a heredoc, `-`)
        "rg foo sub", "rg foo ./sub 2>/dev/null", "rg foo sub 2>&1", "rg foo sub > out.txt", "rg --type-add x:y foo sub", "rg foo -", "rg foo - 2>&1", "ps | rg foo", "ps | rg foo 2>/dev/null",
        "ps | rg foo > out.txt", "ps | rg foo &> out.txt", "ps | timeout 5 rg foo", "ps | env rg foo", "ps | command rg foo", "ps | nice -n 5 rg foo", "rg foo < list", "rg foo 2>/dev/null < list", "0< list rg foo",
        "rg foo <<< x", "rg foo <<< x 2>&1", "rg foo << EOF\nx\nEOF", "sh -c 'ps | rg foo'", "rg foo sub &> out.txt < list", "ps | env -C ~ rg foo", "rg foo sub | head", "fd x sub", "fd x sub -x echo", "fd x --search-path sub", "find sub -name x", "find sub -exec rg foo {} \\;", "find sub -exec rg foo {} +",
        "cd sub && rg foo", "cd ~/git/repo && rg foo", "env -C sub rg foo", "sudo -D sub rg foo", "rg --version", "rg --help", "rg --type-list", "fd --version",
        "ps | rg foo | head", "ps | cat | rg foo", "true && ps | rg foo",
        # round 4: a group of one search reads the pipe it is a member of, and a file the group is given
        "ps | { rg foo; }", "ps | (rg foo)", "ps | { rg foo; } | head", "{ rg foo; } < list", "( rg foo ) < list", "ps | { rg foo; } < list",
        "ps | exec rg foo", "ps | ionice -c3 rg foo", "ps | time rg foo", "ps | stdbuf -oL rg foo", "ps | nohup rg foo", "ps | builtin rg foo", "ps | env -i rg foo",
        # round 4: a cd that surely applies, to a directory that is there
        "cd sub; rg foo", "cd sub && true; rg foo", "cd proj; rg foo", "cd sub; rg foo src", "cd sub || true; rg foo", "cd sub && cd ..; rg foo sub",
        # round 7: a cd surely applies to a search in the same command list (the same subshell, group, body or arm), before it, joined by `;`, a newline or `&&`
        "(cd sub && rg foo)", "(cd sub; rg foo)", "{ cd sub; rg foo; }", "if true; then cd sub; rg foo; fi", "for d in a; do cd sub; rg foo; done", "case x in x) cd sub; rg foo;; esac",
        "if c; then true; else cd sub; rg foo; fi", "while c; do cd sub; rg foo; done", "cd sub; if c; then rg foo; fi", "cd sub; (rg foo)", "cd sub && { rg foo; }", "true || { cd sub; rg foo; }",
        "f() { true; }; (cd sub; rg foo)",
        # round 4: a program the rules do not know, with no search in it or a search that stays below the home
        "man rg", "echo rg foo", "printf '%s' 'rg foo'", "which rg", "type rg", "brew install fd", "ssh host rg foo", "ssh host 'rg foo'", "kubectl exec pod -- rg foo",
        "tmux new -d \"rg foo sub\"", "uv run rg foo sub", "strace -f rg foo sub", "npx rg foo src", "rg foo {src,lib}", "rg foo sub/x/{a,b}",
    ]

    def test_the_holes_of_round_3_fail_closed_in_the_home_directory(self):
        for text in self.FAILS_CLOSED:
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text), "home_search")

    def test_what_walks_nothing_still_passes_in_the_home_directory(self):
        for text in self.ALLOWED_FROM_HOME:
            with self.subTest(text=text):
                self.assertIsNone(self.verdict(text))

    def test_below_the_home_directory_none_of_them_is_refused_except_a_root_above_it(self):
        moves_home = ("cd;", "popd", "-C ~", "-D ~", "cd ~", "cd $HOME", "cd ${HOME}", "cd sub; cd ..", "cd sub && cd ..")  # these put the command in the home directory itself
        for text in self.FAILS_CLOSED + self.ALLOWED_FROM_HOME:
            if any(mark in text for mark in moves_home):
                continue
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text, cwd=self.H + "/git/repo"), "home_search" if text == "rg foo ~/*/" or text == "rg foo ~/*" else None)

    def test_a_root_that_can_yield_dot_dot_walks_what_is_above_the_directory_it_runs_in(self):
        """`rg foo {src,..}` and `rg foo .*` from `~/proj` walk the home directory; `rg foo sub/{..,x}` from the home does."""
        proj = self.H + "/proj"
        for text in ("rg foo {src,..}", "rg foo {..,src}", "rg foo ../*", "rg foo .."):
            with self.subTest(text=text, cwd="proj"):
                self.assertEqual(self.verdict(text, cwd=proj), "home_search")
        for text in ("rg foo sub/{..,x}", "rg foo {src,..}", "rg foo .*"):
            with self.subTest(text=text, cwd="home"):
                self.assertEqual(self.verdict(text), "home_search")
        for text in ("rg foo sub/{..,x}", "rg foo {src,lib}", "rg foo .*", "rg foo .*rc", "rg foo ./sub", "rg foo {a,b}/{c,d}"):  # a glob never matches `..` in zsh and bash 5.2
            with self.subTest(text=text, cwd="proj"):
                self.assertIsNone(self.verdict(text, cwd=proj))

    PROJECT_COMMANDS = [  # what an agent runs in a project every day: none is refused there
        "git ls-files | xargs rg x", "rg x \"$REPO/src\"", "for f in *.py; do rg x \"$f\"; done", "rg x $(git ls-files)", "cd \"$(git rev-parse --show-toplevel)\" && rg x", "find . -exec rg x {} +",
        "rg x", "ls | xargs rg x", "cd src && rg x", "f() { cd src; }; rg x", "case $x in a) cd src;; esac; rg x", "if true; then cd src; fi; rg x", "cd - && rg x", "cd $X; rg x", "popd; rg x",
        "ps | script -qc 'rg x' /dev/null", "strace rg x", "uv run rg x", "rg x .*", "rg x ../y",
    ]

    def test_ordinary_project_commands_are_not_refused_inside_a_project(self):
        for text in self.PROJECT_COMMANDS:
            with self.subTest(text=text):
                self.assertIsNone(self.verdict(text, cwd=self.H + "/proj/deep"))

    def test_a_cd_after_a_directory_it_cannot_know_still_reaches_the_home(self):
        """`cd $X; cd ~` and `cd - && cd $HOME` land in the home whatever came before: ~, $HOME and ${HOME} need no base."""
        for text in ("cd $X; cd ~; rg foo", "cd - && cd $HOME && rg foo", "cd $X; cd ${HOME}; rg foo", "popd; cd ~; rg foo"):
            for cwd in (self.H + "/proj", self.H):
                with self.subTest(text=text, cwd=cwd):
                    self.assertEqual(self.verdict(text, cwd=cwd), "home_search")

    def test_a_function_body_a_case_arm_and_a_branch_never_move_the_directory_for_sure(self):
        for text, want in [("f() { cd sub; }; rg foo", "home_search"), ("f() { cd sub; }; rg foo sub", None), ("case x in y) cd sub;; esac; rg foo", "home_search"), ("case x in y) cd sub;; esac; rg foo sub", None),
                           ("f() { rg foo; }", "home_search"), ("cd sub; f() { cd ..; }; rg foo", None), ("cd sub; f() { cd ..; }; f; rg foo", "home_search")]:
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text), want)

    SAME_LIST = ["(cd sub && rg foo)", "{ cd sub; rg foo; }", "if true; then cd sub; rg foo; fi", "for d in a; do cd sub; rg foo; done", "case x in x) cd sub; rg foo;; esac"]
    OTHER_LIST = ["(cd sub); rg foo", "if c; then cd sub; fi; rg foo", "case x in y) cd sub;; esac; rg foo"]

    def test_a_cd_applies_to_a_search_in_the_same_command_list(self):
        """The search is in the same subshell, group, body or arm as the cd, after it, joined by `;` or `&&`: it runs in `sub`, so it passes from the home."""
        for text in self.SAME_LIST:
            with self.subTest(text=text):
                self.assertIsNone(self.verdict(text))

    def test_a_cd_in_a_list_the_search_is_not_in_leaves_it_in_either_place(self):
        for text in self.OTHER_LIST + ["{ cd sub; }; rg foo", "if c; then cd sub; else rg foo; fi", "case x in a) cd sub;; b) rg foo;; esac", "for d in a; do cd sub; done; rg foo",
                                       "(cd sub && rg foo); rg foo", "{ cd sub; rg foo; } | cat; rg foo", "if cd sub; then rg foo; fi", "true || cd sub; rg foo", "! cd sub; rg foo", "cd sub || rg foo"]:
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text), "home_search")

    def test_a_cd_moves_the_directory_only_when_it_surely_applies(self):
        """The directory a search runs in is the one a cd leaves only when that cd runs on every path to the search and the directory is there."""
        for text, want in [("cd sub; rg foo", None), ("cd sub && rg foo", None), ("cd nosuchdir; rg foo", "home_search"), ("cd nosuchdir && rg foo", None), ("(cd sub && true); rg foo", "home_search"),
                           ("cd sub & rg foo", "home_search"), ("cd sub | true; rg foo", "home_search"), ("cd sub; cd ..; rg foo", "home_search"), ("cd ..; rg foo", "home_search")]:
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text), want)
        for text in ("cd sub; rg foo", "cd nosuchdir; rg foo", "(cd sub && true); rg foo", "cd -; rg foo", "cd $X; rg foo"):
            with self.subTest(text=text, cwd="proj"):
                self.assertIsNone(self.verdict(text, cwd=self.H + "/proj"))  # nothing in the places it can run in is at or above the home

    def test_the_wrappers_that_hand_on_the_pipe_are_a_table_and_every_other_program_loses_the_proof(self):
        self.assertEqual(set(bash_rules.STDIN_PASSES), {"env", "command", "exec", "builtin", "nice", "ionice", "time", "timeout", "stdbuf", "nohup"})
        for name in sorted(set(bash_rules.WRAPPERS) - set(bash_rules.STDIN_PASSES) - {"run-and-wake", "kgate", "heavy-gate", "script"}):  # `script FILE CMD` names a file first: its search forms are in the lists
            with self.subTest(wrapper=name):
                self.assertEqual(self.verdict("ps | %s rg foo" % name), "home_search")

    def test_a_search_inside_a_program_the_rules_do_not_know_is_read_as_that_search(self):
        for text in ("strace -f rg foo", "uv run rg foo", "tmux new -d \"rg foo\"", "unknownprog --opt \"cd x; rg foo\"", "unknownprog /usr/bin/rg foo"):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(text), "home_search")
                self.assertIsNone(self.verdict(text, cwd=self.H + "/git/repo"))
        self.assertIsNone(self.verdict("unknownprog --opt \"cd sub; rg foo\""))  # the search runs in sub
        self.assertEqual(self.verdict("systemd-run -p WorkingDirectory=~ rg foo sub"), None)  # the root is below the home whatever the directory
        self.assertEqual(self.verdict("tmux new -d -c sub \"rg foo\""), "home_search")  # the program sets its own directory, which is not known: from the home that is the home
        self.assertIsNone(self.verdict("tmux new -d -c sub \"rg foo\"", cwd=self.H + "/git/repo"))

    def test_a_redirect_word_is_never_a_root(self):
        """`rg foo 2>/dev/null` once read `2>/dev/null` as the root (so it passed); `rg foo ~ 2>&1` must still see its root."""
        self.assertEqual(self.verdict("rg foo ~ 2>&1", cwd="/work"), "home_search")
        self.assertEqual(self.verdict("rg foo ~ > out.txt", cwd="/work"), "home_search")
        self.assertEqual(self.verdict("find ~ -name x 2>/dev/null", cwd="/work"), "home_search")
        self.assertIsNone(self.verdict("rg foo src 2>/dev/null", cwd="/work"))

    def test_stripping_redirects_reads_the_stdin_the_search_gets(self):
        strip = bash_rules._strip_redirects
        self.assertEqual(strip(["rg", "foo", "2>/dev/null"])[:3], (["rg", "foo"], None, ["/dev/null"]))
        self.assertEqual(strip(["rg", "foo", "<", "list"])[1], ("file", "list"))
        self.assertEqual(strip(["rg", "foo", "<list", ">", "out"])[:3], (["rg", "foo"], ("file", "list"), ["list", "out"]))
        self.assertEqual(strip(["rg", "foo", "<<<", "x"])[1], ("data",))
        self.assertEqual(strip(["rg", "foo", "<<"])[1], ("data",))
        self.assertEqual(strip(["rg", "foo", "<", "<(...)"])[1], ("data",))
        self.assertEqual(strip(["rg", "foo", "<&-"])[1], ("other",))
        self.assertEqual(strip(["rg", "foo", "0>", "f"])[1], ("other",))
        self.assertEqual(strip(["rg", "foo", "3<", "f"])[1], None)        # another descriptor
        self.assertEqual(strip(["rg", "foo", "&>", "o", "<", "list"])[1], ("other",))  # sh reads `&>` as `&` then `>`: the `<` is a command of its own
        self.assertEqual(strip(["rg", "foo", "<", "a", "<", "b"])[1], ("file", "b"))  # the last one wins

    def test_scan_reads_gt_pipe_and_here_strings_as_redirects(self):
        for text, first in [("rg foo >| out.txt < list", ["rg", "foo", ">|", "out.txt", "<", "list"]), ("rg foo <<< x", ["rg", "foo", "<<<", "x"]), ("rg foo 2<<< x", ["rg", "foo", "2<<<", "x"])]:
            with self.subTest(text=text):
                self.assertEqual(refuse_pattern_kill.Scan(text).commands[0], first)

    def test_a_leading_redirect_takes_its_target_and_never_the_command_word(self):
        command_words = refuse_pattern_kill._command_words
        self.assertEqual(command_words(refuse_pattern_kill.Scan("< list rg foo").commands[0]), ["rg", "foo"])
        self.assertEqual(command_words(refuse_pattern_kill.Scan("2>/dev/null rg foo").commands[0]), ["rg", "foo"])
        self.assertEqual(command_words(refuse_pattern_kill.Scan(">| out rg foo").commands[0]), ["rg", "foo"])
        self.assertEqual(refuse_pattern_kill.find_refused("> out pkill x"), "pkill")

    def test_a_find_or_fd_exec_ends_at_its_terminator_and_a_placeholder_stands_for_the_root(self):
        self.assertEqual(bash_rules._exec_words("find", ["sub", "-exec", "rg", "foo", "{}", ";", "-print"], 1), ["rg", "foo", "sub"])
        self.assertEqual(bash_rules._exec_words("find", ["sub", "-exec", "rg", "foo", "{}", "+"], 1), ["rg", "foo", "sub"])
        self.assertEqual(bash_rules._exec_words("find", ["-exec", "rg", "foo", "{}", ";"], 0), ["rg", "foo", "."])
        self.assertEqual(bash_rules._exec_words("fd", ["x", "sub", "-x", "rg", "foo", "{/}"], 2), ["rg", "foo", "sub"])

    def test_an_error_inside_the_rule_refuses_in_the_home_directory_and_passes_elsewhere(self):
        with mock.patch.object(bash_rules, "_search_read", side_effect=ZeroDivisionError):
            self.assertEqual(self.verdict("rg foo sub"), "home_search")
            self.assertIsNone(self.verdict("rg foo sub", cwd=self.H + "/git/repo"))

    def test_allowed(self):
        for text in self.ALLOWED:
            with self.subTest(text=text):
                self.assertIsNone(bash_rules.refusal(text, self.ctx(cwd="/work")))

    def test_every_profile_and_platform_refuses_it(self):
        for profile in ("personal", "axon-work-computer", None):
            for platform in ("linux", "darwin"):
                with self.subTest(profile=profile, platform=platform):
                    self.assertIn("over the home directory", check("find ~ -name x", platform=platform, profile=profile, env={"HOME": self.H}) or "")

    def test_the_log_names_the_command_not_the_typed_path(self):
        found = bash_rules.refusal("rg secret-pattern %s" % self.H, self.ctx(cwd="/work"))
        self.assertEqual(found[2], "rg")

    def tool(self, name, params, cwd="/work"):
        return bash_rules.search_tool_refusal(name, params, self.ctx(cwd=cwd))

    def test_the_glob_and_grep_tools_are_refused_over_the_home_directory(self):
        for name in ("Glob", "Grep"):
            for params, cwd in [({"pattern": "x", "path": self.H}, "/work"), ({"pattern": "x", "path": self.H + "/"}, "/work"), ({"pattern": "x", "path": "/home"}, "/work"),
                                ({"pattern": "x", "path": "/"}, "/work"), ({"pattern": "x", "path": "~"}, "/work"), ({"pattern": "x"}, self.H), ({"pattern": "x", "path": ""}, self.H),
                                ({"pattern": "x", "path": self.H + "/."}, "/work")]:
                with self.subTest(tool=name, params=params, cwd=cwd):
                    found = self.tool(name, params, cwd)
                    self.assertIn("`%s over the home directory` is refused in agent sessions" % name, found or "")
                    self.assertEqual(found.matched, name)

    def test_a_glob_pattern_that_starts_in_the_home_directory_is_refused(self):
        for pattern in (self.H + "/**/x.py", self.H + "/*.md", "~/**/x.py", "$HOME/**/x.py", "${HOME}/*.md", "/home/**/x.py", "/**/x.py", "/*/x.py"):
            with self.subTest(pattern=pattern):
                self.assertIsNotNone(self.tool("Glob", {"pattern": pattern}))
        self.assertIsNone(self.tool("Grep", {"pattern": self.H + "/**/x"}))   # a Grep pattern is a regex, not a place

    def test_a_glob_that_walks_to_the_home_by_its_pattern_or_its_path_is_refused_from_a_project(self):
        proj = self.H + "/proj"
        for params in ({"pattern": "../**/*.py"}, {"path": proj, "pattern": "../**/*.py"}, {"path": proj, "pattern": "~/**/*.py"},
                       {"pattern": "~"}, {"pattern": "$HOME"}, {"pattern": "${HOME}"}, {"path": "..", "pattern": "x"}):
            with self.subTest(params=params):
                found = self.tool("Glob", params, proj)
                self.assertIsNotNone(found)
                self.assertEqual(found.matched, "Glob")
        for params in ({"pattern": "~/proj/**/*.py"}, {"pattern": "*.py"}, {"path": proj, "pattern": "**/*.py"}):
            with self.subTest(params=params):
                self.assertIsNone(self.tool("Glob", params, proj))

    def test_the_glob_and_grep_tools_pass_under_a_directory_in_the_home(self):
        for name in ("Glob", "Grep"):
            for params, cwd in [({"pattern": "**/x.py"}, "/work"), ({"pattern": "x", "path": self.H + "/git/repo"}, "/work"), ({"pattern": "x", "path": "~/git/repo"}, "/work"),
                                ({"pattern": "x"}, self.H + "/git/repo"), ({"pattern": "x", "path": "src"}, self.H + "/git/repo"), ({"pattern": "x", "path": "/home/other"}, "/work"),
                                ({"pattern": "x", "path": "src"}, self.H)]:
                with self.subTest(tool=name, params=params, cwd=cwd):
                    self.assertIsNone(self.tool(name, params, cwd))
        for pattern in (self.H + "/git/repo/**/x.py", "~/git/repo/*.md", "${HOME}/git/repo/*.md", "$HOME/git/repo/**/x.py", "/work/**/x.py", "**/x.py", "src/*.py"):
            with self.subTest(pattern=pattern):
                self.assertIsNone(self.tool("Glob", {"pattern": pattern}))


class HomeSearchRealHook(unittest.TestCase):
    """The real hook script, fed a tool call the way Claude Code sends it."""
    HOME = HOME_FOR_SEARCH

    def run_hook(self, payload, log=os.devnull, home=None, real=False):
        env = {**os.environ, "HOME": home or self.HOME, "AGENT_HARNESS_GUARD_LOG": str(log)}
        script = HOOKS / "refuse_pattern_kill.py"
        if real:
            return subprocess.run([sys.executable, str(script)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        return _run_hook_proc(script, input=json.dumps(payload), env=env)

    def test_glob_and_grep_over_the_home_directory_exit_2_and_a_repository_search_exits_0(self):
        for tool, params in [("Glob", {"pattern": "**/*.py"}), ("Grep", {"pattern": "x"}), ("Glob", {"pattern": "x", "path": self.HOME}), ("Grep", {"pattern": "x", "path": "/home"})]:
            with self.subTest(tool=tool, params=params):
                run = self.run_hook({"tool_name": tool, "cwd": self.HOME, "tool_input": params})
                self.assertEqual(run.returncode, 2)
                self.assertIn("over the home directory", run.stderr)
                self.assertIn("git ls-files", run.stderr)
        for tool, params, cwd in [("Glob", {"pattern": "**/*.py"}, self.HOME + "/git/repo"), ("Grep", {"pattern": "x", "path": self.HOME + "/git/repo"}, self.HOME), ("Read", {"file_path": self.HOME}, self.HOME)]:
            with self.subTest(tool=tool, params=params):
                self.assertEqual(self.run_hook({"tool_name": tool, "cwd": cwd, "tool_input": params}).returncode, 0)

    def test_rg_fed_by_a_pipe_exits_0_in_the_home_directory_and_a_bare_rg_exits_2(self):
        for command, want in [("ps aux | rg foo", 0), ("git log | rg foo", 0), ("echo x | rg foo", 0), ("ls | xargs rg foo", 2), ("true | xargs rg foo", 2), ("git ls-files | xargs rg foo", 2), ("rg foo", 2), ("rg foo | head", 2), ("ls | find . -name x", 2)]:
            with self.subTest(command=command):
                self.assertEqual(self.run_hook({"tool_name": "Bash", "cwd": self.HOME, "tool_input": {"command": command}}).returncode, want)

    REAL_HOOK_SHAPES = [  # (command, exit): the hook only reads each command, from the home directory. Exit 2 refuses it, 0 lets it through.
        ("ps aux | rg foo", 0), ("rg foo sub", 0), ("rg foo 2>/dev/null", 2), ("rg foo 2>&1", 2), ("rg foo > out.txt", 2), ("rg foo &> out.txt", 2), ("rg foo sub 2>/dev/null", 0),
        ("ps | rg foo 2>&1", 0), ("ps | rg foo > out.txt", 0), ("xargs rg foo < list", 2), ("ls | xargs rg foo", 2), ("env xargs rg foo", 2), ("ps | { rg foo; } </dev/null", 2), ("rg foo </dev/null", 2),
        ("cd $X && rg foo", 2), ("rg foo ~/*/", 2), ("echo ~ | xargs rg foo", 2),
        # round 4: a cd that never reaches the search, a pipe proof behind a program that gives a terminal, a search inside a program the rules do not know, a root that can be `..`
        ("(cd sub && true); rg foo", 2), ("cd sub & rg foo", 2), ("cd sub | true; rg foo", 2), ("cd nosuchdir-zxq; rg foo", 2), ("cd /tmp; rg foo", 0), ("cd -; rg foo", 2),
        ("ps | script -qc 'rg foo' /dev/null", 2), ("ps | unbuffer rg foo", 2), ("ps | timeout 5 rg foo", 0), ("ps | { rg foo; }", 0), ("ps | (rg foo)", 0),
        ("strace -f rg foo", 2), ("flock f rg foo", 2), ("uv run rg foo", 2), ("npx rg foo", 2), ("tmux new -d 'rg foo'", 2), ("echo rg foo", 0), ("man rg", 0), ("ssh host rg foo", 0),
        ("rg foo sub/{..,x}", 2), ("rg foo {src,..}", 2), ("rg foo .*", 2), ("rg foo {src,lib}", 0),
        # round 5: a function that is only defined, a case arm that does not match, a cd after one it cannot know
        ("f() { cd sub; }; rg foo", 2), ("case x in y) cd sub;; esac; rg foo", 2), ("cd $X; cd ~; rg foo", 2, "proj"), ("cd - && cd $HOME && rg foo", 2, "proj"), ("cd sub; rg foo", 2), ("f() { cd sub; }; rg foo sub", 0),
        ("cd $X; cd ~; rg foo", 2), ("git ls-files | xargs rg x", 2), ("rg foo", 0, "proj"), ("git ls-files | xargs rg x", 0, "proj"), ("for f in *.py; do rg x \"$f\"; done", 0, "proj"), ("cd \"$(git rev-parse --show-toplevel)\" && rg x", 0, "proj"),
        ("find . -exec rg x {} +", 0, "proj"), ("rg x $(git ls-files)", 0, "proj"),
    ]

    def test_the_home_search_shapes_exit_the_way_the_rule_says_through_the_real_hook(self):
        wrong = []
        for command, want, *where in self.REAL_HOOK_SHAPES:
            cwd = self.HOME + "/" + where[0] if where else self.HOME
            got = self.run_hook({"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}).returncode
            if got != want:
                wrong.append("exit %d, wanted %d | %s" % (got, want, command))
        print("home-search real hook: %d shapes fed to the hook script, %d with the wrong exit" % (len(self.REAL_HOOK_SHAPES), len(wrong)), file=sys.stderr)
        self.assertEqual(wrong, [])

    REAL_DIRECTORY_SHAPES = [  # (command, exit, directory below the home it runs in): in a home that holds `sub` and `proj`, so a cd to them is a cd to a directory that is there
        ("f() { cd sub; }; rg foo", 2), ("case x in y) cd sub;; esac; rg foo", 2), ("cd $X; cd ~; rg foo", 2, "proj"), ("cd - && cd $HOME && rg foo", 2, "proj"), ("cd sub; rg foo", 0), ("cd sub && rg foo", 0),
        ("cd sub && true; rg foo", 0), ("(cd sub; rg foo)", 0), ("(cd sub && rg foo)", 0), ("{ cd sub; rg foo; }", 0), ("if true; then cd sub; rg foo; fi", 0), ("for d in a; do cd sub; rg foo; done", 0),
        ("case x in x) cd sub; rg foo;; esac", 0), ("if c; then cd sub; fi; rg foo", 2), ("{ cd sub; }; rg foo", 2), ("if c; then cd sub; else rg foo; fi", 2), ("case x in a) cd sub;; b) rg foo;; esac", 2),
        ("if true; then cd sub; fi; rg foo", 2), ("for i in 1; do cd sub; done; rg foo", 2), ("! cd sub; rg foo", 2),
        ("cd sub & rg foo", 2), ("(cd sub); rg foo", 2), ("cd sub | true; rg foo", 2), ("true && cd sub; rg foo", 2), ("f() { cd sub; }; f; rg foo", 2), ("cd; rg foo", 2), ("cd sub; cd ~; rg foo", 2),
        ("rg foo", 2), ("git ls-files | xargs rg x", 0, "proj"), ("git ls-files | xargs rg x", 2), ("rg x $(git ls-files)", 0, "proj"), ("cd proj; rg foo", 0), ("cd \"$(git rev-parse --show-toplevel)\" && rg x", 0, "proj"),
    ]

    def test_the_cd_shapes_exit_the_way_the_rule_says_in_a_home_with_real_directories(self):
        home = tempfile.mkdtemp(prefix="home-search-real-dirs-", dir=SCRATCH_HOME)
        for name in ("sub", "proj"):
            os.mkdir(os.path.join(home, name))
        wrong = []
        for command, want, *where in self.REAL_DIRECTORY_SHAPES:
            cwd = os.path.join(home, where[0]) if where else home
            got = self.run_hook({"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": command}}, home=home).returncode
            if got != want:
                wrong.append("exit %d, wanted %d | %s%s" % (got, want, command, " (in %s)" % where[0] if where else ""))
        print("home-search real directories: %d cd shapes fed to the hook script in a home that holds sub and proj, %d with the wrong exit" % (len(self.REAL_DIRECTORY_SHAPES), len(wrong)), file=sys.stderr)
        self.assertEqual(wrong, [])

    def test_bash_find_over_the_home_directory_exits_2_and_the_refusal_is_one_log_line(self):
        log = Path(SCRATCH_HOME) / "guard.jsonl"
        log.unlink(missing_ok=True)
        self.assertEqual(self.run_hook({"tool_name": "Bash", "cwd": "/work", "tool_input": {"command": "find ~ -name secret-name"}}, log, real=True).returncode, 2)
        self.assertEqual(self.run_hook({"tool_name": "Glob", "cwd": self.HOME, "tool_input": {"pattern": "secret-name"}}, log, real=True).returncode, 2)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(r["rule"], r["tool"], r["matched"]) for r in records], [("home_search", "Bash", "find"), ("home_search", "Glob", "Glob")])
        self.assertNotIn("secret-name", log.read_text())


if __name__ == "__main__":
    unittest.main()
