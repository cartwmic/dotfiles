import hashlib
import json
import os
import shutil
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import blood_release as release
from blood import expected_source_hashes, _write_deterministic_tar_gz

MAC = "darwin-arm64"
PLATFORMS = ("linux-amd64", "linux-arm64", MAC)
NOTICE = "The job was not acquired by Runner of type hosted even after multiple attempts"


def evidence(build):
    tag = "blood-bins-" + build[:12]
    repo = dict(full_name="cartwmic/dotfiles")
    info = dict(id=42, head_sha=build, run_attempt=1, event="push", name="Blood Release",
                path=".github/workflows/blood-release.yml", head_branch=tag, repository=repo,
                head_repository=repo, status="completed", conclusion="failure")
    jobs = [dict(id=i, run_id=42, run_attempt=1, head_sha=build, name=f"Build ({plat})",
                 status="completed", conclusion="success") for i, plat in enumerate(PLATFORMS, 1)]
    jobs[-1].update(conclusion="cancelled", runner_id=0, runner_name="", steps=[], runner_group_id=0, runner_group_name="", labels=["macos-15"],
                    created_at="2026-12-28T14:45:01Z", completed_at="2026-12-28T15:00:03Z")
    return info, dict(total_count=3, jobs=jobs)


class Release(unittest.TestCase):
    def test_only_never_started_job_on_current_attempt(self):
        mini = release.MiniBuild("a" * 40, 1, 3, Path("mini"))
        info, page = evidence(mini.build)
        linux, _, mac = page["jobs"]
        def check(notices=(NOTICE,)):
            release.require_stalled("42", mini, info, page, [{"message": n} for n in notices])

        check()
        with self.assertRaises(SystemExit):
            check([])
        for obj, key, value in (
            (info, "run_attempt", 2), (info, "event", "pull_request"), (info, "head_sha", "b" * 40),
            (info, "head_repository", {"full_name": "other/dotfiles"}), (info, "head_branch", "main"),
            (page, "total_count", 4), (linux, "conclusion", "failure"), (linux, "run_attempt", 2),
            (mac, "labels", ["linux"]), (mac, "runner_group_id", 1), (mac, "id", 4), (mac, "runner_id", 1), (mac, "runner_name", "Mac"),
            (mac, "steps", [{}]), (mac, "conclusion", "failure"),
            (mac, "completed_at", "2026-12-28T15:00:00Z")
        ):
            with self.subTest(key=key, value=value):
                old, obj[key] = obj[key], value
                with self.assertRaises(SystemExit):
                    check()
                obj[key] = old
        info.update(status="in_progress", conclusion=None)
        mac.update(status="queued", conclusion=None, completed_at=None)
        with self.assertRaises(SystemExit):
            check([])
        with self.assertRaises(SystemExit):
            check()

    def test_exact_repository_owner(self):
        repo = dict(full_name="cartwmic/dotfiles", fork=False, owner=dict(login="cartwmic", id=731))
        self.assertEqual(release.repository_owner(repo), 731)
        for change in (dict(full_name="other/dotfiles"), dict(fork=True), dict(owner=None),
                       dict(owner=dict(login="other", id=731)), dict(owner=dict(login="cartwmic"))):
            with self.assertRaises(SystemExit):
                release.repository_owner(dict(repo, **change))
        for invalid in (False, True, 0, -1, None, "731", 731.0):
            with self.assertRaises(SystemExit):
                release.repository_owner(dict(repo, owner=dict(login="cartwmic", id=invalid)))

    def test_only_latest_owner_pass_for_the_selected_archives(self):
        passed = dict(context="mini/blood-release/42/1/3", creator=dict(id=731),
                      state="success", description="a" * 64)
        release.require_owner_status(731, [passed], passed["context"], "a" * 64)
        for change in (dict(creator=dict(id=1)), dict(state="failure"), dict(description="b" * 64)):
            with self.assertRaises(SystemExit):
                release.require_owner_status(731, [dict(passed, **change), passed], passed["context"], "a" * 64)
        with self.assertRaises(SystemExit):
            release.require_owner_status(731, [passed], "mini/blood-release/42/2/3", "a" * 64)


    def test_text_file_cannot_pass_as_personal_binary(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "archive.tar.gz"
            binary = Path(d) / "binary"
            binary.write_text("not an executable")
            _write_deterministic_tar_gz(file, "pace-check", binary)
            with self.assertRaisesRegex(SystemExit, "executable"):
                release.check_personal_archive("pace-check", file)

    def test_private_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "repo"
            root.mkdir()
            env = dict(os.environ, HOME=tmp, XDG_CONFIG_HOME=str(home / ".config"),
                       GIT_CONFIG_GLOBAL=str(home / ".gitconfig"), PATH=f"{home}/bin:{os.environ['PATH']}")
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, env=env, text=True).strip()
            def commit():
                git("add", ".")
                git("commit", "-qm", "sample")
                return git("rev-parse", "HEAD")
            git("init", "-q")
            (home / ".gitconfig").write_text("[user]\nname = Sample Author\nemail = sample@example.invalid\n")
            pins = root / "scripts/ci-tool-pins.txt"
            pins.parent.mkdir()
            for script in ("blood_release.py", "blood.py"):
                (root / "scripts" / script).write_bytes((ROOT / "scripts" / script).read_bytes())
            for path in release.report_helpers(root).values():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            for name in ("scripts/ci-install-tool.sh", ".github/workflows/blood-release.yml"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("fixture")
            pins.write_text("")
            for name in ("pace-check", "repo-facts", "shx-waiting"):
                pkg = root / "blood" / name
                pkg.mkdir(parents=True)
                (pkg / "package.blood").write_text('Package { entry: "demo.main" }')
            stamps = expected_source_hashes(root)
            expected = root / "dot_local/share/blood/expected.txt"
            expected.parent.mkdir(parents=True)
            expected.write_text("".join(f"{v} {k}\n" for k, v in stamps.items()))
            current = expected.read_text()
            expected.write_text("old pace-check\n")
            build = commit()
            expected.write_text(current)
            tag = "blood-bins-" + build[:12]
            rows = {}
            for plat in PLATFORMS:
                dest = home / ("mini" if plat == MAC else f"hosted/blood-bins-{plat}")
                dest.mkdir(parents=True)
                for name, stamp in stamps.items():
                    file = dest / f"{name}-{stamp[:12]}-{plat}.tar.gz"
                    binary = home / "binary"
                    if plat == MAC:
                        image = bytearray(188)
                        struct.pack_into("<6I", image, 0, 0xfeedfacf, 0x0100000C, 0, 2, 1, 152)
                        struct.pack_into("<II56xI", image, 32, 0x19, 152, 1)
                        struct.pack_into("<16s16s8xQI12xI", image, 104, b"__text", b"__TEXT", 4, 184, 0x80000000)
                        binary.write_bytes(image)
                    else:
                        binary.write_text(name + plat)
                    member = "libexec/repo-facts" if name == "repo-facts" else name
                    _write_deterministic_tar_gz(file, member, binary)
                    digest = hashlib.sha256(file.read_bytes()).hexdigest()
                    rows[name] = rows.get(name, "") + f"{name} {tag} {plat} cartwmic/dotfiles {file.name} {digest} {member}\n"
                    if plat == MAC and name == "pace-check":
                        mac = file
                        description = hashlib.sha256(f"{digest}  {file.name}\n".encode()).hexdigest()
            pins.write_text(rows["pace-check"])
            # A main-only checkout lacks the original head after a squash.
            remote = str(home / "upstream.git")
            git("init", "--bare", "-q", remote)
            git("remote", "add", "origin", remote)
            git("push", "-q", "origin", build + ":refs/heads/main")
            original_head = git("--git-dir", remote, "commit-tree", build + "^{tree}", "-m", "before squash")
            git("--git-dir", remote, "update-ref", "refs/pull/6/head", original_head)
            with self.assertRaises(subprocess.CalledProcessError):
                git("rev-parse", "--verify", "--quiet", original_head + "^{commit}")
            head = commit()
            info, page = evidence(build)
            def save(name, data):
                (home / name).write_text(json.dumps(data))
            save("run", info)
            save("jobs", page)
            save("annotations", [dict(message=NOTICE)])
            save("tag", dict(object=dict(type="commit", sha=build)))
            status = dict(context="mini/blood-release/42/1/3", creator=dict(id=731),
                          state="success", description=description, sha=build)
            review = dict(context="land/reviewed", state="success", creator=dict(id=731))
            save("statuses", [])
            save("review", [review])
            repo = info["repository"]
            owner = dict(login="cartwmic", id=731)
            save("repository", dict(repo, fork=False, owner=owner))
            save("user", owner)
            save("pr", {"merged": True, "user": owner, "merge_commit_sha": build, "base": dict(ref="main", repo=repo),
                        "head": dict(sha=original_head, repo=repo)})
            terms = home / ".config/public-text-check/terms"
            terms.parent.mkdir(parents=True)
            terms.write_text("private")
            harness = home / ".local/share/agent-harness/workflow_clients"
            harness.mkdir(parents=True)
            (harness.parent / "public-text-classes.json").write_text('{"classes":[]}')
            (harness / "land-io.ts").write_text(f'exports.readRecord=()=>({{rounds:[{{head:"{head}"}}]}})')
            (harness / "land-ready.ts").write_text("""
exports.landReady=()=>({
  api: async()=>({head:{sha:process.argv.at(-1),repo:{full_name:"cartwmic/dotfiles"}},
                  base:{ref:"main"},state:"open"}),
  admit:async()=>{},ci:async()=>require("fs").appendFileSync(process.env.HOME+"/ci","ok")
})
""")
            (home / "bin").mkdir()
            (home / ".local/bin").symlink_to(home / "bin")
            def exe(name, body):
                path = home / "bin" / name
                path.write_text("#!/bin/sh\nset -eu\n" + body)
                path.chmod(0o755)
            exe("public-text-check", 'echo "public-text-check: OK checked"')
            exe("mini-worker", """
if test "$1" = check-origin; then test ! -f "$HOME/bad-origin"; exit; fi
test "$1 $2 $3" = "build BUILD HEAD"
test -z "${RELEASE_SENTINEL-}"
test "$MINI_PENDING_ID" = 55
test "$MINI_CONTEXT" = mini/blood-release/42/1/3
test -z "$(ls -A "$4")"
echo called >> "$HOME/calls"
if test -f "$HOME/fail"; then exit 1; fi
(cd "$HOME/mini" && tar cf "$4/archives.tar" ./pace-check-*)
if test -e "$HOME/incomplete"; then exit 0; fi
echo "mini complete $2 $MINI_CONTEXT $MINI_PENDING_ID"
""".replace("BUILD", build).replace("HEAD", head))
            save("posted", [status])
            exe("gh", """
cd "$HOME"
case "$*" in
 "api user") cat user;;
 "api repos/cartwmic/dotfiles") cat repository;;
 "api repos/cartwmic/dotfiles/git/ref/heads/main") echo '{"object":{"type":"commit","sha":"HEAD"}}';;
 "api repos/cartwmic/dotfiles/pulls/6") cat pr;;
 "api repos/cartwmic/dotfiles/commits/ORIGINAL/statuses"*) printf '['; cat review; echo ']';;
 "api repos/cartwmic/dotfiles/statuses/BUILD "*)
    case "$*" in
      *state=pending*) echo pending > started; echo '{"id":55}'; exit 0;;
      *state=error*) echo unavailable > unavailable;;
      *state=success*"context=mini/blood-release/42/1/3"*description=DIGEST*) cp posted statuses;;
      *state=failure*) echo failed > failure;;
      *) exit 2;;
    esac
    echo "{}"
    ;;
 *"run view"*) if test -f hosted-ok; then cat hosted-ok; else echo '{"headSha":"BUILD","headBranch":"TAG","conclusion":"failure","workflowName":"Blood Release","event":"push"}'; fi;;
 *"run download"*) cp -R hosted/. "$7/";;
 *"release create"*) printf '%s\\n' "$@" > uploaded;;
 "api repos/cartwmic/dotfiles/actions/runs/42") cat run;;
 "api repos/cartwmic/dotfiles/actions/runs/42/attempts/1/jobs") cat jobs;;
 "api repos/cartwmic/dotfiles/check-runs/3/annotations") cat annotations;;
 "api repos/cartwmic/dotfiles/git/ref/tags/TAG") cat tag;;
 "api repos/cartwmic/dotfiles/commits/BUILD/statuses"*) printf '['; cat statuses; echo ']';;
 *) echo "$*" >&2; exit 2;;
esac
""".replace("BUILD", build).replace("TAG", tag).replace("HEAD", head).replace("DIGEST", description).replace("ORIGINAL", original_head))
            def cli(*args):
                return subprocess.run([sys.executable, "-IB", "scripts/blood_release.py", *args],
                                      cwd=root, capture_output=True, env=dict(env, RELEASE_SENTINEL="secret-free"),
                                      text=True)
            def publish(private=True):
                return cli("publish-mini", "42", "7", "../verified") if private else cli("publish", "42", "7")
            def prepare():
                return cli("prepare-mini", "42", "6", "../verified", "pace-check")
            uploaded = home / "uploaded"
            self.assertIn("successful Blood Release", publish(False).stderr)
            self.assertFalse(uploaded.exists())
            shutil.copytree(home / "mini", home / "hosted/blood-bins-darwin-arm64")
            save("hosted-ok", dict(headSha=head, headBranch="blood-bins-" + head[:12],
                                   conclusion="success", workflowName="Blood Release", event="push"))
            self.assertIn("No reviewed download rows", publish(False).stderr)
            self.assertFalse(uploaded.exists())
            save("hosted-ok", dict(headSha=build, headBranch=tag, conclusion="success", workflowName="Blood Release", event="push"))
            with self.subTest("hosted retry after an interrupted Mini"):
                save("statuses", [dict(status, state="pending")])
                hosted = publish(False)
                self.assertEqual(hosted.returncode, 0, hosted.stderr)
                self.assertTrue(uploaded.exists())
                uploaded.unlink()
            save("statuses", [dict(status, state="failure")])
            self.assertIn("failed", publish(False).stderr)
            self.assertFalse(uploaded.exists())
            save("statuses", [])
            (home / "hosted/blood-bins-darwin-arm64" / mac.name).write_bytes(b"wrong")
            self.assertIn("exact download rows", publish(False).stderr)
            self.assertFalse(uploaded.exists())
            (home / "ci").unlink()
            (home / "hosted-ok").unlink()
            shutil.rmtree(home / "hosted/blood-bins-darwin-arm64")
            save("review", [])
            self.assertNotEqual(prepare().returncode, 0)
            self.assertFalse((home / "calls").exists())
            save("review", [review])
            save("repository", dict(repo, fork=False, owner=dict(owner, id=732)))
            self.assertIn("review", prepare().stderr)
            save("repository", dict(repo, fork=False, owner=owner))
            save("user", dict(id=732))
            self.assertIn("account", prepare().stderr)
            self.assertFalse((home / "calls").exists())
            save("user", owner)
            save("run", dict(info, status="in_progress", conclusion=None))
            save("jobs", dict(page, jobs=[*page["jobs"][:-1], dict(page["jobs"][-1], status="queued", conclusion=None, completed_at=None)]))
            self.assertNotEqual(prepare().returncode, 0)
            self.assertFalse((home / "started").exists())
            self.assertFalse((home / "calls").exists())
            save("run", info)
            save("jobs", page)
            worker = home / "bin/mini-worker"
            (home / "bad-origin").touch()
            self.assertNotEqual(prepare().returncode, 0)
            self.assertFalse((home / "started").exists())
            (home / "bad-origin").unlink()
            worker.rename(home / "missing")
            self.assertNotEqual(prepare().returncode, 0)
            self.assertFalse((home / "started").exists())
            (home / "missing").rename(worker)
            (home / "incomplete").touch()
            self.assertNotEqual(prepare().returncode, 0)
            self.assertFalse((home / "verified").exists())
            (home / "incomplete").unlink()
            original = mac.read_bytes()
            mac.write_bytes(b"broken archive")
            self.assertNotEqual(prepare().returncode, 0)
            self.assertTrue((home / "unavailable").exists())
            self.assertFalse((home / "verified").exists())
            mac.write_bytes(original)
            (home / "calls").unlink()
            (home / "fail").touch()
            self.assertIn("Mini build failed", prepare().stderr)
            self.assertEqual((home / "failure").read_text(), "failed\n")
            self.assertFalse((home / "verified").exists())
            (home / "fail").unlink()
            prepared = prepare()
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual((home / "calls").read_text(), "called\ncalled\n")
            self.assertEqual([p.name for p in (home / "verified").iterdir()], [mac.name])
            result = publish()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((home / "ci").read_text(), "okok")
            self.assertCountEqual([Path(p).name for p in uploaded.read_text().splitlines() if p.endswith(".tar.gz")],
                                  [row.split()[4] for row in rows["pace-check"].splitlines()])
            uploaded.unlink()
            save("statuses", [status, dict(status, state="failure")])
            self.assertIn("failed", publish().stderr)
            self.assertFalse(uploaded.exists())
            save("statuses", [status])
            for work in ("repo-facts", "shx-waiting"):
                pins.write_text(rows["pace-check"] + rows[work])
                commit()
                self.assertIn("hosted", publish().stderr)
                self.assertFalse(uploaded.exists())
            pins.write_text(rows["pace-check"])
            commit()
            (home / "verified" / mac.name).write_bytes(b"changed")
            self.assertIn("exact download rows", publish().stderr)
            self.assertFalse(uploaded.exists())
            log = home / ".local/state/blood/mini-release.jsonl"
            records = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertEqual(sum(r["outcome"] == "success" for r in records), 2)
            self.assertTrue(any("Mini build failed" in r["outcome"] for r in records))


if __name__ == "__main__":
    unittest.main()
