"""~/.local/user_scripts/update_pi.sh moves Pi to its newest version only when every patch fits it, and otherwise leaves Pi as it was.

Each test drives the real update_pi.sh and the real apply_pi_patches.sh from outside, in a private HOME (its path has a space in it) that holds a small
stand-in for a managed Pi: the release layout, launcher and updater steps of Pi 1.10.0, two patches, and an npm that "downloads" from a folder.
Nothing here waits on time: a test that needs an attempt to stand still has the download stop on a named pipe.

    python3 -m unittest discover -s tests/update-pi -v
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "dot_local/user_scripts"
PACKAGE = "node_modules/@earendil-works/pi-coding-agent"
HELPER = "git/github.com/cartwmic/pi-response-visibility"
NODE = subprocess.run(["node", "-p", "process.execPath"], capture_output=True, text=True).stdout.strip() if shutil.which("node") else ""

LAUNCHER = """#!/bin/sh
agent=${0%/*}/..
exec "$agent/install/releases/$(cat "$agent/install/current-version")/node_modules/.bin/pi" "$@"
"""

# Pi's own steps, in its order and with its words: ask for the newest version, hand over to selfUpdateCommand if there is one, else npm ci in a
# staging folder, rename into releases/, replace current-version by rename, keep the new and the old release.
PI = r"""#!/usr/bin/env node
const fs = require("fs"), path = require("path"), { spawnSync } = require("child_process");
const { T, HOME, PI_CODING_AGENT_DIR } = process.env, args = process.argv.slice(2).join(" ");
const agent = PI_CODING_AGENT_DIR || path.join(HOME, ".pi/agent"), install = path.join(agent, "install");
const own = JSON.parse(fs.readFileSync(path.join(__dirname, "../package.json"), "utf8")).version;
const stop = (why) => { console.error("Error: " + why); process.exit(1); };
if (args.startsWith("update --extension")) {
  const helper = path.join(agent, "git/github.com/cartwmic/pi-response-visibility");
  if (fs.existsSync(helper)) spawnSync("git", ["-C", helper, "pull", "-q", "--ff-only"], { stdio: "inherit" });
  process.exit(0);
}
if (args !== "update --self") { console.log(own); process.exit(0); }
if (fs.existsSync(path.join(T, "offline"))) stop("Could not determine latest pi version: fetch failed");
const newest = fs.readFileSync(path.join(T, "newest/version"), "utf8").trim();
if (newest === own) { console.log(`pi is already up to date (v${own})`); process.exit(0); }
const settings = JSON.parse(fs.readFileSync(path.join(agent, "settings.json"), "utf8")), command = settings.selfUpdateCommand;
const run = (argv, cwd) => {
  console.log(`Updating pi with ${argv.join(" ")}...`);
  const r = spawnSync(argv[0], argv.slice(1), { stdio: "inherit", cwd });
  if (r.status !== 0) stop(`${argv.join(" ")} exited with code ${r.status}`);
};
if (command) { run(command); process.exit(0); }
const stage = path.join(install, "staging/update-1"), current = path.join(install, "current-version");
fs.rmSync(stage, { recursive: true, force: true });
fs.mkdirSync(stage, { recursive: true });
run(["npm", "ci"], stage);
fs.renameSync(stage, path.join(install, "releases", newest));
fs.writeFileSync(current + ".new", newest + "\n");
fs.renameSync(current + ".new", current);
for (const v of fs.readdirSync(path.join(install, "releases"))) if (v !== own && v !== newest) fs.rmSync(path.join(install, "releases", v), { recursive: true });
"""

# $T/on-download runs first, so a test can make the download fail, stand still or change the machine at that moment.
NPM = """#!/bin/sh
case "$1" in
  --version) echo 11.0.0 ;;
  ci) if [ -f "$T/on-download" ]; then . "$T/on-download"; fi; /bin/cp -R "$T/newest/node_modules" node_modules ;;
  *) exit 1 ;;
esac
"""

PATCH = """import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { piCodingAgentRoot } from "../pi-root.mjs";
const target = join(piCodingAgentRoot(), "dist/NAME.js"), text = readFileSync(target, "utf8"), there = text.includes("chezmoi-pi-patch:NAME");
if (process.argv[2] === "--check") process.exit(there ? 0 : 1);
if (!there && !text.includes("anchor")) { console.error("[pi-patch:NAME] ERROR: anchor found 0 times"); process.exit(1); }
if (!there) writeFileSync(target, text + "// chezmoi-pi-patch:NAME\\n");
const receipts = join(homedir(), ".local/state/chezmoi-pi-patches");
mkdirSync(receipts, { recursive: true });
writeFileSync(join(receipts, "NAME.json"), JSON.stringify({ patchName: "NAME", status: "patched", target }));
"""


def executable(path, text):
    path.write_text(text)
    path.chmod(0o755)


def t3_shows(stdout, stderr):
    """The line T3 shows for a failed `pi update --self`: its rules over stderr, then stdout."""
    lines = [line.strip() for line in (stderr + "\n" + stdout).splitlines() if line.strip()]
    for i, line in enumerate(lines):
        if re.match(r"npm error code E", line):
            return next((after for after in lines[i + 1:] if after.startswith("npm error")), line)
    for rule in (r"\bE(?!RROR\b)[A-Z]{2,}: ", r"(?i)error|fail"):
        found = [line for line in lines if re.search(rule, line)]
        if found:
            return found[-1]
    return lines[-1] if lines else ""


@unittest.skipUnless(NODE, "node needed")
class UpdatePi(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="update-pi-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.t)
        self.home = self.t / "my home"
        self.agent = self.home / ".pi/agent"
        self.install = self.agent / "install"
        self.state = self.home / ".local/state"
        self.patches = self.home / ".local/share/pi-patches"
        self.bin = self.t / "bin"
        scripts = self.home / ".local/user_scripts"
        for d in (self.install / "releases", self.agent / "bin", self.state / "pi-patches", self.state / "chezmoi-pi-patches", self.bin, scripts,
                  self.home / ".local/bin"):
            d.mkdir(parents=True)
        for name in ("update_pi.sh", "apply_pi_patches.sh"):
            shutil.copy(SCRIPTS / ("executable_" + name), scripts / name)
        for name in ("alpha", "beta"):
            (self.patches / name).mkdir(parents=True)
            (self.patches / name / "patch.mjs").write_text(PATCH.replace("NAME", name))
        shutil.copy(ROOT / "dot_local/share/pi-patches/pi-root.mjs", self.patches)
        (self.bin / "node").symlink_to(NODE)
        executable(self.bin / "npm", NPM)
        executable(self.agent / "bin/pi", LAUNCHER)
        (self.home / ".local/bin/pi").write_text('#!/bin/sh\nexec "$HOME/.pi/agent/bin/pi" "$@"\n')
        (self.home / ".local/bin/pi").chmod(0o755)
        (self.install / "managed-install.json").write_text('{"kind":"pi-managed-install"}\n')
        (self.install / "current-version").write_text("1.1.0\n")
        (self.agent / "settings.json").write_text("{}\n")
        for version in ("1.0.0", "1.1.0"):
            self.release(self.install / "releases" / version, version, patched=True)
        (self.state / "pi-patches/patched-versions").write_text("1.0.0 alpha beta\n1.1.0 alpha beta\n")
        for name in ("alpha", "beta"):
            (self.state / f"chezmoi-pi-patches/{name}.json").write_text(json.dumps({"status": "patched", "target": str(self.install / f"releases/1.1.0/{PACKAGE}/dist/{name}.js")}))
        self.publish("1.2.0")
        self.env = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"), "T": str(self.t), "PATH": f"{self.bin}:/usr/bin:/bin", "PI_CHEZMOI_PROFILE": "personal",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    # The stand-in machine

    def release(self, folder, version, *, patched=False, beta="anchor"):
        package = folder / PACKAGE
        (package / "dist").mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({"version": version}))
        executable(package / "dist/cli.js", PI)
        for name, text in (("alpha", "anchor"), ("beta", beta)):
            (package / f"dist/{name}.js").write_text(f"// {text}\n" + (f"// chezmoi-pi-patch:{name}\n" if patched else ""))
        (folder / "node_modules/.bin").mkdir()
        (folder / "node_modules/.bin/pi").symlink_to("../@earendil-works/pi-coding-agent/dist/cli.js")

    def publish(self, version, **kind):
        shutil.rmtree(self.t / "newest", ignore_errors=True)
        self.release(self.t / "newest", version, **kind)
        (self.t / "newest/version").write_text(version + "\n")

    def helper(self):
        """The response-visibility checkout, one commit behind its remote. Returns git's answer to "which commit is live"."""
        remote, live = self.t / "helper-remote", self.agent / HELPER
        git = lambda where, *args: subprocess.run(["git", "-C", str(where), *args], env=self.env, check=True, capture_output=True, text=True).stdout.strip()
        remote.mkdir()
        git(remote, "init", "-q")
        git(remote, "commit", "-q", "--allow-empty", "-m", "one")
        live.parent.mkdir(parents=True)
        git(self.t, "clone", "-q", str(remote), str(live))
        git(remote, "commit", "-q", "--allow-empty", "-m", "two")
        return lambda where=live: git(where, "rev-parse", "HEAD")

    def script(self, **env):
        return subprocess.run(["sh", str(self.home / ".local/user_scripts/update_pi.sh")], env={**self.env, **env}, cwd=self.t, capture_output=True, text=True, timeout=60)

    def start(self):
        return subprocess.Popen(["sh", str(self.home / ".local/user_scripts/update_pi.sh")], env=self.env, cwd=self.t, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)

    def pi_update(self):
        """What T3's Update button runs."""
        return subprocess.run([str(self.home / ".local/bin/pi"), "update", "--self"], env=self.env, cwd=self.t, capture_output=True, text=True, timeout=60)

    def use_the_setting(self):
        script = str(self.home / ".local/user_scripts/update_pi.sh")
        (self.agent / "settings.json").write_text(json.dumps({"selfUpdateCommand": ["env", "PI_CHEZMOI_PROFILE=personal", "sh", script]}))

    # What a test looks at

    def current(self):
        return (self.install / "current-version").read_text().strip()

    def releases(self):
        return sorted(p.name for p in (self.install / "releases").iterdir())

    def unpatched(self):
        """The patches that the release named by current-version lacks."""
        dist = self.install / "releases" / self.current() / PACKAGE / "dist"
        return [n for n in ("alpha", "beta") if f"chezmoi-pi-patch:{n}" not in (dist / f"{n}.js").read_text()]

    def machine(self):
        """Every file an attempt that holds Pi back must leave alone, with content and time: all of HOME but the two logs and the lock file."""
        logs = {self.state / "pi-patches/update.log", self.state / "agent-ops/pi-update.jsonl", self.install / "patch-trial.lock"}
        return {str(p.relative_to(self.home)): (p.lstat().st_mtime_ns, os.readlink(p) if p.is_symlink() else p.read_bytes())
                for p in self.home.rglob("*") if (p.is_symlink() or p.is_file()) and p not in logs}

    def attempts(self):
        return [json.loads(line) for line in (self.state / "agent-ops/pi-update.jsonl").read_text().splitlines()]

    def assert_stays(self, code, result, text, *, press=False, before=None, **env):
        """Run one attempt: exit 1, nothing on the machine changed, one readable last line that is also what T3 shows, one line in the attempt log."""
        before = before or self.machine()
        r = self.pi_update() if press else self.script(**env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        after = self.machine()
        self.assertEqual({k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}, set())
        self.assertFalse((self.install / "patch-trial").exists())
        shown = t3_shows(r.stdout, r.stderr)
        self.assertTrue(shown.startswith(code + ": "), shown)
        self.assertIn(text, shown)
        self.assertNotIn("npm error", r.stdout + r.stderr)
        self.assertLess(len(r.stdout + r.stderr), 2500)
        last = self.attempts()[-1]
        self.assertEqual((last["result"], last["code"]), (result, code))
        return r, last

    # Moves

    def test_every_patch_fits_so_pi_moves_with_all_of_them(self):
        live = self.helper()
        was = live()
        self.use_the_setting()
        r = self.pi_update()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.current(), self.unpatched()), ("1.2.0", []))
        self.assertEqual(self.releases(), ["1.1.0", "1.2.0"], "the new and the previous release stay, older ones go")
        self.assertEqual((self.state / "pi-patches/patched-versions").read_text(), "1.1.0 alpha beta\n1.2.0 alpha beta\n")
        for name in ("alpha", "beta"):
            self.assertIn("/.pi/agent/install/releases/1.2.0/", json.loads((self.state / f"chezmoi-pi-patches/{name}.json").read_text())["target"])
        self.assertNotEqual(live(), was)
        self.assertEqual(live(), live(self.t / "helper-remote"), "the live helper is the one that patched the new Pi")
        self.assertEqual(sorted(p.name for p in self.install.iterdir()), ["current-version", "managed-install.json", "patch-trial.lock", "releases"])
        self.assertIn("Pi moved from 1.1.0 to 1.2.0 with every patch applied", r.stdout)
        (attempt,) = self.attempts()
        self.assertEqual({k: attempt[k] for k in ("old", "new", "result", "code", "patches")}, {"old": "1.1.0", "new": "1.2.0", "result": "moved", "code": "", "patches": []})
        self.assertRegex(attempt["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIsInstance(attempt["seconds"], int)

    def test_already_the_newest_changes_nothing(self):
        self.publish("1.1.0")
        before = self.machine()
        r = self.script()
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout)
        self.assertIn("Pi 1.1.0 is already the newest version", r.stdout)
        self.assertEqual(self.machine(), before)
        self.assertEqual(self.attempts()[0]["result"], "current")

    def test_what_a_killed_attempt_left_behind_is_cleared_and_not_used(self):
        # A trial folder, a half-copied release under the new name, and the record's temporary file.
        (self.install / "patch-trial/.pi/agent/install/releases/9.9.9").mkdir(parents=True)
        (self.install / f"releases/1.2.0/{PACKAGE}").mkdir(parents=True)
        (self.state / "pi-patches/patched-versions.new").write_text("1.2.0 al")
        r = self.script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.current(), self.unpatched(), self.releases()), ("1.2.0", [], ["1.1.0", "1.2.0"]))
        self.assertFalse((self.install / "patch-trial").exists())
        self.assertFalse((self.state / "pi-patches/patched-versions.new").exists())

    def test_a_log_that_cannot_be_written_does_not_change_the_result(self):
        (self.state / "agent-ops").write_text("a file where the folder should be")
        (self.state / "pi-patches/update.log").mkdir()
        r = self.script()
        self.assertEqual((r.returncode, self.current(), self.unpatched()), (0, "1.2.0", []), r.stdout + r.stderr)

    # Held

    def test_a_patch_does_not_fit_so_pi_stays_and_t3_shows_which(self):
        live = self.helper()
        self.assertTrue(live())
        self.publish("1.2.0", beta="reworked upstream")
        self.use_the_setting()
        r, attempt = self.assert_stays("EHELD", "held", "Pi stays on 1.1.0. 1.2.0 does not fit these patches: beta.", press=True)
        self.assertEqual((attempt["old"], attempt["new"], attempt["patches"]), ("1.1.0", "1.2.0", ["beta"]))
        self.assertTrue(r.stderr.strip().splitlines()[-1].endswith("exited with code 1"), "Pi adds its own line after ours")
        self.assertIn("anchor found 0 times", (self.state / "pi-patches/update.log").read_text())

    def test_no_patches_to_check_is_held_not_moved(self):
        with self.subTest("an empty folder"):
            for name in ("alpha", "beta"):
                shutil.rmtree(self.patches / name)
            self.assert_stays("ENOPATCHES", "held", "there are no patches")
        with self.subTest("no folder"):
            shutil.rmtree(self.patches)
            self.assert_stays("ENOPATCHES", "held", "there are no patches")

    def test_node_gone_when_the_patches_run_is_held(self):
        (self.bin / "node").unlink()
        executable(self.bin / "node", f'#!/bin/sh\n[ ! -e "$T/node-gone" ] || {{ echo "mise ERROR No version is set for shim: node" >&2; exit 1; }}\nexec "{NODE}" "$@"\n')
        # The stand-in Pi is already running, so it still finishes the download.
        (self.t / "on-download").write_text(': > "$T/node-gone"\n')
        self.assert_stays("EPATCH", "held", "could not be put on Pi 1.2.0")

    def test_a_patch_script_that_says_yes_but_did_nothing_is_held(self):
        script = self.home / ".local/user_scripts/apply_pi_patches.sh"
        script.write_text("exit 0\n")
        self.assert_stays("EPATCH", "held", "could not be put on Pi 1.2.0")
        # Nor does a record of fewer patches than there are.
        script.write_text('mkdir -p "$PI_PATCH_HOME/.local/state/pi-patches"; echo "1.2.0 alpha" > "$PI_PATCH_HOME/.local/state/pi-patches/patched-versions"\n')
        self.assert_stays("EPATCH", "held", "could not be put on Pi 1.2.0")

    # Cannot be done

    def test_no_network(self):
        with self.subTest("pi.dev does not answer"):
            (self.t / "offline").touch()
            self.assert_stays("ENETWORK", "failed", "could not reach pi.dev or npm")
            (self.t / "offline").unlink()
        with self.subTest("npm does not answer"):
            (self.t / "on-download").write_text('echo "npm error code ENOTFOUND" >&2; echo "npm error network request failed" >&2; exit 1\n')
            self.assert_stays("ENETWORK", "failed", "could not reach pi.dev or npm")

    def test_an_interrupted_download(self):
        (self.t / "on-download").write_text('mkdir -p node_modules/half; echo "npm error code EINTEGRITY" >&2; echo "npm error sha512 differs" >&2; exit 1\n')
        self.use_the_setting()
        self.assert_stays("EDOWNLOAD", "failed", "could not be downloaded. Pi stays on 1.1.0.", press=True)
        self.assertIn("npm error sha512 differs", (self.state / "pi-patches/update.log").read_text())

    def test_a_full_disk(self):
        with self.subTest("while npm downloads"):
            (self.t / "on-download").write_text('echo "npm error code ENOSPC" >&2; echo "npm error nospc no space left on device" >&2; exit 1\n')
            self.assert_stays("ENOSPC", "failed", "the disk is full")
        with self.subTest("npm fills it and says nothing"):
            # What a real full disk did: npm "added 122 packages", Pi's updater found the result broken and removed it, so the disk looked free again.
            # The script must therefore see before the download that a second release does not fit.
            (self.t / "on-download").write_text('echo "Error: Managed Pi smoke test returned version ; expected 1.2.0." >&2; exit 1\n')
            (self.install / f"releases/1.1.0/{PACKAGE}/dist/large.js").write_bytes(bytes(4_000_000))
            executable(self.bin / "df", "#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\necho '/dev/small 9000 6000 3000 67% /'\n")
            r, _ = self.assert_stays("ENOSPC", "failed", "the disk is too full: 2 MB free, and a new Pi needs about ")
            self.assertNotIn("downloading", r.stdout)
            (self.bin / "df").unlink()
        with self.subTest("while the trial copy is made"):
            executable(self.bin / "cp", '#!/bin/sh\necho "cp: write error: No space left on device" >&2\nexit 1\n')
            self.assert_stays("ENOSPC", "failed", "the disk is full")

    def test_the_last_step_fails(self):
        # current-version cannot be replaced: the new release and its line in the record go again.
        executable(self.bin / "mv", '#!/bin/sh\nfor to; do :; done\ncase "$to" in */install/current-version) echo "mv: Read-only file system" >&2; exit 1 ;; esac\nexec /bin/mv "$@"\n')
        record = self.state / "pi-patches/patched-versions"
        before = self.machine()
        text = record.read_text()
        r = self.script()
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr.splitlines()[-1], r"^EWRITE: could not put Pi 1\.2\.0 in place\. Pi stays on 1\.1\.0\.")
        self.assertEqual(record.read_text(), text, "a version that is not installed must not stay in the record")
        after = self.machine()
        self.assertEqual({k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}, {".local/state/pi-patches/patched-versions"})

    def test_missing_npm(self):
        # A mise shim is on PATH even when mise has no version to give it.
        executable(self.bin / "npm", '#!/bin/sh\necho "mise ERROR No version is set for shim: npm" >&2\nexit 1\n')
        self.assert_stays("ENOTOOL", "failed", "npm was not found on PATH or does not start. Pi stays on 1.1.0.")

    def test_not_a_managed_install_or_no_profile(self):
        with self.subTest("no profile"):
            self.assert_stays("EPROFILE", "failed", "PI_CHEZMOI_PROFILE", PI_CHEZMOI_PROFILE="")
        with self.subTest("no managed install"):
            (self.install / "managed-install.json").unlink()
            self.assert_stays("ENOTMANAGED", "failed", "not a managed install")
        with self.subTest("no Pi at all"):
            shutil.rmtree(self.agent)
            r = self.script()
            self.assertEqual(r.returncode, 1)
            self.assertTrue(r.stderr.startswith("ENOTMANAGED: "), r.stderr)

    # At the same time, and killed

    def stand_still(self):
        """Start an attempt and return it once its download has begun. It goes on when the test writes to $T/go."""
        os.mkfifo(self.t / "there")
        os.mkfifo(self.t / "go")
        (self.t / "on-download").write_text('echo there > "$T/there"; read -r _ < "$T/go"\n')
        attempt = self.start()
        self.assertEqual((self.t / "there").read_text(), "there\n")
        (self.t / "on-download").unlink()
        return attempt

    def test_two_at_once_one_runs_and_the_other_says_so(self):
        first = self.stand_still()
        r = self.script()
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertTrue(t3_shows(r.stdout, r.stderr).startswith("EBUSY: another Pi update is already running"), r.stderr)
        self.assertTrue((self.install / "patch-trial").is_dir(), "the second must not clear the first one's trial")
        (self.t / "go").write_text("go\n")
        out, err = first.communicate(timeout=60)
        self.assertEqual((first.returncode, self.current(), self.unpatched()), (0, "1.2.0", []), out + err)
        self.assertEqual([a["result"] for a in self.attempts()], ["busy", "moved"])

    def test_stopped_by_a_signal_it_says_so_and_cleans_up(self):
        before = self.machine()
        attempt = self.stand_still()
        os.killpg(attempt.pid, signal.SIGTERM)
        _, err = attempt.communicate(timeout=60)
        self.assertEqual(attempt.returncode, 1)
        self.assertRegex(err.splitlines()[-1], r"^EINTR: .*Pi stays on 1\.1\.0\.")
        self.assertEqual(self.machine(), before)
        self.assertEqual(self.attempts()[0]["code"], "EINTR")

    def test_killed_before_any_step_pi_is_whole_and_the_next_attempt_moves_it(self):
        """The commands that change files are replaced by ones that kill the whole attempt at the Nth call, for every N until one attempt gets through."""
        for name in ("mkdir", "cp", "mv", "rm"):
            executable(self.bin / name, f'#!/bin/sh\nif [ -f "$T/left" ]; then read -r n < "$T/left"; if [ "$n" = 0 ]; then kill -9 0; fi; echo $((n - 1)) > "$T/left"; fi\nexec /bin/{name} "$@"\n')
        fresh = self.t / "fresh"
        shutil.copytree(self.home, fresh, symlinks=True)
        left, seen, killed = self.t / "left", [], True
        while killed:
            step = len(seen)
            left.write_text(f"{step}\n")
            attempt = self.start()
            out, err = attempt.communicate(timeout=60)
            left.unlink()
            killed = attempt.returncode == -signal.SIGKILL
            self.assertIn(self.current(), ("1.1.0", "1.2.0"))
            self.assertEqual(self.unpatched(), [], f"killed at step {step}")
            seen.append(self.current())
            if not killed:
                continue
            r = self.script()
            self.assertEqual((r.returncode, self.current(), self.unpatched()), (0, "1.2.0", []), f"after a kill at step {step}: {r.stdout}{r.stderr}")
            # Killed after the switch, the oldest release stays until the next move clears it.
            self.assertEqual(set(self.releases()) - ({"1.0.0"} if seen[-1] == "1.2.0" else set()), {"1.1.0", "1.2.0"})
            self.assertFalse((self.install / "patch-trial").exists())
            shutil.rmtree(self.home)
            shutil.copytree(fresh, self.home, symlinks=True)
        self.assertEqual(attempt.returncode, 0, out + err)
        self.assertIn("1.1.0", seen)
        self.assertIn("1.2.0", seen[:-1], "one kill must land after the switch")

    # The ways in

    def test_mise_run_update_pi_runs_the_same_script_with_the_configured_profile(self):
        if not shutil.which("jq"):
            self.skipTest("jq needed")
        task = tomllib.loads((ROOT / "dot_config/mise/config.toml").read_text())["tasks"]["update-pi"]["run"]
        (self.bin / "jq").symlink_to(shutil.which("jq"))
        executable(self.bin / "chezmoi", '#!/bin/sh\n[ "$*" = "data --format json" ] && echo \'{"profile":"personal"}\'\n')
        env = {k: v for k, v in self.env.items() if k != "PI_CHEZMOI_PROFILE"}
        r = subprocess.run(["sh", "-c", task], env=env, cwd=self.t, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, self.current(), self.unpatched()), (0, "1.2.0", []), r.stdout + r.stderr)

    def apply_settings(self, enabled):
        """Apply ~/.pi/agent/settings.json from the repo's own template, with the off switch as given."""
        config = self.t / "chezmoi.yaml"
        config.write_text("{}\n")
        r = subprocess.run([shutil.which("chezmoi"), "--source", str(ROOT), "--config", str(config), "--destination", str(self.home), "execute-template", "--override-data",
                            json.dumps({"profile": "personal", "piPatchedUpdate": {"enabled": enabled}})], env={**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": self.env["XDG_CONFIG_HOME"]},
                           input=(ROOT / "dot_pi/private_agent/modify_private_settings.json.tmpl").read_text(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        settings = self.agent / "settings.json"
        r = subprocess.run(["sh", "-c", r.stdout], input=settings.read_text(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        settings.write_text(r.stdout)

    @unittest.skipUnless(shutil.which("chezmoi") and shutil.which("jq"), "chezmoi and jq needed")
    def test_the_applied_settings_turn_it_on_and_off(self):
        self.publish("1.2.0", beta="reworked upstream")
        self.apply_settings(True)
        self.assert_stays("EHELD", "held", "beta", press=True)
        self.apply_settings(False)
        self.assertNotIn("selfUpdateCommand", json.loads((self.agent / "settings.json").read_text()))
        r = self.pi_update()
        self.assertEqual((r.returncode, self.current()), (0, "1.2.0"), r.stderr)
        self.assertEqual(len(self.attempts()), 1, "Pi used its own updater, not our script")


if __name__ == "__main__":
    unittest.main()
