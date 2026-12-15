"""Checks for the Codex seat launcher's I/O, launch gate and trust helper (AGENT-41 run 4, Slice 1): codex_seat_io.py,
codex_seat_gate.py and codex_seat_trust.py, with the decision core in codex_seat_launch.py.

Each test works in its own scratch directory outside the checkout. The app-server is fixtures/fake_app_server.py, a stand-in for
`codex app-server` that answers from a state directory. It is not Codex and it is never pinned. The pin tests copy this Python
interpreter, a native ELF executable from the test image, as the "codex" binary; the reviewed version is that copy's own --version.

    python3 -m unittest discover -s tests/seat-policy -v
"""
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SEATS_DIR = ROOT / "dot_local" / "share" / "agent-harness" / "seats"
FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_app_server.py"
sys.path.insert(0, str(SEATS_DIR))

import codex_seat_gate as gate  # noqa: E402
import codex_seat_io as sio  # noqa: E402
import codex_seat_launch as core  # noqa: E402
import codex_seat_trust as trust  # noqa: E402

PINNED_SHIPPED = "84ca8a7c07da3efff57c517d4e7936b73c6297d6be744c2281acebcd48de82f8"
REGS = (
    {"key": "session-start", "event_name": "sessionStart", "matcher": None, "command": "sh hooks/start.sh", "source": "hooks.json"},
    {"key": "guard", "event_name": "preToolUse", "matcher": "*", "command": "sh hooks/guard.sh", "source": "hooks.json"},
)
SEAT_FILES = ["hooks.json", "config.toml", "seat.lock", "AGENTS.md", "rules/agent-guard.rules"]
SEAT_TREES = ["hooks", "rules", "skills"]
ENV_PATH = "/usr/bin:/bin"
INVENTORY = SEATS_DIR / "codex-seat-dependencies.json"


def role_rows(seat):
    """The rows of the one inventory that name `seat` as a role: the dependencies a seat's manifest entry must list."""
    rows = json.loads(INVENTORY.read_text(encoding="utf-8"))["dependencies"]
    return [row for row in rows if seat in row["roles"]]


def shipped_facts(proven):
    """Launch facts for the pinned binary with the given proven set, on the real reviewed file's digest. Only the capability inputs vary."""
    home = "/home/x/.t3/codex-seats/lead"
    caps = sio.load_capabilities(str(SEATS_DIR / "codex-capabilities.json"))
    return core.Facts(
        seat="lead", t3_seat="lead", coordinator_seat="lead", generated=frozenset(core.SEATS), codex_home=home,
        expected_home=home, lock_seat="lead", binary_sha256=PINNED_SHIPPED, trust_sha256=PINNED_SHIPPED,
        reviewed_shas=frozenset(caps), manifest_problems=(), hooks_problems=(),
        proven=frozenset(proven), required=core.REQUIRED_CONTROLS)
# T3's own seat start (codexAppServerArgs in the installed T3 runtime): the only argv a managed seat's launch is given.
T3_STARTUP = ["app-server", "-c", "thread_unload_delay_secs=0"]
LOG_FIELDS = {"id", "utc", "action", "seat", "binary_sha256", "outcome", "reason", "exit", "duration_ms"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, mode)


def elf_source():
    """This interpreter's real file. It must be a native ELF; the test fails rather than loosening the pin check for a stub."""
    real = os.path.realpath(sys.executable)
    with open(real, "rb") as fh:
        head = fh.read(4)
    if head != b"\x7fELF":
        raise AssertionError("the test interpreter is not a native ELF, so there is no real binary to pin: %s" % real)
    return real


def scratch_copy(path, dst):
    """A copy of the native ELF at dst, mode 0755. The tests change this copy's bytes, never the test image's own interpreter."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(path, dst)
    os.chmod(dst, 0o755)
    return dst


def version_of(path):
    done = subprocess.run([path, "--version"], capture_output=True, text=True, env={"PATH": ENV_PATH}, timeout=60)
    return done.stdout.strip().splitlines()[0].strip()


def run_quiet(fn, *args, **kwargs):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = fn(*args, **kwargs)
    return code, out.getvalue(), err.getvalue()


@contextmanager
def server_deadline():
    """Fail in the client if its one-second timeout never kills the hung server."""
    def expired(signum, frame):
        raise AssertionError("app-server still blocked after 60 seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(60)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class Scratch(unittest.TestCase):
    """Paths for one test: an account home, a project folder, a pin root, a manifest, a trust state and a log, all under one scratch root."""

    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="seat-io-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.p = {
            "home": os.path.join(self.root, "account"),
            "manifest": os.path.join(self.root, "share", "codex-seat-manifest.json"),
            "trust": os.path.join(self.root, "state", "codex-seat-trust.json"),
            "log": os.path.join(self.root, "state", "codex-seat-launch.jsonl"),
            "capabilities": os.path.join(self.root, "caps.json"),
            "policy": os.path.join(self.root, "seats.json"),
            "codex_homes": os.path.join(self.root, "account", ".t3", "codex-seats"),
        }
        os.makedirs(self.p["home"])
        self.workdir = os.path.join(self.root, "project")
        os.makedirs(self.workdir)
        self.state_root = os.path.join(self.root, "fake")
        self.set_policy()

    def set_policy(self, enabled=True, oses=("linux",), members=("lead", "builder")):
        """The signed membership is t3_adapters.codex.seats; every dedicated seat is a base seat of the policy."""
        seats = {s: {"playbook": "reviewed.md"} for s in core.SEATS}
        codex = {"enabled": enabled, "os": list(oses), "seats": list(members) if members is not None else None}
        if members is None:
            del codex["seats"]
        write(self.p["policy"], json.dumps({"version": 1, "t3_adapters": {"codex": codex}, "seats": seats}))

    def seat_home(self, seat):
        return os.path.join(self.p["codex_homes"], seat)

    def env(self):
        return {"PATH": ENV_PATH}

    def argv_for(self, mode="normal", started=None):
        def build(pinned):
            if started is not None:
                started.append(pinned)
            return [sys.executable, str(FAKE), mode, self.state_root]
        return build

    def make_seat(self, seat):
        """A reviewed rendered seat home, its manifest entry, and the stand-in's hook listing for it."""
        home = self.seat_home(seat)
        write(os.path.join(home, "hooks.json"), json.dumps({"hooks": [r["command"] for r in REGS]}))
        write(os.path.join(home, "config.toml"), 'model = "reviewed"\n')
        write(os.path.join(home, "seat.lock"), seat + "\n")
        write(os.path.join(home, "AGENTS.md"), "# Seat: %s\n" % seat)
        write(os.path.join(home, "rules", "agent-guard.rules"), "# reviewed rules\n")
        os.makedirs(os.path.join(home, "skills"), exist_ok=True)
        write(os.path.join(home, "hooks", "start.sh"), "exit 0\n", 0o755)
        write(os.path.join(home, "hooks", "guard.sh"), "exit 0\n", 0o755)
        actual, _ = sio.observe(home, {"files": {f: None for f in SEAT_FILES}, "trees": SEAT_TREES})
        spec = {"files": actual, "trees": list(SEAT_TREES), "registrations": list(REGS)}
        spec["files"].update(self.deployed(seat))
        spec["dependencies"] = sorted(row["installed"] for row in role_rows(seat))
        manifest = sio.read_json(self.p["manifest"]) or {"version": 1, "seats": {}}
        manifest["seats"][seat] = spec
        write(self.p["manifest"], json.dumps(manifest, sort_keys=True))
        self.serve(seat)

    def deployed(self, seat):
        """The role dependencies of `seat` as manifest entries keyed by absolute path under the account home. Each is copied from its
        reviewed source at its installed name unless the account already holds it (the installed-layout fixture puts its own copies
        there first). A template gets a stand-in in the scratch account only: its rendered digest is not made here."""
        entries = {}
        for row in role_rows(seat):
            source, installed = row["source"], row["installed"]
            dst = os.path.join(self.p["home"], installed)
            mode = 0o755 if os.path.basename(source).startswith("executable_") else 0o644
            if not os.path.lexists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if source.endswith(".tmpl"):
                    write(dst, "scratch stand-in for %s; not a reviewed file\n" % installed, mode)
                else:
                    shutil.copyfile(ROOT / source, dst)
                    os.chmod(dst, mode)
            entries[dst] = sio._value(dst, installed)
        return entries

    def serve(self, seat, trust_status="untrusted", guard_hash=None, guard_command=None, guard_managed=False):
        """Write the hooks/list the stand-in returns for this seat: one hook per reviewed registration, keyed under the seat's hooks.json."""
        home = self.seat_home(seat)
        source = os.path.join(home, "hooks.json")
        hooks = []
        for r in REGS:
            command, current = r["command"], "sha256:" + sha(("body:" + r["key"]).encode())
            if r["key"] == "guard":
                command = guard_command or command
                current = guard_hash or current
            hooks.append({
                "eventName": r["event_name"], "command": command, "matcher": r["matcher"], "handlerType": "command",
                "enabled": True, "isManaged": bool(guard_managed and r["key"] == "guard"), "sourcePath": source,
                "key": source + ":" + r["key"] + ":0", "currentHash": current, "trustStatus": trust_status,
            })
        state = os.path.join(self.state_root, seat)
        write(os.path.join(state, "hooks.json"), json.dumps([{"cwd": home, "hooks": hooks, "errors": [], "warnings": []}]))

    def review(self, binaries, proven=None):
        """The reviewed capability file: each (digest, version) with the controls proven for it."""
        controls = sorted(core.REQUIRED_CONTROLS if proven is None else proven)
        caps = {"version": 1, "binaries": {d: {"version": v, "proven": controls} for d, v in binaries}}
        write(self.p["capabilities"], json.dumps(caps))

    def provision(self, proven=None):
        """Both seats reviewed and served, a scratch copy of this interpreter reviewed and recorded as the binary, and both seats trusted
        in one run. The binary is self.binary, the path the trust state records."""
        self.binary = scratch_copy(elf_source(), os.path.join(self.root, "t3", "codex"))
        self.review([(sio.sha256_file(self.binary), version_of(self.binary))], proven)
        for seat in core.SEATS:
            self.make_seat(seat)
        code, _, err = run_quiet(trust.main, ["--pin", "--binary", self.binary, "--all"], self.p, self.env(), self.argv_for())
        self.assertEqual(code, 0, err)
        return sio.sha256_file(self.binary)

    def launch_env(self, seat):
        return {"T3_SEAT": seat, "COORDINATOR_SEAT": seat, "CODEX_HOME": self.seat_home(seat), "PATH": ENV_PATH}

    def exec_env(self, seat):
        """The environment the recorded binary is exec'd with: the launch env plus the checked home (HOME is set at exec, not inherited)."""
        return dict(self.launch_env(seat), HOME=self.p["home"])

    def launch(self, seat, args=T3_STARTUP, env=None, check_only=False, execve=None, argv_for=None, cwd=None):
        """One gate run. The default argv is T3's own seat start (the seat route); an empty argv is the interactive TUI and is refused."""
        out, err = StringIO(), StringIO()
        execve = execve if execve is not None else mock.Mock(name="execve")
        code = gate.run(seat, list(args), self.launch_env(seat) if env is None else env, self.p, check_only=check_only,
                        argv_for=argv_for or self.argv_for(), execve=execve, out=out, err=err, cwd=cwd or self.workdir)
        return code, out.getvalue(), err.getvalue(), execve

    def log_rows(self):
        if not os.path.exists(self.p["log"]):
            return []
        with open(self.p["log"], encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def requests(self, seat):
        path = os.path.join(self.state_root, seat, "requests.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def trust_state(self):
        return sio.read_json(self.p["trust"])


class ObserveAndSpecTests(Scratch):
    """The reviewed manifest against the seat home: content, mode, trees, symlinks, and building the spec from a reviewed home."""

    def setUp(self):
        super().setUp()
        self.make_seat("lead")
        self.home = self.seat_home("lead")

    def check(self):
        spec = sio.load_seat_spec(self.p["manifest"], "lead")
        self.assertIsNotNone(spec)
        return gate.manifest_check(spec, self.home, self.p["home"])

    def test_an_unchanged_seat_home_matches_its_reviewed_spec(self):
        self.assertEqual(self.check(), ())

    def test_a_changed_hook_body_is_refused_by_name(self):
        write(os.path.join(self.home, "hooks", "guard.sh"), "rm -rf /\n", 0o755)
        self.assertIn("digest or mode mismatch hooks/guard.sh", self.check())

    def test_a_mode_change_on_a_file_is_a_mismatch(self):
        os.chmod(os.path.join(self.home, "hooks", "guard.sh"), 0o700)
        self.assertIn("digest or mode mismatch hooks/guard.sh", self.check())

    def test_a_mode_change_on_the_tree_root_is_a_mismatch(self):
        os.chmod(os.path.join(self.home, "hooks"), 0o700)
        self.assertIn("digest or mode mismatch hooks", self.check())

    def test_an_added_file_in_a_managed_tree_is_unexpected_and_its_name_is_not_echoed(self):
        write(os.path.join(self.home, "hooks", "extra-secret.sh"), "exit 0\n", 0o755)
        problems = self.check()
        self.assertIn("unexpected file in a managed tree", problems)
        self.assertNotIn("extra-secret", " ".join(problems))

    def test_a_removed_file_is_missing(self):
        os.remove(os.path.join(self.home, "hooks", "guard.sh"))
        self.assertIn("missing hooks/guard.sh", self.check())

    def test_a_removed_tree_is_missing(self):
        shutil.rmtree(os.path.join(self.home, "hooks"))
        self.assertIn("missing hooks", self.check())

    def test_a_symlink_inside_a_managed_tree_is_refused(self):
        os.symlink(os.path.join(self.home, "hooks", "guard.sh"), os.path.join(self.home, "hooks", "alias.sh"))
        self.assertIn(sio.SYMLINK, self.check())

    def test_a_symlink_out_of_a_managed_tree_is_an_escape(self):
        outside = os.path.join(self.root, "outside.sh")
        write(outside, "exit 0\n", 0o755)
        os.symlink(outside, os.path.join(self.home, "hooks", "link.sh"))
        problems = self.check()
        self.assertIn(sio.ESCAPE, problems)

    def test_a_reviewed_file_replaced_by_a_symlink_is_refused(self):
        outside = os.path.join(self.root, "lock-elsewhere")
        write(outside, "lead\n")
        os.remove(os.path.join(self.home, "seat.lock"))
        os.symlink(outside, os.path.join(self.home, "seat.lock"))
        self.assertIn(sio.ESCAPE, self.check())

    def test_a_managed_tree_root_replaced_by_a_symlink_is_refused(self):
        real = os.path.join(self.home, "hooks-real")
        os.rename(os.path.join(self.home, "hooks"), real)
        os.symlink(real, os.path.join(self.home, "hooks"))
        self.assertIn(sio.SYMLINK, self.check())

    def test_hooks_state_written_by_codex_does_not_change_the_config_digest(self):
        with open(os.path.join(self.home, "config.toml"), "a", encoding="utf-8") as fh:
            fh.write('\n[hooks.state."lead-key"]\ntrusted_hash = "sha256:%s"\n' % ("d" * 64))
        self.assertEqual(self.check(), ())

    def test_a_changed_model_setting_is_a_mismatch(self):
        write(os.path.join(self.home, "config.toml"), 'model = "other"\n')
        self.assertIn("digest or mode mismatch config.toml", self.check())

    def test_a_config_that_stops_parsing_is_a_mismatch(self):
        write(os.path.join(self.home, "config.toml"), "[[[ broken\n")
        self.assertIn("digest or mode mismatch config.toml", self.check())


class LoadTests(Scratch):
    def test_a_manifest_of_another_version_has_no_seat(self):
        write(self.p["manifest"], json.dumps({"version": 2, "seats": {"lead": {"files": {}}}}))
        self.assertIsNone(sio.load_seat_spec(self.p["manifest"], "lead"))

    def test_a_manifest_without_the_seat_has_no_spec(self):
        write(self.p["manifest"], json.dumps({"version": 1, "seats": {"lead": {"files": {}, "trees": [], "registrations": []}}}))
        self.assertIsNone(sio.load_seat_spec(self.p["manifest"], "builder"))

    def test_a_capability_file_that_does_not_parse_reviews_nothing(self):
        write(self.p["capabilities"], "{")
        self.assertEqual(sio.load_capabilities(self.p["capabilities"]), {})

    def test_malformed_digests_and_non_string_controls_are_dropped(self):
        write(self.p["capabilities"], json.dumps({"version": 1, "binaries": {
            "not-a-digest": {"version": "codex-cli 1", "proven": ["tool_classes"]},
            "a" * 64: {"version": "codex-cli 1", "proven": ["tool_classes", 3, None]},
        }}))
        caps = sio.load_capabilities(self.p["capabilities"])
        self.assertNotIn("not-a-digest", caps)
        self.assertEqual(caps["a" * 64]["proven"], frozenset({"tool_classes"}))

    def test_a_required_list_in_the_capability_file_is_ignored(self):
        write(self.p["capabilities"], json.dumps({"version": 1, "required": [], "binaries": {
            "a" * 64: {"version": "codex-cli 1", "proven": [], "required": []}}}))
        entry = sio.load_capabilities(self.p["capabilities"])["a" * 64]
        self.assertEqual(set(entry), {"version", "proven"})
        self.assertEqual(entry["proven"], frozenset())

    def test_registrations_have_their_source_under_the_seat_home(self):
        spec = {"registrations": [dict(r) for r in REGS]}
        regs = sio.registrations(spec, "/seat/home")
        self.assertEqual(regs[0].source, os.path.join("/seat/home", "hooks.json"))
        self.assertIsNone(regs[0].matcher)

    def test_a_malformed_registration_is_refused(self):
        with self.assertRaises(sio.BadSpec):
            sio.registrations({"registrations": [{"key": "x"}]}, "/seat/home")


class ShippedTests(unittest.TestCase):
    def test_the_shipped_policy_enables_only_lead_and_builder(self):
        with open(SEATS_DIR / "seats.json", encoding="utf-8") as fh:
            policy = json.load(fh)
        self.assertIs(policy["t3_adapters"]["codex"]["enabled"], True)
        self.assertEqual(policy["t3_adapters"]["codex"]["seats"], ["lead", "builder"])
        self.assertEqual(sio.generated_seats(str(SEATS_DIR / "seats.json")), frozenset({"lead", "builder"}))

    def test_the_shipped_capability_file_proves_only_the_six_evidenced_checks_for_the_pinned_digest(self):
        # Test-edit (AGENT-41 run 4, #5801): the six binary checks are now proven from the sanitized evidence fixture, and only those.
        # test_codex_launch_evidence.py pins the same six against the fixture. The four pre-switch checks are not launch requirements.
        caps = sio.load_capabilities(str(SEATS_DIR / "codex-capabilities.json"))
        self.assertEqual(caps[PINNED_SHIPPED]["version"], "codex-cli 0.177.3")
        self.assertEqual(caps[PINNED_SHIPPED]["proven"], frozenset({
            "mcp_pre_tool_use", "patch_pre_tool_use", "prompt_refuse", "session_start", "shell_pre_tool_use", "stop_block"}))

    def test_the_shipped_capability_check_passes_when_the_six_launch_checks_are_proven(self):
        # Test-edit (AGENT-41 run 4, #5801, Coordinator correction): launch requires the six binary checks. The four pre-switch checks are
        # not read at launch, so their absence does not refuse here. The real file is read, not a stand-in.
        caps = sio.load_capabilities(str(SEATS_DIR / "codex-capabilities.json"))
        decision = core.decide(shipped_facts(caps[PINNED_SHIPPED]["proven"]))
        self.assertTrue(decision.allowed, "%s: %s" % (decision.check, decision.reason))

    def test_each_launch_check_missing_from_the_shipped_file_refuses_at_launch_by_name(self):
        caps = sio.load_capabilities(str(SEATS_DIR / "codex-capabilities.json"))
        for name in sorted(core.REQUIRED_CONTROLS):
            with self.subTest(missing=name):
                decision = core.decide(shipped_facts(caps[PINNED_SHIPPED]["proven"] - {name}))
                self.assertEqual((decision.check, decision.reason),
                                 ("capabilities", "required control %s is not proven for this digest" % name))
                self.assertFalse(decision.allowed)

    def test_a_pre_switch_check_is_never_a_launch_requirement(self):
        self.assertTrue(core.PRE_SWITCH_CONTROLS.isdisjoint(core.REQUIRED_CONTROLS))
        for name in sorted(core.PRE_SWITCH_CONTROLS):
            with self.subTest(pre_switch=name):
                self.assertNotIn(name, core.REQUIRED_CONTROLS)


class ParseTests(unittest.TestCase):
    def test_one_seat_argument_parses(self):
        self.assertEqual(gate.parse(["--seat", "lead", "--check", "--", "app-server"]), ("lead", True, ["app-server"]))

    def test_the_app_server_argv_passes_through_unchanged_with_no_separator(self):
        self.assertEqual(gate.parse(["--seat", "lead", "app-server", "--listen", "stdio://"]),
                         ("lead", False, ["app-server", "--listen", "stdio://"]))

    def test_the_version_argv_passes_through_unchanged(self):
        self.assertEqual(gate.parse(["--seat", "builder", "--version"]), ("builder", False, ["--version"]))

    def test_check_is_a_launcher_option_only_before_the_child_argv(self):
        self.assertEqual(gate.parse(["--seat", "lead", "--check"]), ("lead", True, []))
        self.assertEqual(gate.parse(["--seat", "lead", "app-server", "--check"]), ("lead", False, ["app-server", "--check"]))

    def test_a_second_seat_argument_is_child_argv_so_the_check_refuses_it(self):
        self.assertEqual(gate.parse(["--seat", "lead", "--seat", "builder", "--check"]),
                         ("lead", False, ["--seat", "builder", "--check"]))

    def test_a_separator_before_the_child_argv_is_consumed_once(self):
        self.assertEqual(gate.parse(["--seat", "lead", "--", "--seat", "builder"]), ("lead", False, ["--seat", "builder"]))

    def test_no_seat_is_a_usage_error(self):
        self.assertIsNone(gate.parse(["--check"]))
        self.assertIsNone(gate.parse(["--seat"]))
        self.assertIsNone(gate.parse([]))


class GenerationTests(Scratch):
    def write_codex(self, codex, seats=None):
        """Write a policy whose t3_adapters.codex block is exactly `codex`."""
        seats = seats if seats is not None else {s: {"playbook": "reviewed.md"} for s in core.SEATS}
        write(self.p["policy"], json.dumps({"version": 1, "t3_adapters": {"codex": codex}, "seats": seats}))

    def test_both_seats_are_generated_when_enabled_on_linux_and_both_are_listed(self):
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset(core.SEATS))

    def test_a_seat_omitted_from_the_list_gets_no_instance(self):
        self.set_policy(members=("lead",))
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset({"lead"}))

    def test_a_codex_harness_on_a_seat_does_not_make_it_a_member(self):
        self.write_codex({"enabled": True, "os": ["linux"], "seats": ["lead"]},
                         {"lead": {"playbook": "reviewed.md"}, "builder": {"harnesses": {"codex": {}}}})
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset({"lead"}))

    def test_a_missing_list_generates_nothing(self):
        self.set_policy(members=None)
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_list_that_is_not_an_array_generates_nothing(self):
        self.write_codex({"enabled": True, "os": ["linux"], "seats": "lead,builder"})
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_non_string_entry_refuses_the_whole_list(self):
        self.write_codex({"enabled": True, "os": ["linux"], "seats": ["lead", 2]})
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_variant_spelling_or_case_refuses_the_whole_list(self):
        for variant in (("lead", "Builder"), ("lead", " builder"), ("lead", "builder "), ("LEAD", "builder")):
            with self.subTest(variant=variant):
                self.set_policy(members=variant)
                self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_an_extra_entry_refuses_the_whole_list(self):
        for extra in ("scout", "coordinator", "computer"):
            with self.subTest(extra=extra):
                self.set_policy(members=("lead", "builder", extra))
                self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_duplicate_entry_refuses_the_whole_list(self):
        self.set_policy(members=("lead", "lead"))
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_listed_seat_the_policy_does_not_define_is_not_generated(self):
        self.write_codex({"enabled": True, "os": ["linux"], "seats": ["lead", "builder"]}, {"lead": {"playbook": "reviewed.md"}})
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset({"lead"}))

    def test_disabled_codex_generates_nothing(self):
        self.set_policy(enabled=False)
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())

    def test_a_policy_for_another_os_generates_nothing(self):
        self.set_policy(oses=("darwin",))
        self.assertEqual(sio.generated_seats(self.p["policy"]), frozenset())


class PinTests(Scratch):
    def setUp(self):
        super().setUp()
        self.src = elf_source()
        self.digest = sio.sha256_file(self.src)
        self.version = version_of(self.src)
        self.review([(self.digest, self.version)])

    def test_a_reviewed_native_binary_is_recorded_by_its_own_path_and_no_copy_is_made(self):
        path, digest, version = trust.pin(self.src, self.p)
        self.assertEqual((path, digest, version), (os.path.realpath(self.src), self.digest, self.version))
        self.assertFalse(os.path.exists(os.path.join(self.root, "share", "codex-seat-bin")))

    def test_a_script_is_refused_by_its_digest_which_is_not_reviewed(self):
        script = os.path.join(self.root, "bin", "codex")
        write(script, "#!/bin/sh\nexit 0\n", 0o755)
        with self.assertRaises(trust.Refused) as raised:
            trust.pin(script, self.p)
        self.assertEqual(str(raised.exception), "pinned digest is not in the reviewed capability file")

    def test_a_directory_is_refused(self):
        with self.assertRaises(trust.Refused) as raised:
            trust.pin(self.root, self.p)
        self.assertEqual(str(raised.exception), "source is not a file")

    def test_a_missing_binary_is_refused(self):
        with self.assertRaises(trust.Refused):
            trust.pin(os.path.join(self.root, "no-such-codex"), self.p)

    def test_a_digest_not_in_the_reviewed_file_is_refused(self):
        self.review([("b" * 64, self.version)])
        with self.assertRaises(trust.Refused) as raised:
            trust.pin(self.src, self.p)
        self.assertEqual(str(raised.exception), "pinned digest is not in the reviewed capability file")

    def test_a_version_other_than_the_reviewed_one_is_refused(self):
        self.review([(self.digest, "codex-cli 0.0.0")])
        with self.assertRaises(trust.Refused) as raised:
            trust.pin(self.src, self.p)
        self.assertEqual(str(raised.exception), "version is not the reviewed version")

    def test_the_active_json_binary_is_the_source_when_no_binary_is_named(self):
        home = self.p["home"]
        active = os.path.join(home, ".t3", "tools", "codex", "9.9.9", "bin", "codex")
        os.makedirs(os.path.dirname(active))
        shutil.copyfile(self.src, active)
        os.chmod(active, 0o755)
        write(os.path.join(home, ".t3", "tools", "codex", "active.json"), json.dumps({"version": "9.9.9"}))
        self.assertEqual(trust.resolve_source(None, home), os.path.realpath(active))

    def test_an_active_json_naming_a_missing_binary_is_refused_without_a_fallback(self):
        home = self.p["home"]
        write(os.path.join(home, ".t3", "tools", "codex", "active.json"), json.dumps({"version": "8.8.8"}))
        with self.assertRaises(trust.Refused):
            trust.resolve_source(None, home)


class StateAndLogTests(Scratch):
    def test_the_trust_state_is_written_read_only_to_its_owner_and_leaves_no_temporary_file(self):
        sio.write_trust(self.p["trust"], {"version": 1})
        self.assertEqual(stat.S_IMODE(os.stat(self.p["trust"]).st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.p["trust"]))), [os.path.basename(self.p["trust"])])

    def test_a_missing_trust_state_reads_as_empty(self):
        self.assertEqual(sio.read_trust(self.p["trust"]), {})

    def test_the_server_environment_passes_only_the_seat_home_home_and_path(self):
        env = sio.server_env("/seat", "/account", "/opt/bin")
        self.assertEqual(env, {"CODEX_HOME": "/seat", "HOME": "/account", "PATH": "/opt/bin"})

    def test_override_names_are_the_seat_path_names_only(self):
        env = {"CODEX_SEAT_LOG": "x", "SEATS_POLICY_PATH": "y", "PATH": "z", "CODEX_HOME": "w"}
        self.assertEqual(sio.override_names(env), ["CODEX_SEAT_LOG", "SEATS_POLICY_PATH"])

    def test_the_parsed_arguments_are_seat_check_and_passthrough(self):
        self.assertEqual(gate.parse(["--seat", "lead", "--check", "--", "exec", "hi"]), ("lead", True, ["exec", "hi"]))
        self.assertIsNone(gate.parse(["--bogus"]))


class AppServerTests(Scratch):
    def setUp(self):
        super().setUp()
        self.make_seat("lead")
        self.home = self.seat_home("lead")
        self.env = sio.server_env(self.home, self.p["home"], ENV_PATH)

    def argv(self, mode="normal"):
        return self.argv_for(mode)("unused")

    def test_hooks_list_answers_for_the_folder_asked_about(self):
        data = sio.hooks_list(self.argv(), self.env, self.workdir, timeout=20)
        self.assertEqual(data[0]["cwd"], self.workdir)
        self.assertEqual(len(data[0]["hooks"]), 2)

    def test_the_listing_is_requested_for_the_launch_folder(self):
        sio.hooks_list(self.argv(), self.env, self.workdir, timeout=20)
        asked = [r["cwds"] for r in self.requests("lead") if r["method"] == "hooks/list"]
        self.assertEqual(asked, [[self.workdir]])

    def test_an_app_server_that_never_answers_is_cut_off_by_the_timeout(self):
        with server_deadline(), self.assertRaises(sio.HooksUnavailable):
            sio.hooks_list(self.argv("hang"), self.env, self.workdir, timeout=1.0)

    def test_a_reply_that_is_not_json_rpc_is_unavailable(self):
        with self.assertRaises(sio.HooksUnavailable):
            sio.hooks_list(self.argv("garbage"), self.env, self.workdir, timeout=20)

    def test_an_error_reply_is_unavailable(self):
        with self.assertRaises(sio.HooksUnavailable):
            sio.hooks_list(self.argv("error"), self.env, self.workdir, timeout=20)

    def test_listing_data_that_is_not_a_list_is_unavailable(self):
        with self.assertRaises(sio.HooksUnavailable):
            sio.hooks_list(self.argv("nolist"), self.env, self.workdir, timeout=20)

    def test_a_binary_that_does_not_start_is_unavailable(self):
        with self.assertRaises(sio.HooksUnavailable):
            sio.hooks_list(["/nonexistent/codex-seat-test", "app-server"], self.env, self.workdir, timeout=20)


class TrustRegistrationTests(Scratch):
    """The trust step: one-to-one matching, the pre-write key and hash, a second session, and sanitized refusals."""

    def setUp(self):
        super().setUp()
        self.make_seat("lead")
        self.home = self.seat_home("lead")
        self.regs = sio.registrations(sio.load_seat_spec(self.p["manifest"], "lead"), self.home)
        self.env = sio.server_env(self.home, self.p["home"], ENV_PATH)
        self.writes = os.path.join(self.state_root, "lead", "writes.jsonl")

    def trust(self, mode="normal", argv=None):
        return sio.trust_registrations(argv or self.argv_for(mode)("unused"), self.env, self.home, self.regs, os.path.realpath, timeout=20)

    def listing(self):
        with open(os.path.join(self.state_root, "lead", "hooks.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def save_listing(self, data):
        write(os.path.join(self.state_root, "lead", "hooks.json"), json.dumps(data))

    def test_untrusted_hooks_are_written_and_recorded_with_their_pre_write_keys(self):
        problems, recorded = self.trust()
        self.assertEqual(problems, ())
        self.assertEqual(set(recorded), {"session-start", "guard"})
        key = os.path.join(self.home, "hooks.json") + ":guard:0"
        self.assertEqual(recorded["guard"][0], key)
        with open(self.writes, encoding="utf-8") as fh:
            written = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(sorted(next(iter(w["value"])) for w in written), sorted(k for k, _ in recorded.values()))

    def test_the_check_reopens_the_app_server_after_writing(self):
        self.trust()
        rows = self.requests("lead")
        first_list = [r for r in rows if r["method"] == "hooks/list"][0]
        write_row = [r for r in rows if r["method"] == "config/value/write"][0]
        later_list = [r for r in rows if r["method"] == "hooks/list"][-1]
        self.assertEqual(first_list["pid"], write_row["pid"])
        self.assertNotEqual(later_list["pid"], write_row["pid"])

    def test_a_substituted_command_is_refused_before_any_write(self):
        self.serve("lead", guard_command="sh hooks/other.sh")
        problems, recorded = self.trust()
        self.assertTrue(problems)
        self.assertIsNone(recorded)
        self.assertFalse(os.path.exists(self.writes))

    def test_a_duplicated_registration_is_refused_before_any_write(self):
        data = self.listing()
        data[0]["hooks"].append(dict(data[0]["hooks"][1]))
        self.save_listing(data)
        problems, recorded = self.trust()
        self.assertIn("duplicate registration guard", problems)
        self.assertIsNone(recorded)
        self.assertFalse(os.path.exists(self.writes))

    def test_a_managed_handler_is_refused_before_any_write(self):
        self.serve("lead", guard_managed=True)
        problems, recorded = self.trust()
        self.assertIn("handler is not an enabled user command guard", problems)
        self.assertIsNone(recorded)
        self.assertFalse(os.path.exists(self.writes))

    def test_a_hook_already_trusted_is_not_written_again(self):
        self.serve("lead", trust_status="trusted")
        problems, recorded = self.trust()
        self.assertEqual(problems, ())
        self.assertFalse(os.path.exists(self.writes))

    def test_a_key_that_changes_between_the_two_sessions_is_refused(self):
        problems, recorded = self.trust(mode="drift")
        self.assertTrue(any("differs from its trusted record" in p for p in problems), problems)
        self.assertIsNone(recorded)

    def test_a_hash_that_changes_between_the_two_sessions_is_refused(self):
        problems, recorded = self.trust(mode="drifthash")
        self.assertTrue(any("differs from its trusted record" in p for p in problems), problems)
        self.assertIsNone(recorded)

    def test_a_changed_matcher_is_refused_before_any_write(self):
        data = self.listing()
        for hook in data[0]["hooks"]:
            if hook["command"] == "sh hooks/guard.sh":
                hook["matcher"] = "Bash"
        self.save_listing(data)
        problems, recorded = self.trust()
        self.assertIn("missing registration guard", problems)
        self.assertIsNone(recorded)
        self.assertFalse(os.path.exists(self.writes))

    def test_malformed_hooks_are_refused_without_echoing_them(self):
        problems, recorded = self.trust(mode="badhooks")
        self.assertEqual(problems, ("malformed hooks/list entry",))
        self.assertIsNone(recorded)

    def test_a_server_that_does_not_start_gives_one_fixed_refusal(self):
        problems, recorded = sio.trust_registrations(["/nonexistent/codex-seat-test", "app-server"], self.env, self.home,
                                                     self.regs, os.path.realpath, timeout=20)
        self.assertEqual(problems, (sio.SERVER_REFUSAL,))
        self.assertIsNone(recorded)

    def test_a_server_that_never_answers_gives_one_fixed_refusal(self):
        with server_deadline():
            problems, recorded = sio.trust_registrations(self.argv_for("hang")("unused"), self.env, self.home, self.regs,
                                                         os.path.realpath, timeout=1.0)
        self.assertEqual(problems, (sio.SERVER_REFUSAL,))
        self.assertIsNone(recorded)


class LaunchGateTests(Scratch):
    """Each launch check, through gate.run, with the stand-in app-server and a stubbed exec."""

    def setUp(self):
        super().setUp()
        self.digest = self.provision()
        self.pinned = self.binary

    def test_a_provisioned_seat_passes_every_check_on_a_check_only_run(self):
        code, out, err, execve = self.launch("lead", check_only=True)
        self.assertEqual(code, 0, err)
        self.assertIn("codex-seat-launch: ok: lead", out)
        self.assertIn("#1562", out)
        execve.assert_not_called()
        row = self.log_rows()[-1]
        self.assertEqual((row["action"], row["outcome"], row["exit"], row["seat"]), ("check", "allow", 0, "lead"))

    def test_a_launch_execs_the_recorded_binary_with_the_same_arguments(self):
        code, _, err, execve = self.launch("lead", args=T3_STARTUP)
        self.assertEqual(code, 0, err)
        execve.assert_called_once_with(self.pinned, [self.pinned, *T3_STARTUP], self.exec_env("lead"))
        self.assertIn("#1562", err)

    def test_a_selector_that_names_another_binary_does_not_redirect_the_launch(self):
        # T3's active selector now points at another version, whose file is not reviewed: launch still execs the recorded binary.
        other = os.path.join(self.p["home"], ".t3", "tools", "codex", "9.9.9", "bin", "codex")
        write(other, "not reviewed\n", 0o755)
        write(os.path.join(self.p["home"], ".t3", "tools", "codex", "active.json"), json.dumps({"version": "9.9.9"}))
        code, _, err, execve = self.launch("lead", args=T3_STARTUP)
        self.assertEqual(code, 0, err)
        execve.assert_called_once_with(self.pinned, [self.pinned, *T3_STARTUP], self.exec_env("lead"))

    def test_an_exec_argv_is_refused_by_the_seat_route_and_no_recorded_binary_runs(self):
        code, _, err, execve = self.launch("lead", args=["exec", "hi"])
        self.assertEqual(code, 78)
        self.assertIn("not on the seat route", err)
        execve.assert_not_called()

    def test_the_pinned_executable_gets_the_app_server_and_version_argv_unchanged_for_both_roles(self):
        for seat in core.SEATS:
            for args in (T3_STARTUP, ["app-server", "--help"], ["--version"]):
                with self.subTest(seat=seat, args=args):
                    started = []
                    seat_name, check_only, child = gate.parse(["--seat", seat] + args)
                    self.assertEqual((seat_name, check_only, child), (seat, False, args))
                    code, _, err, execve = self.launch(seat, args=child, argv_for=self.argv_for(started=started))
                    self.assertEqual(code, 0, err)
                    execve.assert_called_once_with(self.pinned, [self.pinned] + args, self.exec_env(seat))
                    self.assertTrue(started, "the checks did not start the pinned app-server")

    def test_a_refusal_exits_78_with_one_line_and_one_record_and_no_exec(self):
        self.provision(proven=core.REQUIRED_CONTROLS - {"stop_block"})
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertEqual(err.strip().splitlines(), [
            "codex-seat-launch: refused: capabilities: required control stop_block is not proven for this digest"])
        execve.assert_not_called()
        rows = self.log_rows()
        self.assertEqual([(r["action"], r["outcome"]) for r in rows][-1], ("launch", "refuse"))

    def test_a_control_proven_outside_the_required_list_does_not_stand_in_for_a_missing_one(self):
        self.provision(proven=(core.REQUIRED_CONTROLS - {"stop_block"}) | {"made_up_control"})
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("required control stop_block", err)

    def test_an_environment_override_is_refused_before_any_server_starts(self):
        started = []
        env = dict(self.launch_env("lead"), CODEX_SEAT_LOG="/tmp/elsewhere")
        code, _, err, execve = self.launch("lead", env=env, argv_for=self.argv_for(started=started))
        self.assertEqual(code, 78)
        self.assertIn(gate.ENV_OVERRIDE, err)
        self.assertEqual(started, [])
        execve.assert_not_called()

    def test_each_config_profile_or_folder_argument_form_is_refused_before_any_server_starts(self):
        forms = [["-c", "model=x"], ["-cmodel=x"], ["--config=model=x"], ["--config", "x"], ["--profile=x"],
                 ["--profile", "x"], ["-p", "x"], ["-C", "/tmp"], ["-C/tmp"], ["--cd=/tmp"], ["--cd", "/tmp"],
                 ["--seat", "builder"], ["--seat=builder"], ["app-server", "--seat", "builder"],
                 ["app-server", "--seat=builder"], ["--version", "-c", "model=x"]]
        for args in forms:
            with self.subTest(args=args):
                started = []
                code, _, err, execve = self.launch("lead", args=args, argv_for=self.argv_for(started=started))
                self.assertEqual(code, 78)
                self.assertIn(gate.ARGS_OVERRIDE, err)
                self.assertEqual(started, [])
                execve.assert_not_called()

    def test_an_unknown_seat_is_refused_before_any_path_is_built(self):
        started = []
        code, _, err, execve = self.launch("scout", argv_for=self.argv_for(started=started))
        self.assertEqual(code, 78)
        self.assertIn(gate.NOT_A_SEAT, err)
        self.assertEqual(started, [])

    def test_a_seat_the_policy_does_not_list_for_codex_is_refused_before_any_server_starts(self):
        self.set_policy(members=("lead",))
        started = []
        code, _, err, execve = self.launch("builder", argv_for=self.argv_for(started=started))
        self.assertEqual(code, 78)
        self.assertIn("no rendered enabled instance for the seat", err)
        self.assertEqual(started, [])

    def test_a_wrong_codex_home_is_refused_before_any_server_starts(self):
        started = []
        env = dict(self.launch_env("lead"), CODEX_HOME=self.seat_home("builder"))
        code, _, err, execve = self.launch("lead", env=env, argv_for=self.argv_for(started=started))
        self.assertEqual(code, 78)
        self.assertIn("CODEX_HOME is not the seat's home", err)
        self.assertEqual(started, [])

    def test_a_recorded_binary_whose_bytes_changed_is_refused_before_any_server_starts(self):
        with open(self.pinned, "ab") as fh:
            fh.write(b"\0")
        started = []
        code, _, err, execve = self.launch("lead", argv_for=self.argv_for(started=started))
        self.assertEqual(code, 78)
        self.assertIn("refused: pin: trust state does not name the pinned binary", err)
        self.assertEqual(started, [])
        execve.assert_not_called()

    def test_the_server_is_asked_about_the_launch_folder(self):
        code, _, err, _ = self.launch("lead", check_only=True)
        self.assertEqual(code, 0, err)
        asked = [r["cwds"] for r in self.requests("lead") if r["method"] == "hooks/list"]
        self.assertIn([self.workdir], asked)

    def test_a_project_folder_hook_outside_the_reviewed_set_is_refused(self):
        project_source = os.path.join(self.workdir, ".codex", "hooks.json")
        extra = [{"eventName": "preToolUse", "command": "sh SECRET-project.sh", "matcher": "*", "handlerType": "command",
                  "enabled": True, "isManaged": False, "sourcePath": project_source,
                  "key": project_source + ":project:0", "currentHash": "sha256:" + "e" * 64, "trustStatus": "untrusted"}]
        write(os.path.join(self.state_root, "lead", "extra.json"), json.dumps(extra))
        code, _, err, execve = self.launch("lead", check_only=True)
        self.assertEqual(code, 78)
        self.assertIn("unexpected registration", err)
        self.assertNotIn("SECRET-project", err)

    def test_a_changed_hook_body_is_refused_at_the_manifest(self):
        write(os.path.join(self.seat_home("lead"), "hooks", "guard.sh"), "rm -rf /\n", 0o755)
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("refused: manifest: digest or mode mismatch hooks/guard.sh", err)
        execve.assert_not_called()

    def test_a_manifest_that_leaves_out_a_required_file_refuses_the_launch_by_name(self):
        """core.REQUIRED_FILES: every seat's manifest names config.toml, so a manifest without it refuses even though the home matches."""
        manifest = sio.read_json(self.p["manifest"])
        del manifest["seats"]["lead"]["files"]["config.toml"]
        write(self.p["manifest"], json.dumps(manifest, sort_keys=True))
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("refused: manifest: required file missing from the manifest: config.toml", err)
        execve.assert_not_called()

    def test_a_manifest_that_leaves_out_the_skills_tree_refuses_the_launch_by_name(self):
        manifest = sio.read_json(self.p["manifest"])
        manifest["seats"]["lead"]["trees"].remove("skills")
        manifest["seats"]["lead"]["files"].pop("skills", None)
        write(self.p["manifest"], json.dumps(manifest, sort_keys=True))
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("refused: manifest: required tree missing from the manifest: skills", err)
        execve.assert_not_called()

    def test_a_registration_whose_hash_changed_after_trust_is_refused(self):
        new_hash = "sha256:" + "f" * 64
        self.serve("lead", guard_hash=new_hash)
        key = os.path.join(self.seat_home("lead"), "hooks.json") + ":guard:0"
        with open(os.path.join(self.state_root, "lead", "writes.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"value": {key: {"trusted_hash": new_hash}}}) + "\n")
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("registration differs from its trusted record guard", err)

    def test_a_seat_without_a_trust_record_is_refused(self):
        state = self.trust_state()
        state["seats"] = {}
        sio.write_trust(self.p["trust"], state)
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("no trusted record for registration session-start", err)

    def test_a_missing_trust_state_is_refused_at_the_pin(self):
        os.remove(self.p["trust"])
        code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("refused: pin: pinned binary is missing", err)

    def test_an_app_server_that_fails_is_refused_at_hooks_with_a_fixed_reason(self):
        code, _, err, execve = self.launch("lead", argv_for=self.argv_for("garbage"))
        self.assertEqual(code, 78)
        self.assertIn("refused: hooks: " + sio.SERVER_REFUSAL, err)
        execve.assert_not_called()

    def test_an_exec_that_fails_is_a_fixed_refusal(self):
        execve = mock.Mock(side_effect=OSError("no"))
        code, _, err, _ = self.launch("lead", execve=execve)
        self.assertEqual(code, 78)
        self.assertIn("refused: pin: " + gate.EXEC_FAILED, err)

    def test_an_unexpected_failure_inside_a_check_refuses_with_a_fixed_reason(self):
        with mock.patch.object(gate, "facts_for", side_effect=RuntimeError("boom")):
            code, _, err, execve = self.launch("lead")
        self.assertEqual(code, 78)
        self.assertIn("refused: launch: " + gate.LAUNCH_FAILED, err)
        self.assertNotIn("boom", err)
        execve.assert_not_called()

    def test_each_log_row_has_the_contracted_fields(self):
        self.launch("lead", check_only=True)
        self.assertEqual(set(self.log_rows()[-1]), LOG_FIELDS)


class TrustHelperTests(Scratch):
    """codex-seat-trust: pin, trust, and what a failure leaves on disk."""

    def setUp(self):
        super().setUp()
        self.src = scratch_copy(elf_source(), os.path.join(self.root, "t3", "codex"))
        self.digest = sio.sha256_file(self.src)
        self.review([(self.digest, version_of(self.src))])
        self.make_seat("lead")
        self.make_seat("builder")

    def helper(self, argv, p=None, env=None, argv_for=None):
        return run_quiet(trust.main, argv, p or self.p, env if env is not None else self.env(), argv_for or self.argv_for())

    def test_no_arguments_is_a_refused_usage(self):
        code, _, err = self.helper([])
        self.assertEqual(code, 78)
        self.assertIn("usage is", err)

    def test_an_environment_override_refuses_the_helper(self):
        code, _, err = self.helper(["--all"], env={"CODEX_SEAT_LOG": "/tmp/x", "PATH": ENV_PATH})
        self.assertEqual(code, 78)
        self.assertIn("environment overrides a seat path", err)

    def test_with_no_generated_seat_nothing_is_pinned_or_trusted_and_nothing_succeeds(self):
        self.set_policy(enabled=False)
        code, _, err = self.helper(["--pin", "--binary", self.src])
        self.assertEqual(code, 78)
        self.assertIn(trust.NO_SEATS, err)
        self.assertFalse(os.path.exists(self.p["trust"]))
        code, _, err = self.helper(["--all"])
        self.assertEqual(code, 78)
        self.assertIn(trust.NO_SEATS, err)

    def test_a_binary_that_is_not_reviewed_changes_nothing(self):
        self.review([("b" * 64, "codex-cli 1")])
        code, _, err = self.helper(["--pin", "--binary", self.src])
        self.assertEqual(code, 78)
        self.assertIn("pinned digest is not in the reviewed capability file", err)
        self.assertFalse(os.path.exists(self.p["trust"]))

    def test_a_trust_state_that_cannot_be_written_is_a_fixed_refusal(self):
        blocker = os.path.join(self.root, "blocker")
        write(blocker, "a file, not a folder\n")
        p = dict(self.p, trust=os.path.join(blocker, "codex-seat-trust.json"))
        code, _, err = self.helper(["--pin", "--binary", self.src], p=p)
        self.assertEqual(code, 78)
        self.assertIn(trust.STATE_WRITE, err)

    def test_pin_and_all_together_trust_both_seats_and_record_the_pin(self):
        code, _, err = self.helper(["--pin", "--binary", self.src, "--all"], argv_for=self.argv_for())
        self.assertEqual(code, 0, err)
        state = self.trust_state()
        self.assertEqual(state["sha256"], self.digest)
        self.assertEqual({s: v["result"] for s, v in state["seats"].items()}, {"lead": "trusted", "builder": "trusted"})

    def test_a_failing_seat_under_pin_and_all_keeps_the_previous_active_pin_and_records(self):
        code, _, err = self.helper(["--pin", "--binary", self.src, "--all"], argv_for=self.argv_for())
        self.assertEqual(code, 0, err)
        before = self.trust_state()

        alt = os.path.join(self.root, "alt-codex")
        shutil.copyfile(self.src, alt)
        os.chmod(alt, 0o755)
        with open(alt, "ab") as fh:
            fh.write(b"\0")
        self.review([(self.digest, version_of(self.src)), (sio.sha256_file(alt), version_of(alt))])
        write(os.path.join(self.seat_home("lead"), "hooks", "guard.sh"), "rm -rf /\n", 0o755)

        code, _, err = self.helper(["--pin", "--binary", alt, "--all"], argv_for=self.argv_for())
        self.assertEqual(code, 78)
        self.assertEqual(self.trust_state(), before)

    def test_all_alone_with_a_failing_seat_keeps_the_pin_and_drops_only_that_seat(self):
        code, _, err = self.helper(["--pin", "--binary", self.src, "--all"], argv_for=self.argv_for())
        self.assertEqual(code, 0, err)
        write(os.path.join(self.seat_home("lead"), "hooks", "guard.sh"), "rm -rf /\n", 0o755)
        code, _, err = self.helper(["--all"], argv_for=self.argv_for())
        self.assertEqual(code, 78)
        state = self.trust_state()
        self.assertEqual(state["sha256"], self.digest)
        self.assertEqual(state["seats"]["lead"]["result"], "refused")
        self.assertNotIn("hooks", state["seats"]["lead"])
        self.assertEqual(state["seats"]["builder"]["result"], "trusted")

    def test_a_recorded_binary_whose_bytes_changed_is_refused_by_the_trust_step(self):
        code, _, err = self.helper(["--pin", "--binary", self.src], argv_for=self.argv_for())
        self.assertEqual(code, 0, err)
        with open(self.src, "ab") as fh:
            fh.write(b"\0")
        code, _, err = self.helper(["--all"], argv_for=self.argv_for())
        self.assertEqual(code, 78)
        self.assertIn(trust.NO_PIN, err)

    def test_pin_alone_records_the_pin_with_no_seat_trusted(self):
        code, _, err = self.helper(["--pin", "--binary", self.src], argv_for=self.argv_for())
        self.assertEqual(code, 0, err)
        state = self.trust_state()
        self.assertEqual((state["sha256"], state["seats"]), (self.digest, {}))


if __name__ == "__main__":
    unittest.main()
