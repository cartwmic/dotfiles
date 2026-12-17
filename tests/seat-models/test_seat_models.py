"""The seat model file (~/.config/agent-harness/seat-models.json): the `seat-models` command and the workflow loader that reads it.

The fixture is a copy of the live file as of 2026-12-09 (fixtures/seat-models.json). Every test works on a scratch copy: nothing here touches the real
~/.config. The command is run as a program (SEAT_MODELS_PATH set, or unset with HOME pointing at a scratch home), and the loader is run by node the way
the workflows import it, so the two are compared on the same bad files.

    python3 -m unittest discover -s tests/seat-models -v
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "dot_local/bin/executable_seat-models"
LOADER = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
FIXTURE = Path(__file__).resolve().parent / "fixtures/seat-models.json"
# Test-edit (AGENT-41 run 4, Slice 3): the readers now take the Claude seat list from the seats policy. Every test points them at this repo copy,
# never the deployed ~/.local/share copy, which a kgate pod (or a machine before apply) may not have.
REPO_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
SEATS = ("main", "coordinator", "lead", "planner", "builder", "builder_small", "scout", "computer", "swarm_workers", "swarm_synthesis")
HAS_NODE = subprocess.run(["sh", "-c", "command -v node"], capture_output=True).returncode == 0


def run_cli(args, path=None, home=None, extra=None):
    """Run the command. path sets SEAT_MODELS_PATH; path=None unsets it, so the default ~/.config path under home is used.
    The log goes to /dev/null unless extra names SEAT_MODELS_LOG, so no test writes a real state folder.
    extra sets more variables; a value of None removes the variable."""
    env = {k: v for k, v in os.environ.items() if k not in ("SEAT_MODELS_PATH", "SEAT_MODELS_LOG", "HOME", "XDG_STATE_HOME")}
    env["SEAT_MODELS_LOG"] = os.devnull
    env["SEATS_POLICY_PATH"] = str(REPO_POLICY)  # Test-edit: hermetic, see REPO_POLICY
    if path is not None:
        env["SEAT_MODELS_PATH"] = str(path)
    if home is not None:
        env["HOME"] = str(home)
    for k, v in (extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return subprocess.run(["python3", str(CLI), *args], capture_output=True, text=True, env=env)


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class ScratchFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.file = self.dir / "seat-models.json"
        shutil.copy(FIXTURE, self.file)

    def write(self, obj):
        self.file.write_text(json.dumps(obj, indent=2), encoding="utf-8")

    def edited(self, change):
        obj = load_fixture()
        change(obj)
        self.write(obj)


class FixtureTest(unittest.TestCase):
    def test_the_fixture_has_every_seat_the_loader_needs_and_the_reviewers(self):
        obj = load_fixture()
        for seat in SEATS:
            self.assertIn(seat, obj, seat)
        self.assertEqual([r["name"] for r in obj["reviewers"]], ["opus", "neon"])

    def test_the_seed_the_chezmoi_apply_creates_is_this_fixture(self):
        seed = REPO / "dot_config/private_agent-harness/create_seat-models.json"
        self.assertEqual(seed.read_bytes(), FIXTURE.read_bytes())


class CommandTest(ScratchFile):
    def test_show_prints_one_row_per_seat_and_reviewer_with_the_five_columns(self):
        r = run_cli(["show"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0].split(), ["seat", "model", "effort", "instance", "harness"])
        self.assertEqual(len(lines), 1 + len(SEATS) + 2)
        rows = {line.split()[0]: line.split() for line in lines[1:]}
        self.assertEqual(rows["coordinator"], ["coordinator", "claude-opus-5-5", "medium", "coordinator", "claude-code"])
        self.assertEqual(rows["main"], ["main", "gemini-4-neon", "medium", "antigravity", "antigravity"])
        self.assertEqual(rows["reviewers.neon"], ["reviewers.neon", "gemini-4-neon", "medium", "antigravity", "antigravity"])

    def test_an_entry_without_its_harness_effort_option_is_refused_by_show_and_get(self):
        # Test-edit (AGENT-41 run 4, Slice 3): the old dash fallback (AGENT-218) cannot be reached by a valid table. Every harness a seat can run
        # on has an effort option, so a Claude builder whose options hold only "thinking" is refused, by both show and get.
        self.edited(lambda o: o["builder"].update(options=[{"id": "thinking", "value": "high"}]))
        r = run_cli(["show"], self.file)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("builder needs the effort option", r.stderr)
        r = run_cli(["get", "builder"], self.file)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("builder needs the effort option", r.stderr)

    def test_get_prints_key_value_lines_and_json_prints_the_files_own_object(self):
        r = run_cli(["get", "coordinator"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["model=claude-opus-5-5", "effort=medium", "instance=coordinator", "harness=claude-code",
                                                 "label=Opus 5.5 medium (via Claude Code)"])
        r = run_cli(["get", "coordinator", "--json"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), load_fixture()["coordinator"])

    def test_get_reads_a_reviewer_by_name(self):
        r = run_cli(["get", "reviewers.neon", "--json"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["name"], "neon")

    def test_a_seat_that_is_not_a_seat_or_reviewer_is_refused_with_the_list(self):
        for args in (["get", "nobody"], ["get", "reviewers.nobody"], ["set", "nobody", "--model", "m", "--instance", "i", "--effort", "low"]):
            with self.subTest(args):
                r = run_cli(args, self.file)
                self.assertEqual(r.returncode, 1, args)
                self.assertIn("seat-models: no ", r.stderr)
        self.assertEqual(load_fixture(), json.loads(self.file.read_text()))

    def test_set_writes_the_seat_keeps_the_old_file_as_bak_and_keeps_the_mode(self):
        self.file.chmod(0o600)
        original = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "xhigh", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(self.file.read_text())
        self.assertEqual(got["lead"]["model"], "claude-opus-5-5")
        self.assertEqual(got["lead"]["options"], [{"id": "effort", "value": "xhigh"}])
        self.assertEqual(got["lead"]["label"], "Test label")
        self.assertEqual(self.file.with_name("seat-models.json.bak").read_bytes(), original)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertEqual(run_cli(["check"], self.file).returncode, 0)

    def test_set_without_a_label_is_refused_when_the_model_effort_or_instance_would_change_and_writes_nothing(self):
        before = self.file.read_bytes()
        for args in (["--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "high"],    # model changes
                     ["--model", "claude-sonnet-5-5", "--instance", "seat-lead", "--effort", "xhigh"],  # effort changes
                     ["--model", "claude-sonnet-5-5", "--instance", "seat-builder", "--effort", "high"]):  # instance changes
            with self.subTest(args):
                r = run_cli(["set", "lead"] + args, self.file)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("would be stale: pass --label", r.stderr)
                self.assertEqual(self.file.read_bytes(), before)

    def test_set_without_a_label_is_fine_when_nothing_changes(self):
        r = run_cli(["set", "lead", "--model", "claude-sonnet-5-5", "--instance", "seat-lead", "--effort", "high"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text())["lead"], load_fixture()["lead"])

    def test_set_on_an_antigravity_seat_uses_thought_level_and_a_given_label_replaces_the_old_one(self):
        r = run_cli(["set", "main", "--model", "gemini-4-neon", "--instance", "antigravity", "--effort", "high", "--label", "Neon high"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        main = json.loads(self.file.read_text())["main"]
        self.assertEqual(main["options"], [{"id": "thought_level", "value": "high"}])
        self.assertEqual(main["label"], "Neon high")

    def test_set_refuses_an_effort_the_model_does_not_allow_and_writes_nothing(self):
        # Test-edit (AGENT-41 run 4, Slice 3): the hardcoded level list is gone. The policy's per-model list decides, and model "m" allows none.
        before = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "m", "--instance", "seat-lead", "--effort", "max", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn('effort "max" is not allowed on claude model m (allowed: none)', r.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(self.file.with_name("seat-models.json.bak").exists())

    def test_set_refuses_a_change_that_would_leave_the_file_invalid_and_writes_nothing(self):
        before = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "  ", "--instance", "seat-lead", "--effort", "low", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the change is refused, the file would not be valid: lead needs label, instanceId and model", r.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(self.file.with_name("seat-models.json.bak").exists())

    def test_set_refuses_to_change_a_file_that_is_already_invalid(self):
        self.edited(lambda o: o.pop("computer"))
        r = run_cli(["set", "lead", "--model", "m", "--instance", "seat-lead", "--effort", "low", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing or invalid: computer needs label, instanceId and model", r.stderr)

    def test_undo_puts_the_old_file_back_byte_for_byte_and_a_second_undo_goes_forward_again(self):
        original = self.file.read_bytes()
        self.assertEqual(run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "low", "--label", "Test label"], self.file).returncode, 0)
        changed = self.file.read_bytes()
        r = run_cli(["undo"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(run_cli(["undo"], self.file).returncode, 0)
        self.assertEqual(self.file.read_bytes(), changed)

    def test_undo_with_no_backup_is_refused(self):
        r = run_cli(["undo"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no backup to undo to", r.stderr)

    def test_undo_refuses_a_backup_that_would_not_load(self):
        self.file.with_name("seat-models.json.bak").write_text("{}", encoding="utf-8")
        before = self.file.read_bytes()
        r = run_cli(["undo"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("seat models file", r.stderr)
        self.assertEqual(self.file.read_bytes(), before)

    def test_undo_when_the_file_itself_is_missing_restores_the_backup_as_the_file(self):
        bak = self.file.with_name("seat-models.json.bak")
        shutil.copy(self.file, bak)
        self.file.unlink()
        r = run_cli(["undo"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text()), load_fixture())
        self.assertFalse(bak.exists())

    def test_check_says_ok_for_the_fixture_and_names_the_file_when_it_is_missing(self):
        r = run_cli(["check"], self.file)
        self.assertEqual((r.returncode, r.stdout.startswith("ok: ")), (0, True), r.stderr)
        self.file.unlink()
        r = run_cli(["check"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("seat models file %s is missing or invalid: cannot read or parse it" % self.file, r.stderr)

    def test_the_default_path_is_the_config_folder_under_home_when_no_override_is_set(self):
        home = self.dir / "home"
        (home / ".config/agent-harness").mkdir(parents=True)
        shutil.copy(FIXTURE, home / ".config/agent-harness/seat-models.json")
        r = run_cli(["show"], path=None, home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude-opus-5-5", r.stdout)
        r = run_cli(["check"], path=None, home=self.dir / "empty-home")
        self.assertEqual(r.returncode, 1)
        self.assertIn(str(self.dir / "empty-home/.config/agent-harness/seat-models.json"), r.stderr)


class LogTest(ScratchFile):
    """Every run adds one record to the log (design principle 14): the action, the seat, the models before and after, and the outcome.
    A test that finds no record fails, so removing the logging fails here."""

    def setUp(self):
        super().setUp()
        self.log = self.dir / "seat-models.jsonl"

    def run_logged(self, args):
        return run_cli(args, path=self.file, extra={"SEAT_MODELS_LOG": str(self.log)})

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_set_adds_one_record_with_the_seat_its_models_before_and_after_and_the_outcome(self):
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "medium", "--label", "Test label"])
        self.assertEqual(r.returncode, 0, r.stderr)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["seat"], rec["outcome"], rec["exit"]), ("set", "lead", "ok", 0))
        self.assertEqual(rec["from"], {"model": "claude-sonnet-5-5", "effort": "high", "instance": "seat-lead"})
        self.assertEqual(rec["to"], {"model": "claude-opus-5-5", "effort": "medium", "instance": "seat-lead"})
        self.assertTrue(rec["id"] and rec["utc"] and rec["duration_ms"] is not None)

    def test_a_refused_effort_adds_a_refused_record_with_the_reason(self):
        # Test-edit (AGENT-41 run 4, Slice 3): max is allowed on opus 5.5 now, so the refused value is one opus does not allow.
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "ultra", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["outcome"], rec["exit"]), ("set", "refused", 1))
        self.assertIn('effort "ultra" is not allowed on claude model claude-opus-5-5', rec["reason"])
        # Test-edit (AGENT-41 run 4, Slice 3): the policy refuses the effort after the table is read, so the record carries the seat's models
        # before the change, as the other refusals do. It used to be none, because the old level check ran before the table was read.
        self.assertEqual(rec["from"], {"model": "claude-sonnet-5-5", "effort": "high", "instance": "seat-lead"})
        self.assertEqual(rec["to"]["effort"], "ultra")

    def test_a_change_the_file_would_fail_on_is_refused_with_the_seats_models_before_it(self):
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "", "--effort", "high", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        [rec] = self.records()
        self.assertEqual(rec["outcome"], "refused")
        self.assertIn("the change is refused", rec["reason"])
        self.assertEqual(rec["from"]["model"], "claude-sonnet-5-5")

    def test_undo_adds_a_record_naming_the_two_files_it_swapped(self):
        self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "medium", "--label", "Test label"])
        r = self.run_logged(["undo"])
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = self.records()[-1]
        self.assertEqual((rec["action"], rec["outcome"], rec["from"], rec["to"]), ("undo", "ok", "seat-models.json", "seat-models.json.bak"))

    def test_show_get_and_check_each_add_a_record(self):
        for args in (["show"], ["get", "lead"], ["check"]):
            r = self.run_logged(args)
            self.assertEqual(r.returncode, 0, r.stderr)
        records = self.records()
        self.assertEqual([x["action"] for x in records], ["show", "get", "check"])
        self.assertEqual(records[1]["seat"], "lead")

    def test_a_bad_command_line_adds_a_usage_refusal(self):
        r = self.run_logged(["set", "lead"])  # no --model, --instance or --effort
        self.assertEqual(r.returncode, 2)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["outcome"], rec["exit"]), ("usage", "refused", 2))

    def test_a_log_that_cannot_be_written_does_not_change_the_change(self):
        r = run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "medium", "--label", "Test label"], path=self.file,
                    extra={"SEAT_MODELS_LOG": str(self.dir)})  # a folder cannot be opened as the log
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude-opus-5-5", self.file.read_text(encoding="utf-8"))

    def test_with_no_log_path_the_record_goes_under_the_state_folder(self):
        state = self.dir / "state"
        r = run_cli(["check"], path=self.file, home=self.dir / "home",
                    extra={"SEAT_MODELS_LOG": None, "XDG_STATE_HOME": str(state)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len((state / "agent-harness/seat-models.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_a_change_that_cannot_be_written_is_refused_with_an_error_record_and_the_file_is_unchanged(self):
        before = self.file.read_bytes()
        # the backup is a link into a folder that does not exist, so the copy to it fails and the change stops before the file
        (self.dir / "seat-models.json.bak").symlink_to(self.dir / "missing" / "backup.json")
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "medium", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.file.read_bytes(), before)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["outcome"], rec["exit"]), ("set", "error", 1))


class ValidationTest(ScratchFile):
    """Each bad file is refused by `check` with the reason the loader gives. The loader's own cases are in LoaderAgreementTest."""

    def test_check_refuses_each_kind_of_bad_file_with_its_reason(self):
        cases = {
            "a seat with no model": (lambda o: o["coordinator"].pop("model"), "coordinator needs label, instanceId and model"),
            "options that are not an array": (lambda o: o["lead"].update(options="high"), "lead.options must be an array of { id, value }"),
            "a duplicate reviewer name": (lambda o: o["reviewers"].append(dict(o["reviewers"][0])), "reviewers[2].name opus is used twice"),
            "a reviewer name with a capital": (lambda o: o["reviewers"][0].update(name="Opus"), "reviewers[0].name must be lowercase letters, digits or dashes"),
            "no reviewers": (lambda o: o.update(reviewers=[]), "reviewers must list at least one reviewer"),
            "a seat that is missing": (lambda o: o.pop("swarm_synthesis"), "swarm_synthesis needs label, instanceId and model"),
            "an option value that is a number": (lambda o: o["lead"]["options"].append({"id": "x", "value": 3}),
                                                 'lead.options entry must be { id: text, value: text or boolean }, got {"id":"x","value":3}'),
        }
        for what, (change, reason) in cases.items():
            with self.subTest(what):
                self.edited(change)
                r = run_cli(["check"], self.file)
                self.assertEqual(r.returncode, 1, what)
                self.assertIn(reason, r.stderr)
                self.setUp()

    def test_the_top_level_must_be_an_object(self):
        self.file.write_text("[]", encoding="utf-8")
        r = run_cli(["check"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the top level must be an object", r.stderr)


@unittest.skipUnless(HAS_NODE, "node not installed")
class LoaderAgreementTest(ScratchFile):
    """The workflow loader (node, the way the workflows import it) and `seat-models check` agree on every bad file, reason for reason."""

    LOAD = ("import { loadSeatModels } from %s;\n"
            "const paths = JSON.parse(process.env.CASES);\n"
            "const out = paths.map(p => { process.env.SEAT_MODELS_PATH = p; try { loadSeatModels(); return 'ok'; } catch (e) { return String(e.message); } });\n"
            "console.log(JSON.stringify(out));\n") % json.dumps(str(LOADER))

    def loader_messages(self, paths):
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", self.LOAD], capture_output=True, text=True,
                           env={**os.environ, "CASES": json.dumps([str(p) for p in paths]), "SEATS_POLICY_PATH": str(REPO_POLICY)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_the_loader_and_check_give_the_same_reason_for_each_bad_file(self):
        bad = {
            "good": lambda o: None,
            "a missing key": lambda o: o.pop("computer"),
            "options not an array": lambda o: o["lead"].update(options={"id": "effort"}),
            "a duplicate reviewer": lambda o: o["reviewers"].append(dict(o["reviewers"][1])),
            "a bad reviewer name": lambda o: o["reviewers"][1].update(name="neon!"),
            "a blank label": lambda o: o["main"].update(label="  "),
            "an option with no id": lambda o: o["planner"]["options"].append({"id": "", "value": "x"}),
            "a boolean option value": lambda o: o["planner"]["options"].append({"id": "flag", "value": True}),
            "no reviewers": lambda o: o.update(reviewers=[]),
            "a reviewer with no name": lambda o: o["reviewers"][0].pop("name"),
        }
        paths, reasons = [], []
        for name, change in bad.items():
            obj = load_fixture()
            change(obj)
            p = self.dir / ("case-%d.json" % len(paths))
            p.write_text(json.dumps(obj), encoding="utf-8")
            paths.append(p)
            reasons.append(name)
        loader = self.loader_messages(paths)
        for name, p, got in zip(reasons, paths, loader):
            with self.subTest(name):
                cli = run_cli(["check"], p)
                if got == "ok":
                    self.assertEqual(cli.returncode, 0, cli.stderr)
                    continue
                prefix = "seat models file %s is missing or invalid: " % p
                suffix = ". Run: seat-models check"
                self.assertTrue(got.startswith(prefix) and got.endswith(suffix), got)
                reason = got[len(prefix):-len(suffix)]
                self.assertEqual(cli.returncode, 1, cli.stderr)
                self.assertEqual(cli.stderr.strip(), "seat-models: " + prefix + reason)

    def test_the_loader_refuses_a_missing_file_and_names_the_file_and_the_check_command(self):
        missing = self.dir / "nope.json"
        got = self.loader_messages([missing])[0]
        self.assertIn("seat models file %s is missing or invalid" % missing, got)
        self.assertIn("seat-models check", got)

    def test_the_loader_refuses_a_file_missing_a_required_key(self):
        self.edited(lambda o: o.pop("swarm_workers"))
        got = self.loader_messages([self.file])[0]
        self.assertIn("swarm_workers needs label, instanceId and model", got)
        self.assertIn(str(self.file), got)

    def test_the_loader_returns_what_the_file_says_for_the_coordinator_and_the_reviewers(self):
        script = ("import { loadSeatModels, modelOf } from %s;\n"
                  "const m = loadSeatModels();\n"
                  "console.log(JSON.stringify({ coordinator: modelOf(m.coordinator), reviewers: m.reviewers.map(r => r.name) }));\n") % json.dumps(str(LOADER))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True,
                           env={**os.environ, "SEAT_MODELS_PATH": str(self.file), "SEATS_POLICY_PATH": str(REPO_POLICY)})
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        want = load_fixture()["coordinator"]
        self.assertEqual(got["coordinator"], {"instanceId": want["instanceId"], "model": want["model"], "options": want["options"]})
        self.assertEqual(got["reviewers"], ["opus", "neon"])
        r = run_cli(["get", "coordinator", "--json"], self.file)
        self.assertEqual(json.loads(r.stdout), want)


def as_codex(obj, seat):
    """Test-edit (AGENT-41 run 4, Slice 3): a dedicated Codex route needs a Codex model (gpt-6.3-astra) and reasoningEffort. The fixture's
    Claude model and effort option are refused on a Codex route now, so the Codex positive cases set both."""
    obj[seat].update(instanceId="seat-%s-codex" % seat, model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "high"}])


@unittest.skipUnless(HAS_NODE, "node not installed")
class DedicatedRouteAgreementTest(ScratchFile):
    """AGENT-41 run 4, Slice 3: the command and the workflow loader refuse the same dedicated Codex routes, reason for reason. A dedicated
    route may sit only on its own seat (lead or builder), and only while codex is on. Policies are scratch copies of the repo's seats.json."""

    @classmethod
    def setUpClass(cls):
        cls.policies = tempfile.TemporaryDirectory(prefix="seat-dedicated-")
        policy = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text(encoding="utf-8"))
        cls.off = Path(cls.policies.name) / "seats-off.json"
        cls.off.write_text(json.dumps(policy), encoding="utf-8")
        policy["t3_adapters"]["codex"]["enabled"] = True
        cls.on = Path(cls.policies.name) / "seats-on.json"
        cls.on.write_text(json.dumps(policy), encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.policies.cleanup()

    def loader_says(self, path, policy):
        script = ("import { loadSeatModels } from %s;\n"
                  "try { loadSeatModels(); console.log('ok'); } catch (e) { console.log(String(e.message)); }\n") % json.dumps(str(LOADER))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True,
                           env={**os.environ, "SEAT_MODELS_PATH": str(path), "SEATS_POLICY_PATH": str(policy)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    CASES = (
        ("both routes on their own seats, codex on", "on",
         lambda o: (as_codex(o, "lead"), as_codex(o, "builder")), None),
        ("the lead route while codex is off", "off",
         lambda o: o["lead"].update(instanceId="seat-lead-codex"),
         "lead points to seat-lead-codex, which is not a route (retired, its harness is disabled, or its seat is not listed)"),
        ("the builder route on builder_small", "on",
         lambda o: o["builder_small"].update(instanceId="seat-builder-codex"),
         "builder_small points to seat-builder-codex, the dedicated builder route; only builder may use it"),
        ("the lead route on a reviewer", "on",
         lambda o: o["reviewers"][0].update(instanceId="seat-lead-codex"),
         "reviewers[0] points to seat-lead-codex, the dedicated lead route; only lead may use it"),
        ("a retired codex-seat id on lead", "on",
         lambda o: o["lead"].update(instanceId="codex-seat-lead"),
         "lead points to codex-seat-lead, which is not a route (retired, its harness is disabled, or its seat is not listed)"),
        ("a dedicated-shaped id on an unlisted seat", "on",
         lambda o: o["scout"].update(instanceId="seat-scout-codex"),
         "scout points to seat-scout-codex, which is not a route (retired, its harness is disabled, or its seat is not listed)"),
    )

    def test_the_command_and_the_loader_give_the_same_answer_for_each_dedicated_route_case(self):
        for name, which, change, reason in self.CASES:
            with self.subTest(name):
                policy = self.on if which == "on" else self.off
                obj = load_fixture()
                change(obj)
                p = self.dir / "case.json"
                p.write_text(json.dumps(obj), encoding="utf-8")
                cli = run_cli(["check"], p, extra={"SEATS_POLICY_PATH": str(policy)})
                got = self.loader_says(p, policy)
                if reason is None:
                    self.assertEqual(got, "ok")
                    self.assertEqual(cli.returncode, 0, cli.stderr)
                    continue
                prefix = "seat models file %s is missing or invalid: " % p
                self.assertEqual(got, prefix + reason + ". Run: seat-models check")
                self.assertEqual(cli.returncode, 1, cli.stderr)
                self.assertEqual(cli.stderr.strip(), "seat-models: " + prefix + reason)

    def test_get_reports_codex_for_a_dedicated_route_only_while_codex_is_on(self):
        self.edited(lambda o: as_codex(o, "lead"))
        on = run_cli(["get", "lead"], self.file, extra={"SEATS_POLICY_PATH": str(self.on)})
        self.assertEqual(on.returncode, 0, on.stderr)
        self.assertIn("harness=codex", on.stdout.splitlines())
        off = run_cli(["get", "lead"], self.file, extra={"SEATS_POLICY_PATH": str(self.off)})
        self.assertEqual(off.returncode, 1, off.stdout)
        self.assertIn("is not a route", off.stderr)


def loader_says(path, policy):
    """The workflow loader's answer for a table file under a policy: 'ok' or the thrown message."""
    script = ("import { loadSeatModels } from %s;\n"
              "try { loadSeatModels(); console.log('ok'); } catch (e) { console.log(String(e.message)); }\n") % json.dumps(str(LOADER))
    r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True,
                       env={**os.environ, "SEAT_MODELS_PATH": str(path), "SEATS_POLICY_PATH": str(policy)})
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def loader_says_many(pairs):
    """The workflow loader's ordered answers for (path, policy) pairs in one real Node invocation."""
    items = [(str(path), str(policy)) for path, policy in pairs]
    script = (
        'import * as fs from "node:fs";\n'
        "import { loadSeatModels } from %s;\n"
        'const cases = JSON.parse(fs.readFileSync(0, "utf8"));\n'
        'if (!Array.isArray(cases)) throw new Error("expected cases array");\n'
        "const out = cases.map(([seatPath, policyPath], index) => {\n"
        "  process.env.SEAT_MODELS_PATH = seatPath;\n"
        "  process.env.SEATS_POLICY_PATH = policyPath;\n"
        "  let result;\n"
        '  try { loadSeatModels(); result = "ok"; } catch (e) { result = String(e.message); }\n'
        "  return { index, path: seatPath, policy: policyPath, result };\n"
        "});\n"
        "console.log(JSON.stringify(out));\n"
    ) % json.dumps(str(LOADER))
    env = {k: v for k, v in os.environ.items() if k not in ("SEAT_MODELS_PATH", "SEATS_POLICY_PATH")}
    r = subprocess.run(
        ["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script],
        input=json.dumps(items),
        capture_output=True,
        text=True,
        env=env,
    )
    if r.returncode != 0:
        raise AssertionError("node loader exited with %d: %s" % (r.returncode, r.stderr))
    try:
        rows = json.loads(r.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError("malformed loader output (%s): stdout=%r stderr=%r" % (exc, r.stdout, r.stderr)) from exc
    if not isinstance(rows, list) or len(rows) != len(items):
        got_len = len(rows) if isinstance(rows, list) else type(rows).__name__
        raise AssertionError("expected %d loader results, got %s: %r" % (len(items), got_len, r.stdout))
    results = []
    for i, ((expected_path, expected_policy), row) in enumerate(zip(items, rows, strict=True)):
        if not isinstance(row, dict):
            raise AssertionError("loader result %d is not an object: %r" % (i, row))
        if row.get("index") != i or row.get("path") != expected_path or row.get("policy") != expected_policy:
            raise AssertionError("loader result %d mismatch for %r: %r" % (i, (expected_path, expected_policy), row))
        result = row.get("result")
        if not isinstance(result, str):
            raise AssertionError("loader result %d missing string result: %r" % (i, row))
        results.append(result)
    return results


def adapter_on(harness, drop=(), **changes):
    """A policy change: the harness's adapter is enabled, takes `changes`, and loses the keys in `drop` (an absent key, not a null one)."""
    def change(policy):
        adapter = policy["t3_adapters"][harness]
        adapter["enabled"] = True
        adapter.update(changes)
        for key in drop:
            adapter.pop(key)
    return change


@unittest.skipUnless(HAS_NODE, "node not installed")
class SharedCorpusTest(ScratchFile):
    """AGENT-41 run 4, Slice 3 (amended.md lines 99-112). One corpus, run through the command (`check`) and the workflow loader: each table
    must get the same validity and the same first reason from both. Policies are scratch copies of the repo's seats.json: codex off, codex
    on, and codex on for a platform the route does not run on."""

    @classmethod
    def setUpClass(cls):
        cls.policies = tempfile.TemporaryDirectory(prefix="seat-corpus-")
        base = json.loads((REPO / "dot_local/share/agent-harness/seats/seats.json").read_text(encoding="utf-8"))
        cls.paths = {}
        for name, change in (
            ("off", lambda p: None),
            ("on", lambda p: p["t3_adapters"]["codex"].update(enabled=True)),
            ("wrong-platform", lambda p: p["t3_adapters"]["codex"].update(enabled=True, os=["nowhere"])),
            ("agy-on", lambda p: p["t3_adapters"]["antigravity"].update(enabled=True)),
            ("pi-on", lambda p: p["t3_adapters"]["pi"].update(enabled=True)),
            # Lead item (b.2): the template generates nothing for an empty os list, an absent driver or a missing seat_env.
            ("agy-empty-os", adapter_on("antigravity", os=[])),
            ("agy-no-driver", adapter_on("antigravity", drop=("driver",))),
            ("agy-no-seat-env", adapter_on("antigravity", seat_env=None)),
            ("pi-empty-os", adapter_on("pi", os=[])),
            ("pi-no-driver", adapter_on("pi", drop=("driver",))),
            ("codex-empty-os", adapter_on("codex", os=[])),
            ("codex-no-driver", adapter_on("codex", drop=("driver",))),
        ):
            policy = json.loads(json.dumps(base))
            change(policy)
            path = Path(cls.policies.name) / ("seats-%s.json" % name)
            path.write_text(json.dumps(policy), encoding="utf-8")
            cls.paths[name] = path

    @classmethod
    def tearDownClass(cls):
        cls.policies.cleanup()

    NOT_A_ROUTE = "which is not a route (retired, its harness is disabled, or its seat is not listed)"
    EFFORTS_SONNET = 'effort "ultra" is not allowed on claude model claude-sonnet-5-5 (allowed: low, medium, high, xhigh, max, ultrathink)'

    CASES = (
        ("the default table, codex off", "off", lambda o: None, None),
        ("both dedicated routes on their own seats, codex on", "on",
         lambda o: (as_codex(o, "lead"), as_codex(o, "builder")), None),
        ("an unrelated key is kept and the table stays valid", "off", lambda o: o.update(note="kept"), None),
        ("no version", "off", lambda o: o.pop("version"), "version must be 1"),
        ("version 2", "off", lambda o: o.update(version=2), "version must be 1"),
        ("the singular reviewer key", "off", lambda o: o.update(reviewer=o.pop("reviewers")[0]),
         "reviewer is not a key: list the reviewers in the reviewers array"),
        ("a malformed seat", "off", lambda o: o["lead"].pop("model"), "lead needs label, instanceId and model"),
        ("an unknown instance", "off", lambda o: o["lead"].update(instanceId="bogus-thing"),
         "lead points to bogus-thing, which is not a known instance"),
        ("a seat-* typo is not read as Claude", "off", lambda o: o["lead"].update(instanceId="seat-leed"),
         "lead points to seat-leed, which is not a known instance"),
        ("a retired codex-seat id", "on", lambda o: o["lead"].update(instanceId="codex-seat-lead"),
         "lead points to codex-seat-lead, " + NOT_A_ROUTE),
        ("a dedicated route while codex is off", "off", lambda o: o["lead"].update(instanceId="seat-lead-codex"),
         "lead points to seat-lead-codex, " + NOT_A_ROUTE),
        ("a dedicated route on a platform it does not run on", "wrong-platform", lambda o: o["lead"].update(instanceId="seat-lead-codex"),
         "lead points to seat-lead-codex, which does not run on linux (its harness runs on nowhere)"),
        ("a dedicated route on another seat", "on", lambda o: o["builder_small"].update(instanceId="seat-builder-codex"),
         "builder_small points to seat-builder-codex, the dedicated builder route; only builder may use it"),
        ("a reviewer on a dedicated route", "on", lambda o: o["reviewers"][0].update(instanceId="seat-lead-codex"),
         "reviewers[0] points to seat-lead-codex, the dedicated lead route; only lead may use it"),
        # Lead ruling (AGENT-41 run 4): own-seat-only applies to the two Codex routes, and to nothing else. Both directions are refused.
        ("seat-lead-codex on the builder seat, codex on", "on",
         lambda o: o["builder"].update(instanceId="seat-lead-codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "builder points to seat-lead-codex, the dedicated lead route; only lead may use it"),
        ("seat-builder-codex on the lead seat, codex on", "on",
         lambda o: o["lead"].update(instanceId="seat-builder-codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "lead points to seat-builder-codex, the dedicated builder route; only builder may use it"),
        ("a wrong effort on a seat", "off", lambda o: o["lead"]["options"].__setitem__(0, {"id": "effort", "value": "ultra"}),
         "lead " + EFFORTS_SONNET),
        ("a wrong effort on a reviewer", "off", lambda o: o["reviewers"][0]["options"].__setitem__(0, {"id": "effort", "value": "ultra"}),
         'reviewers[0] effort "ultra" is not allowed on claude model claude-opus-5-5 (allowed: low, medium, high, xhigh, max, ultrathink)'),
        ("a model missing from the effort map", "off", lambda o: o["builder"].update(model="claude-unlisted-9"),
         'builder effort "xhigh" is not allowed on claude model claude-unlisted-9 (allowed: none)'),
        ("the effort option is missing", "off", lambda o: o["lead"].update(options=[]), "lead needs the effort option"),
        # Generated prefix routes (antigravity agy-seat-, pi pi-seat-): admitted only while the adapter is on and the seat is generated.
        ("an antigravity-shaped id while its adapter is off", "off", lambda o: o["lead"].update(instanceId="agy-seat-lead"),
         "lead points to agy-seat-lead, " + NOT_A_ROUTE),
        ("an antigravity-shaped id for a seat that does not exist", "agy-on", lambda o: o["lead"].update(instanceId="agy-seat-nobody"),
         "lead points to agy-seat-nobody, " + NOT_A_ROUTE),
        ("an antigravity-shaped id for a variant", "agy-on", lambda o: o["builder_small"].update(instanceId="agy-seat-builder_small"),
         "builder_small points to agy-seat-builder_small, " + NOT_A_ROUTE),
        ("a generated antigravity route with its own effort option", "agy-on",
         lambda o: o["lead"].update(instanceId="agy-seat-lead", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]), None),
        ("a pi-shaped id for a seat that does not exist, pi on", "pi-on", lambda o: o["lead"].update(instanceId="pi-seat-nobody"),
         "lead points to pi-seat-nobody, " + NOT_A_ROUTE),
        ("a pi-shaped id while its adapter is off", "off", lambda o: o["lead"].update(instanceId="pi-seat-lead"),
         "lead points to pi-seat-lead, " + NOT_A_ROUTE),
        # Codex model and option: a stale or non-Codex model is refused after the option and its value (plan order).
        ("a stale codex model on a dedicated route", "on",
         lambda o: o["lead"].update(instanceId="seat-lead-codex", model="gpt-5.5-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "lead model gpt-5.5-astra is not a current codex model"),
        ("a claude model on a dedicated codex route", "on",
         lambda o: o["lead"].update(instanceId="seat-lead-codex", model="claude-sonnet-5-5", options=[{"id": "reasoningEffort", "value": "high"}]),
         "lead model claude-sonnet-5-5 is not a current codex model"),
        ("a codex route with the claude effort option", "on",
         lambda o: o["lead"].update(instanceId="seat-lead-codex", model="gpt-6.3-astra", options=[{"id": "effort", "value": "high"}]),
         "lead needs the reasoningEffort option"),
        ("a codex route with a value codex does not allow", "on",
         lambda o: o["lead"].update(instanceId="seat-lead-codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "ultra"}]),
         'lead effort "ultra" is not allowed on codex (allowed: low, medium, high, xhigh, max)'),
        ("a dedicated route named for a variant", "on",
         lambda o: o["builder_small"].update(instanceId="seat-builder_small-codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "builder_small points to seat-builder_small-codex, " + NOT_A_ROUTE),
        ("plain codex Main with a current model", "off",
         lambda o: o["main"].update(instanceId="codex", model="gpt-6.3-astra", label="GPT 6.3 Astra high", options=[{"id": "reasoningEffort", "value": "high"}]),
         None),
        ("plain codex Main with a stale model", "off",
         lambda o: o["main"].update(instanceId="codex", model="gpt-5.5-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "main model gpt-5.5-astra is not a current codex model"),
        # Lead item (b.2): the template generates nothing for an empty os list, an absent driver, a missing seat_env, a variant or an unlisted
        # role. Each is refused with the same first reason from both readers.
        ("an antigravity-shaped id with an empty os list", "agy-empty-os",
         lambda o: o["lead"].update(instanceId="agy-seat-lead", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]),
         "lead points to agy-seat-lead, " + NOT_A_ROUTE),
        ("a pi-shaped id with an empty os list", "pi-empty-os", lambda o: o["lead"].update(instanceId="pi-seat-lead"),
         "lead points to pi-seat-lead, " + NOT_A_ROUTE),
        ("a dedicated codex route with an empty os list", "codex-empty-os", lambda o: as_codex(o, "lead"),
         "lead points to seat-lead-codex, " + NOT_A_ROUTE),
        ("an antigravity-shaped id with no driver", "agy-no-driver",
         lambda o: o["lead"].update(instanceId="agy-seat-lead", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]),
         "lead points to agy-seat-lead, " + NOT_A_ROUTE),
        ("a pi-shaped id with no driver", "pi-no-driver", lambda o: o["lead"].update(instanceId="pi-seat-lead"),
         "lead points to pi-seat-lead, " + NOT_A_ROUTE),
        ("a dedicated codex route with no driver", "codex-no-driver", lambda o: as_codex(o, "lead"),
         "lead points to seat-lead-codex, " + NOT_A_ROUTE),
        ("an antigravity-shaped id with no seat_env", "agy-no-seat-env",
         lambda o: o["lead"].update(instanceId="agy-seat-lead", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]),
         "lead points to agy-seat-lead, " + NOT_A_ROUTE),
        ("an antigravity-shaped id for the unlisted chat role", "agy-on",
         lambda o: o["lead"].update(instanceId="agy-seat-homelab-chat", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]),
         "lead points to agy-seat-homelab-chat, " + NOT_A_ROUTE),
        ("an antigravity-shaped id for the unlisted coordinator role", "agy-on",
         lambda o: o["lead"].update(instanceId="agy-seat-coordinator", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]),
         "lead points to agy-seat-coordinator, " + NOT_A_ROUTE),
        ("a hand-made antigravity id stays valid with an empty os list", "agy-empty-os",
         lambda o: o["lead"].update(instanceId="antigravity", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]), None),
    )

    def test_the_command_and_the_loader_agree_on_every_case(self):
        prepared = []
        for idx, (name, which, change, reason) in enumerate(self.CASES):
            obj = load_fixture()
            change(obj)
            path = self.dir / ("case-%02d.json" % idx)
            path.write_text(json.dumps(obj), encoding="utf-8")
            prepared.append((name, path, self.paths[which], reason))
        loader_results = loader_says_many([(path, policy) for _, path, policy, _ in prepared])
        self.assertEqual(len(loader_results), len(self.CASES))
        for (name, path, policy, reason), got in zip(prepared, loader_results, strict=True):
            with self.subTest(name):
                cli = run_cli(["check"], path, extra={"SEATS_POLICY_PATH": str(policy)})
                if reason is None:
                    self.assertEqual((got, cli.returncode), ("ok", 0), cli.stderr)
                    continue
                prefix = "seat models file %s is missing or invalid: " % path
                self.assertEqual(got, prefix + reason + ". Run: seat-models check")
                self.assertEqual(cli.returncode, 1, cli.stderr)
                self.assertEqual(cli.stderr.strip(), "seat-models: " + prefix + reason)

    def test_effort_of_reads_reasoningEffort_for_a_codex_route(self):
        self.edited(lambda o: as_codex(o, "lead"))
        r = run_cli(["get", "lead"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["on"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("effort=high", r.stdout.splitlines())
        self.assertIn("harness=codex", r.stdout.splitlines())

    def test_the_seed_main_reports_antigravity_and_its_thought_level(self):
        # Seed regression: the table the chezmoi apply creates runs Main on Antigravity with thought_level.
        r = run_cli(["get", "main"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["off"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("harness=antigravity", r.stdout.splitlines())
        self.assertIn("effort=medium", r.stdout.splitlines())

    def test_plain_codex_main_reports_codex_and_its_reasoningEffort_with_codex_off(self):
        # The real plain Codex Main option (hand-made instance `codex`). It does not need the dedicated-route flag. The installed copy of
        # seat-models (dated Dec 10) reports this same row as harness=claude-code and effort=-; this asserts the worktree reader.
        self.edited(lambda o: o["main"].update(instanceId="codex", model="gpt-6.3-astra", label="GPT 6.3 Astra high",
                                              options=[{"id": "reasoningEffort", "value": "high"}]))
        r = run_cli(["get", "main"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["off"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("harness=codex", r.stdout.splitlines())
        self.assertIn("effort=high", r.stdout.splitlines())

    def test_set_writes_the_harness_option_id(self):
        r = run_cli(["set", "lead", "--model", "claude-sonnet-5-5", "--instance", "seat-lead", "--effort", "xhigh",
                     "--label", "Sonnet 5.5 xhigh (via Claude Code)"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["off"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["lead"]["options"], [{"id": "effort", "value": "xhigh"}])
        r = run_cli(["set", "main", "--model", "gemini-4-neon", "--instance", "antigravity", "--effort", "high",
                     "--label", "Gemini 4 Neon high"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["off"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["main"]["options"], [{"id": "thought_level", "value": "high"}])

    def test_set_refuses_to_introduce_or_retarget_a_codex_route(self):
        for seat, instance in (("lead", "seat-lead-codex"), ("builder", "seat-builder-codex"), ("lead", "seat-builder-codex"),
                               ("builder", "seat-lead-codex"), ("builder_small", "seat-builder-codex")):
            with self.subTest(seat=seat, instance=instance):
                before = self.file.read_bytes()
                r = run_cli(["set", seat, "--model", "gpt-6.3-astra", "--instance", instance, "--effort", "high", "--label", "GPT 6.3 Astra high"],
                            self.file, extra={"SEATS_POLICY_PATH": str(self.paths["on"])})
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("Codex route", r.stderr)
                self.assertEqual(self.file.read_bytes(), before)

    def test_set_moves_a_codex_seat_back_to_an_ordinary_provider(self):
        self.edited(lambda o: o["lead"].update(instanceId="seat-lead-codex", model="gpt-6.3-astra", label="GPT 6.3 Astra high (via Codex)",
                                              options=[{"id": "reasoningEffort", "value": "high"}]))
        r = run_cli(["set", "lead", "--model", "claude-sonnet-5-5", "--instance", "seat-lead", "--effort", "high",
                     "--label", "Sonnet 5.5 high (via Claude Code)"], self.file, extra={"SEATS_POLICY_PATH": str(self.paths["on"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["lead"]["instanceId"], "seat-lead")


NOT_A_ROUTE_REASON = "which is not a route (retired, its harness is disabled, or its seat is not listed)"


@unittest.skipUnless(HAS_NODE, "node not installed")
class OneRevisionPerLoadTest(ScratchFile):
    """Lead item (b.1): the workflow loader reads seats.json once per load. Here the policy file changes after its first read (every later
    read gets the later revision). A load must answer from the first revision alone, and read the file once."""

    SWAP = ("import fs from 'node:fs';\n"
            "import { syncBuiltinESMExports } from 'node:module';\n"
            "import { loadSeatModels } from %s;\n"
            "const policy = process.env.SEATS_POLICY_PATH;\n"
            "const later = process.env.LATER_POLICY_PATH;\n"
            "const real = fs.readFileSync;\n"
            "let reads = 0;\n"
            "fs.readFileSync = function (p, ...rest) {\n"
            "  if (p !== policy) return real.call(fs, p, ...rest);\n"
            "  reads += 1;\n"
            "  return real.call(fs, reads === 1 ? policy : later, ...rest);\n"
            "};\n"
            "syncBuiltinESMExports();\n"
            "let outcome;\n"
            "try { loadSeatModels(); outcome = 'ok'; } catch (e) { outcome = String(e.message); }\n"
            "console.log(JSON.stringify({ outcome, reads }));\n") % json.dumps(str(LOADER))

    def setUp(self):
        super().setUp()
        base = json.loads(REPO_POLICY.read_text(encoding="utf-8"))
        on = json.loads(json.dumps(base))
        on["t3_adapters"]["codex"]["enabled"] = True
        stale = json.loads(json.dumps(on))
        stale["t3_adapters"]["codex"]["hidden_models"] = ["gpt-5.5-astra"]
        self.revisions = {}
        for name, policy in (("off", base), ("on", on), ("stale", stale)):
            path = self.dir / ("seats-%s.json" % name)
            path.write_text(json.dumps(policy), encoding="utf-8")
            self.revisions[name] = path

    def load_across_revisions(self, first, later):
        self.edited(lambda o: as_codex(o, "lead"))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", self.SWAP], capture_output=True,
                           text=True, env={**os.environ, "SEAT_MODELS_PATH": str(self.file), "SEATS_POLICY_PATH": str(first),
                                           "LATER_POLICY_PATH": str(later)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_load_answers_from_the_revision_it_read_first_when_the_file_changes_after_it(self):
        # The first revision admits the dedicated lead route with a current model. The later one lists no current Codex model.
        got = self.load_across_revisions(self.revisions["on"], self.revisions["stale"])
        self.assertEqual(got, {"outcome": "ok", "reads": 1})

    def test_a_load_refuses_on_the_first_revision_even_when_a_later_one_would_admit_the_route(self):
        got = self.load_across_revisions(self.revisions["off"], self.revisions["on"])
        self.assertEqual(got["reads"], 1)
        self.assertIn("lead points to seat-lead-codex, " + NOT_A_ROUTE_REASON, got["outcome"])


class OneReadPerCommandTest(ScratchFile):
    """Lead item (b.1): the command reads seats.json once per command. Run in-process, so the reads can be counted: the second revision would
    give a different answer, so a command that read twice could print a mixed one."""

    def policies(self):
        on = json.loads(REPO_POLICY.read_text(encoding="utf-8"))
        on["t3_adapters"]["codex"]["enabled"] = True
        return on, json.loads(REPO_POLICY.read_text(encoding="utf-8"))

    def run_counted(self, argv, revisions):
        loader = importlib.machinery.SourceFileLoader("seat_models_cli", str(CLI))
        spec = importlib.util.spec_from_loader("seat_models_cli", loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)
        reads = []

        def read_policy():  # the command's one read of the policy: its object and the digest of the same bytes
            reads.append(1)
            return revisions[min(len(reads), len(revisions)) - 1], "stub-digest-%d" % len(reads)

        cli.read_policy = read_policy
        out, err = io.StringIO(), io.StringIO()
        env = {"SEAT_MODELS_PATH": str(self.file), "SEAT_MODELS_LOG": os.devnull}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.dict(os.environ, env):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue(), len(reads)

    def test_get_reads_the_policy_once_and_answers_from_that_read(self):
        on, off = self.policies()
        self.edited(lambda o: as_codex(o, "lead"))
        code, out, err, reads = self.run_counted(["get", "lead"], [on, off])
        self.assertEqual((code, reads), (0, 1), err)
        self.assertIn("harness=codex", out.splitlines())

    def test_show_and_check_read_the_policy_once(self):
        on, off = self.policies()
        for argv in (["show"], ["check"]):
            with self.subTest(argv=argv):
                code, _, err, reads = self.run_counted(argv, [on, off])
                self.assertEqual((code, reads), (0, 1), err)


@unittest.skipUnless(HAS_NODE, "node not installed")
class HandMadeAgreementTest(unittest.TestCase):
    """Lead item (b.2) and the HAND_MADE comment: the command and the loader hold the same hand-made instance ids, each with its harness."""

    def test_the_command_and_the_loader_hold_the_same_hand_made_ids(self):
        spec = importlib.util.spec_from_file_location("seat_policy", REPO / "dot_local/share/agent-harness/seats/seat_policy.py")
        seat_policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(seat_policy)
        script = ("import { HAND_MADE } from %s;\n"
                  "console.log(JSON.stringify(Object.fromEntries(HAND_MADE)));\n") % json.dumps(str(LOADER))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), seat_policy.HAND_MADE)


class FixtureModelsTest(unittest.TestCase):
    """The original fixture runs Haiku at xhigh on builder, builder_small, scout and swarm_workers, and the command accepts it."""

    def test_the_fixture_runs_haiku_at_xhigh_on_builder_builder_small_scout_and_swarm_workers(self):
        obj = load_fixture()
        for seat in ("builder", "builder_small", "scout", "swarm_workers"):
            self.assertEqual((obj[seat]["model"], obj[seat]["options"]), ("claude-haiku-5-5", [{"id": "effort", "value": "xhigh"}]), seat)
        self.assertEqual(obj["swarm_workers"]["instanceId"], "seat-scout")
        r = run_cli(["check"], FIXTURE)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
