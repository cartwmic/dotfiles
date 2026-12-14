"""The seat model file (~/.config/agent-harness/seat-models.json): the `seat-models` command and the workflow loader that reads it.

The fixture is a copy of the live file as of 2026-12-09 (fixtures/seat-models.json). Every test works on a scratch copy: nothing here touches the real
~/.config. The command is run as a program (SEAT_MODELS_PATH set, or unset with HOME pointing at a scratch home), and the loader is run by node the way
the workflows import it, so the two are compared on the same bad files.

    python3 -m unittest discover -s tests/seat-models -v
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "dot_local/bin/executable_seat-models"
LOADER = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
FIXTURE = Path(__file__).resolve().parent / "fixtures/seat-models.json"
SEATS = ("main", "coordinator", "lead", "planner", "builder", "builder_small", "scout", "computer", "swarm_workers", "swarm_synthesis")
HAS_NODE = subprocess.run(["sh", "-c", "command -v node"], capture_output=True).returncode == 0


def run_cli(args, path=None, home=None, extra=None):
    """Run the command. path sets SEAT_MODELS_PATH; path=None unsets it, so the default ~/.config path under home is used.
    The log goes to /dev/null unless extra names SEAT_MODELS_LOG, so no test writes a real state folder.
    extra sets more variables; a value of None removes the variable."""
    env = {k: v for k, v in os.environ.items() if k not in ("SEAT_MODELS_PATH", "SEAT_MODELS_LOG", "HOME", "XDG_STATE_HOME")}
    env["SEAT_MODELS_LOG"] = os.devnull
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

    def test_an_entry_with_neither_effort_nor_thought_level_shows_a_dash_in_the_effort_column(self):
        # AGENT-218: effort_of falls back to "-" when the entry's options hold no effort option (a Pi entry's "thinking" is not read yet; CONTRACT.md records that gap).
        self.edited(lambda o: o["builder"].update(options=[{"id": "thinking", "value": "high"}]))
        r = run_cli(["show"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {line.split()[0]: line.split() for line in r.stdout.splitlines()[1:]}
        self.assertEqual(rows["builder"][:3], ["builder", "claude-haiku-5-5", "-"])
        r = run_cli(["get", "builder"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("effort=-", r.stdout.splitlines())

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

    def test_set_refuses_an_effort_that_is_not_a_level_and_writes_nothing(self):
        before = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "m", "--instance", "seat-lead", "--effort", "max", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--effort must be one of low, medium, high, xhigh", r.stderr)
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
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "seat-lead", "--effort", "max", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["outcome"], rec["exit"]), ("set", "refused", 1))
        self.assertIn("--effort must be one of", rec["reason"])
        self.assertIsNone(rec["from"])
        self.assertEqual(rec["to"]["effort"], "max")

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
                           env={**os.environ, "CASES": json.dumps([str(p) for p in paths])})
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
                           env={**os.environ, "SEAT_MODELS_PATH": str(self.file)})
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        want = load_fixture()["coordinator"]
        self.assertEqual(got["coordinator"], {"instanceId": want["instanceId"], "model": want["model"], "options": want["options"]})
        self.assertEqual(got["reviewers"], ["opus", "neon"])
        r = run_cli(["get", "coordinator", "--json"], self.file)
        self.assertEqual(json.loads(r.stdout), want)


if __name__ == "__main__":
    unittest.main()
