"""The seat model file (~/.config/agent-harness/seat-models.json): the `seat-models` command and the workflow loader that reads it.

The fixture matches the current seed (fixtures/seat-models.json). Every test works on a scratch copy: nothing here touches the real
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
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_slice  # noqa: E402
CLI = REPO / "dot_local/bin/executable_seat-models"
LOADER = REPO / "dot_local/share/agent-harness/seats/load-seat-models.ts"
FIXTURE = Path(__file__).resolve().parent / "fixtures/seat-models.json"
# Use this checkout for both readers, including in pods with no deployed policy.
SEED = REPO / ".chezmoitemplates/seat_models_seed"
TABLE_SCRIPT = REPO / "dot_config/private_agent-harness/modify_seat-models.json.tmpl"
REPO_POLICY = REPO / "dot_local/share/agent-harness/seats/seats.json"
SEATS = ("main", "coordinator", "lead", "builder", "scout", "computer")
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


def render(template, data=None):
    """One template of this checkout as the real chezmoi renders it for a personal machine."""
    text = template.read_text(encoding="utf-8")
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")
        return subprocess.run(["chezmoi", "--source", str(source_slice.source_for(text)), "--config", str(config), "--destination", home, "execute-template",
                               "--override-data", json.dumps(data or {"profile": "personal"})], input=text, capture_output=True, text=True, check=True).stdout


def load_fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def load_command():
    loader = importlib.machinery.SourceFileLoader("seat_models_cli", str(CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    command = importlib.util.module_from_spec(spec)
    loader.exec_module(command)
    return command


class RouteTest(unittest.TestCase):
    def test_default_provider_still_requires_the_effort_policy(self):
        cli = load_command()
        with self.assertRaisesRegex(ValueError, "main needs the antigravity effort policy"):
            cli.validate(load_fixture(), {})

    def test_pi_effort_uses_thinking(self):
        cli = load_command()
        self.assertEqual(cli.effort_of({"options": [{"id": "thinking", "value": "high"}]}), "high")

    def test_only_missing_models_inherit_the_harness_efforts(self):
        cli = load_command()
        policy = {"harnesses": {"claude": {
            "effort_values": ["medium"],
            "effort_values_by_model": {"restricted": ["low"], "disabled": []},
        }}}
        for model, expected in (("new", ["medium"]), ("restricted", ["low"]), ("disabled", [])):
            with self.subTest(model=model):
                allowed, _ = cli.allowed_efforts(policy, "claude", model)
                self.assertEqual(allowed, expected)

    def test_retired_instances_cannot_be_selected_even_with_legacy_rows(self):
        cli = load_command()
        policy = json.loads(REPO_POLICY.read_text())
        table = load_fixture()
        table.update(planner={}, builder_small={}, swarm_workers={}, swarm_synthesis={})
        cli.validate(table, policy)
        for instance in ("seat-planner", "seat-builder_small", "seat-lead-codex", "seat-builder-codex",
                         "seat-lead", "seat-builder", "seat-computer", "seat-reviewer",
                         "coordinator", "seat-scout", "seat-homelab-chat", "claude-judge",
                         "agy-seat-lead", "pi-seat-scout", "codex-seat-builder", "cursor-seat-computer"):
            with self.subTest(instance=instance):
                table["builder"]["instanceId"] = instance
                with self.assertRaisesRegex(ValueError, "not a known instance"):
                    cli.validate(table, policy)
        for instance in ("codex", "codex-hub"):
            as_codex(table, "builder")
            table["builder"]["instanceId"] = instance
            cli.validate(table, policy)

    def test_codex_models_match_the_driver(self):
        driver = json.loads((REPO / "tests/t3-hub/fixtures/driver-models/codex.json").read_text())
        self.assertCountEqual(json.loads(REPO_POLICY.read_text())["harnesses"]["codex"]["models"], driver["models"])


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
        self.assertEqual([r["name"] for r in obj["reviewers"]], ["opus", "neon", "astra"])

    def test_the_seed_a_missing_table_is_created_from_is_this_fixture(self):
        self.assertEqual(render(SEED), FIXTURE.read_text(encoding="utf-8"))

    def test_every_opus_is_low_and_every_neon_and_astra_medium_wherever_a_level_is_decided(self):
        """Michael, 28 December 2026. The levels stand here once more on purpose: a change of personal_efforts alone fails too."""
        want = {"opus": "low", "neon": "medium", "astra": "medium"}
        policy = json.loads(REPO_POLICY.read_text(encoding="utf-8"))
        self.assertEqual(policy["personal_efforts"], want)
        table, leads = json.loads(render(SEED)), json.loads(render(REPO / "dot_local/share/agent-harness/seats/lead-defaults.json.tmpl"))
        self.assertEqual([r["name"] for r in leads], ["lead", "opus", "neon", "astra", "google-opus"])
        self.assertEqual(leads, table["lead_rotation"])
        self.assertEqual(self.levels([table[seat] for seat in SEATS] + table["reviewers"]), {(name, level) for name, level in want.items()})
        self.assertEqual(self.levels(leads), {(name, level) for name, level in want.items()})
        self.assertIn("opus", policy["models"][policy["session_default"]["personal"]]["model"])

    def levels(self, rows):
        """(model family, level) of every Opus, Neon and Astra in rows; the label must say the same level."""
        found = set()
        for row in rows:
            for name in ("opus", "neon", "astra"):
                if name in row["model"]:
                    [level] = [o["value"] for o in row["options"]]
                    self.assertIn(" %s (" % level, row["label"])
                    found.add((name, level))
        return found

    def apply_table(self, text):
        return subprocess.run(["sh", "-c", render(TABLE_SCRIPT)], input=text, capture_output=True, text=True, check=True).stdout

    def test_an_apply_sets_only_those_levels_in_a_table_that_exists(self):
        old = load_fixture()
        for row in [old["coordinator"], *old["reviewers"], *old["lead_rotation"]]:   # as an earlier install or `seat-models set` left them
            for option in row["options"]:
                row["label"] = row["label"].replace(option["value"], "high")
                option["value"] = "high"
        old["lead"].update(model="claude-sonnet-5-5", label="Sonnet 5.5 xhigh (mine)", options=[{"id": "effort", "value": "xhigh"}])
        on_pi = {"instanceId": "pi", "options": [{"id": "thinking", "value": "high"}]}
        old["builder"].update(on_pi, model="claude-compat/claude-opus-5-5", label="Opus 5.5 high (via Pi)")
        old["computer"].update(on_pi, model="openai-codex/gpt-6-astra", label="Astra high (via Pi)")
        got = json.loads(self.apply_table(json.dumps(old)))
        want = load_fixture()
        want.update(lead=old["lead"], computer={**old["computer"], "label": "Astra medium (via Pi)", "options": [{"id": "thinking", "value": "medium"}]},
                    builder={**old["builder"], "label": "Opus 5.5 low (via Pi)", "options": [{"id": "thinking", "value": "low"}]})
        self.assertEqual(got, want)
        for same in (FIXTURE.read_text(encoding="utf-8"), json.dumps(want), "not json", "[]"):
            self.assertEqual(self.apply_table(same), same)
        self.assertEqual(self.apply_table(""), FIXTURE.read_text(encoding="utf-8"))


class CommandTest(ScratchFile):
    def test_legacy_keys_survive_edits_but_are_not_seats(self):
        old = b'  "planner": {}, "builder_small": 1, "swarm_workers": null, "swarm_synthesis": { "old": true },'
        self.file.write_bytes(self.file.read_bytes().replace(b"{", b"{\n" + old, 1))
        before = self.file.read_bytes()
        shown = run_cli(["show"], self.file)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        for key in ("planner", "builder_small", "swarm_workers", "swarm_synthesis"):
            self.assertNotIn(key, shown.stdout)
            self.assertEqual(run_cli(["get", key], self.file).returncode, 1)
        changed = run_cli(["set", "lead", "--instance", "claudeAgent", "--model", "claude-sonnet-5-5",
                           "--effort", "medium", "--label", "Sonnet medium"], self.file)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertIn(old, self.file.read_bytes())
        self.assertEqual(run_cli(["undo"], self.file).returncode, 0)
        self.assertEqual(self.file.read_bytes(), before)

    def test_reviewer_edit_keeps_other_bytes_and_a_private_backup(self):
        self.file.chmod(0o644)
        before = self.file.read_bytes()
        result = run_cli(["set", "reviewers.neon", "--instance", "antigravity", "--model", "gemini-4-neon",
                          "--effort", "high", "--label", "Neon high"], self.file)
        self.assertEqual(result.returncode, 0, result.stderr)
        start = before.index(b'"name": "neon"')
        self.assertEqual(self.file.read_bytes()[:start], before[:start])
        backup = self.file.with_name(self.file.name + ".bak")
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_a_linked_backup_is_refused_before_writing(self):
        before = self.file.read_bytes()
        self.file.with_name(self.file.name + ".bak").symlink_to(self.file)
        result = run_cli(["set", "lead", "--instance", "claudeAgent", "--model", "claude-sonnet-5-5",
                          "--effort", "medium", "--label", "Sonnet medium"], self.file)
        self.assertEqual(result.returncode, 1)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(self.file.read_bytes(), before)

    def test_help_explains_the_main_row(self):
        r = run_cli(["--help"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("The main row is the model the main session is meant to run. Changing it does not switch the defaults of Claude Code or Pi, "
                      "which are set separately.", " ".join(r.stdout.split()))

    def test_show_prints_one_row_per_seat_and_reviewer_with_the_five_columns(self):
        r = run_cli(["show"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual(lines[0].split(), ["seat", "model", "effort", "instance", "harness"])
        self.assertEqual(len(lines), 1 + len(SEATS) + 3 + len(json.loads(FIXTURE.read_text())["lead_rotation"]))
        rows = {line.split()[0]: line.split() for line in lines[1:]}
        self.assertEqual(rows["coordinator"], ["coordinator", "claude-opus-5-6", "low", "claudeAgent", "claude-code"])
        self.assertEqual(rows["main"], ["main", "gemini-4-neon", "medium", "antigravity", "antigravity"])
        self.assertEqual(rows["reviewers.neon"], ["reviewers.neon", "gemini-4-neon", "medium", "antigravity", "antigravity"])
        self.assertEqual(rows["reviewers.astra"], ["reviewers.astra", "gpt-6.3-astra", "medium", "codex", "codex"])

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
        self.assertEqual(r.stdout.splitlines(), ["model=claude-opus-5-6", "effort=low", "instance=claudeAgent", "harness=claude-code",
                                                 "label=Opus 5.6 low (via Claude Code)"])
        r = run_cli(["get", "coordinator", "--json"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), load_fixture()["coordinator"])

    def test_get_reads_a_reviewer_by_name(self):
        r = run_cli(["get", "reviewers.neon", "--json"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["name"], "neon")

    def test_lead_rotation_shows_gets_and_sets_in_place(self):
        self.edited(lambda o: o.update(lead_rotation=[
            {**o["reviewers"][0], "tags": ["hard-build"]},
            {**o["reviewers"][1]},
        ]))
        shown = run_cli(["show"], self.file)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("lead_rotation.opus", shown.stdout)
        self.assertIn("lead_rotation.neon", shown.stdout)
        got = run_cli(["get", "lead_rotation.opus", "--json"], self.file)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(json.loads(got.stdout)["tags"], ["hard-build"])
        self.assertEqual(run_cli(["get", "lead_rotation.missing"], self.file).returncode, 1)
        changed = run_cli(["set", "lead_rotation.neon", "--instance", "antigravity", "--model", "gemini-4-neon",
                           "--effort", "high", "--label", "Neon high"], self.file)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        self.assertEqual(json.loads(self.file.read_text())["lead_rotation"][1]["options"], [{"id": "thought_level", "value": "high"}])
        self.assertEqual(json.loads(self.file.read_text())["lead_rotation"][0]["tags"], ["hard-build"])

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
        r = run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "xhigh", "--label", "Test label"], self.file)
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
        for args in (["--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "high"],    # model changes
                     ["--model", "claude-sonnet-5-5", "--instance", "claudeAgent", "--effort", "xhigh"],  # effort changes
                     ["--model", "claude-sonnet-5-5", "--instance", "codex", "--effort", "high"]):  # instance changes
            with self.subTest(args):
                r = run_cli(["set", "lead"] + args, self.file)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("would be stale: pass --label", r.stderr)
                self.assertEqual(self.file.read_bytes(), before)

    def test_set_without_a_label_is_fine_when_nothing_changes(self):
        r = run_cli(["set", "lead", "--model", "claude-sonnet-5-5", "--instance", "claudeAgent", "--effort", "high"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text())["lead"], load_fixture()["lead"])

    def test_set_on_an_antigravity_seat_uses_thought_level_and_a_given_label_replaces_the_old_one(self):
        r = run_cli(["set", "main", "--model", "gemini-4-neon", "--instance", "antigravity", "--effort", "high", "--label", "Neon high"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        main = json.loads(self.file.read_text())["main"]
        self.assertEqual(main["options"], [{"id": "thought_level", "value": "high"}])
        self.assertEqual(main["label"], "Neon high")

    def test_set_refuses_an_effort_the_model_does_not_allow_and_writes_nothing(self):
        before = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "claude-haiku-4-5", "--instance", "claudeAgent", "--effort", "max", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn('effort "max" is not allowed on claude model claude-haiku-4-5 (allowed: none)', r.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(self.file.with_name("seat-models.json.bak").exists())

    def test_set_refuses_a_change_that_would_leave_the_file_invalid_and_writes_nothing(self):
        before = self.file.read_bytes()
        r = run_cli(["set", "lead", "--model", "  ", "--instance", "claudeAgent", "--effort", "low", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the change is refused, the file would not be valid: lead needs label, instanceId and model", r.stderr)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertFalse(self.file.with_name("seat-models.json.bak").exists())

    def test_set_refuses_to_change_a_file_that_is_already_invalid(self):
        self.edited(lambda o: o.pop("computer"))
        r = run_cli(["set", "lead", "--model", "m", "--instance", "claudeAgent", "--effort", "low", "--label", "Test label"], self.file)
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing or invalid: computer needs label, instanceId and model", r.stderr)

    def test_undo_puts_the_old_file_back_byte_for_byte_and_a_second_undo_goes_forward_again(self):
        original = self.file.read_bytes()
        self.assertEqual(run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "low", "--label", "Test label"], self.file).returncode, 0)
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
        self.assertIn("claude-opus-5-6", r.stdout)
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
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "medium", "--label", "Test label"])
        self.assertEqual(r.returncode, 0, r.stderr)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["seat"], rec["outcome"], rec["exit"]), ("set", "lead", "ok", 0))
        self.assertEqual(rec["from"], {"model": "claude-sonnet-5-5", "effort": "high", "instance": "claudeAgent"})
        self.assertEqual(rec["to"], {"model": "claude-opus-5-5", "effort": "medium", "instance": "claudeAgent"})
        self.assertTrue(rec["id"] and rec["utc"] and rec["duration_ms"] is not None)

    def test_a_refused_effort_adds_a_refused_record_with_the_reason(self):
        # Test-edit (AGENT-41 run 4, Slice 3): max is allowed on opus 5.5 now, so the refused value is one opus does not allow.
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "ultra", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        [rec] = self.records()
        self.assertEqual((rec["action"], rec["outcome"], rec["exit"]), ("set", "refused", 1))
        self.assertIn('effort "ultra" is not allowed on claude model claude-opus-5-5', rec["reason"])
        # Test-edit (AGENT-41 run 4, Slice 3): the policy refuses the effort after the table is read, so the record carries the seat's models
        # before the change, as the other refusals do. It used to be none, because the old level check ran before the table was read.
        self.assertEqual(rec["from"], {"model": "claude-sonnet-5-5", "effort": "high", "instance": "claudeAgent"})
        self.assertEqual(rec["to"]["effort"], "ultra")

    def test_a_change_the_file_would_fail_on_is_refused_with_the_seats_models_before_it(self):
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "", "--effort", "high", "--label", "Test label"])
        self.assertEqual(r.returncode, 1)
        [rec] = self.records()
        self.assertEqual(rec["outcome"], "refused")
        self.assertIn("the change is refused", rec["reason"])
        self.assertEqual(rec["from"]["model"], "claude-sonnet-5-5")

    def test_undo_adds_a_record_naming_the_two_files_it_swapped(self):
        self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "medium", "--label", "Test label"])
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
        r = run_cli(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "medium", "--label", "Test label"], path=self.file,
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
        r = self.run_logged(["set", "lead", "--model", "claude-opus-5-5", "--instance", "claudeAgent", "--effort", "medium", "--label", "Test label"])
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
            "a duplicate reviewer name": (lambda o: o["reviewers"].append(dict(o["reviewers"][0])), "reviewers[3].name opus is used twice"),
            "a reviewer name with a capital": (lambda o: o["reviewers"][0].update(name="Opus"), "reviewers[0].name must be lowercase letters, digits or dashes"),
            "no reviewers": (lambda o: o.update(reviewers=[]), "reviewers must list at least one reviewer"),
            "a seat that is missing": (lambda o: o.pop("computer"), "computer needs label, instanceId and model"),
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
            "an option with no id": lambda o: o["lead"]["options"].append({"id": "", "value": "x"}),
            "a boolean option value": lambda o: o["lead"]["options"].append({"id": "flag", "value": True}),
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
        self.edited(lambda o: o.pop("scout"))
        got = self.loader_messages([self.file])[0]
        self.assertIn("scout needs label, instanceId and model", got)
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
        self.assertEqual(got["reviewers"], ["opus", "neon", "astra"])
        r = run_cli(["get", "coordinator", "--json"], self.file)
        self.assertEqual(json.loads(r.stdout), want)


def as_codex(obj, seat):
    obj[seat].update(instanceId="codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "high"}])


def loader_says(path, policy):
    """The workflow loader's answer for a table file under a policy: 'ok' or the thrown message."""
    script = ("import { loadSeatModels } from %s;\n"
              "try { loadSeatModels(); console.log('ok'); } catch (e) { console.log(String(e.message)); }\n") % json.dumps(str(LOADER))
    r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True,
                       env={**os.environ, "SEAT_MODELS_PATH": str(path), "SEATS_POLICY_PATH": str(policy)})
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


@unittest.skipUnless(HAS_NODE, "node not installed")
class SharedCorpusTest(ScratchFile):
    """Both readers must give the same first reason for each invalid table."""

    def test_both_readers_refuse_the_seed_when_the_policy_is_missing(self):
        missing = self.dir / "missing.json"
        cli = run_cli(["check"], self.file, extra={"SEATS_POLICY_PATH": str(missing)})
        self.assertEqual(cli.returncode, 1)
        self.assertIn("main needs the antigravity effort policy", cli.stderr)
        self.assertEqual(loader_says(self.file, missing), cli.stderr.strip().removeprefix("seat-models: ") + ". Run: seat-models check")

    EFFORTS_SONNET = 'effort "ultra" is not allowed on claude model claude-sonnet-5-5 (allowed: low, medium, high, xhigh, max, ultrathink)'

    CASES = (
        ("the default table", lambda o: None, None),
        ("retired seat rows are ignored", lambda o: o.update(swarm_workers=None, swarm_synthesis={}, planner={}, builder_small=None), None),
        ("an unrelated key is kept and the table stays valid", lambda o: o.update(note="kept"), None),
        ("no version", lambda o: o.pop("version"), "version must be 1"),
        ("version 2", lambda o: o.update(version=2), "version must be 1"),
        ("the singular reviewer key", lambda o: o.update(reviewer=o.pop("reviewers")[0]),
         "reviewer is not a key: list the reviewers in the reviewers array"),
        ("a malformed seat", lambda o: o["lead"].pop("model"), "lead needs label, instanceId and model"),
        ("a retired instance", lambda o: o["lead"].update(instanceId="seat-planner"),
         "lead points to seat-planner, which is not a known instance"),
        ("an unknown instance", lambda o: o["lead"].update(instanceId="bogus-thing"),
         "lead points to bogus-thing, which is not a known instance"),
        ("a seat-* typo is not read as Claude", lambda o: o["lead"].update(instanceId="seat-leed"),
         "lead points to seat-leed, which is not a known instance"),
        ("a retired codex-seat id", lambda o: o["lead"].update(instanceId="codex-seat-lead"),
         "lead points to codex-seat-lead, which is not a known instance"),
        ("retired dedicated Codex instance", lambda o: o["lead"].update(instanceId="seat-lead-codex"),
         "lead points to seat-lead-codex, which is not a known instance"),
        ("a wrong effort on a seat", lambda o: o["lead"]["options"].__setitem__(0, {"id": "effort", "value": "ultra"}),
         "lead " + EFFORTS_SONNET),
        ("a wrong effort on a reviewer", lambda o: o["reviewers"][0]["options"].__setitem__(0, {"id": "effort", "value": "ultra"}),
         'reviewers[0] effort "ultra" is not allowed on claude model claude-opus-5-6 (allowed: low, medium, high, xhigh, max, ultrathink)'),
        ("Opus 5.6 accepts xhigh", lambda o: o["builder"].update(model="claude-opus-5-6"), None),
        ("Opus 5.6 lists its six efforts",
         lambda o: o["lead"].update(model="claude-opus-5-6", options=[{"id": "effort", "value": "ultra"}]),
         'lead effort "ultra" is not allowed on claude model claude-opus-5-6 (allowed: low, medium, high, xhigh, max, ultrathink)'),
        ("an unlisted Claude model accepts high", lambda o: o["lead"].update(model="claude-opus-5-7-fake"), None),
        ("an alias accepts high", lambda o: o["lead"].update(model="latest"), None),
        ("an unlisted model rejects xhigh", lambda o: o["builder"].update(model="claude-unlisted-9"),
         'builder effort "xhigh" is not allowed on claude model claude-unlisted-9 (allowed: low, medium, high, max)'),
        ("an empty override rejects high", lambda o: o["lead"].update(model="claude-haiku-4-5"),
         'lead effort "high" is not allowed on claude model claude-haiku-4-5 (allowed: none)'),
        ("the effort option is missing", lambda o: o["lead"].update(options=[]), "lead needs the effort option"),
        ("retired Claude worker", lambda o: o["lead"].update(instanceId="seat-lead"),
         "lead points to seat-lead, which is not a known instance"),
        ("retired Claude reviewer", lambda o: o["reviewers"][0].update(instanceId="seat-reviewer"),
         "reviewers[0] points to seat-reviewer, which is not a known instance"),
        ("retired Antigravity worker", lambda o: o["lead"].update(instanceId="agy-seat-lead"),
         "lead points to agy-seat-lead, which is not a known instance"),
        ("retired Pi worker", lambda o: o["lead"].update(instanceId="pi-seat-lead"),
         "lead points to pi-seat-lead, which is not a known instance"),
        ("ordinary Pi", lambda o: o["lead"].update(instanceId="pi", model="gpt-6.1-sol", options=[{"id": "thinking", "value": "high"}]), None),
        # Codex model and option: a stale or non-Codex model is refused after the option and its value (plan order).
        ("a claude model on ordinary codex",
         lambda o: o["lead"].update(instanceId="codex", model="claude-sonnet-5-5", options=[{"id": "reasoningEffort", "value": "high"}]),
         "lead model claude-sonnet-5-5 is not a current codex model"),
        ("a codex route with the claude effort option",
         lambda o: o["lead"].update(instanceId="codex", model="gpt-6.3-astra", options=[{"id": "effort", "value": "high"}]),
         "lead needs the reasoningEffort option"),
        ("a codex route with a value codex does not allow",
         lambda o: o["lead"].update(instanceId="codex", model="gpt-6.3-astra", options=[{"id": "reasoningEffort", "value": "ultra"}]),
         'lead effort "ultra" is not allowed on codex (allowed: low, medium, high, xhigh, max)'),
        ("plain codex Main with a current model",
         lambda o: o["main"].update(instanceId="codex", model="gpt-6.3-astra", label="GPT 6.3 Astra high", options=[{"id": "reasoningEffort", "value": "high"}]),
         None),
        ("plain codex Main with a stale model",
         lambda o: o["main"].update(instanceId="codex", model="gpt-5.5-astra", options=[{"id": "reasoningEffort", "value": "high"}]),
         "main model gpt-5.5-astra is not a current codex model"),
        ("ordinary Antigravity",
         lambda o: o["lead"].update(instanceId="antigravity", model="gemini-4-neon", options=[{"id": "thought_level", "value": "high"}]), None),
        ("valid lead_rotation with tags",
         lambda o: o.update(lead_rotation=[
             {**o["reviewers"][0], "tags": ["hard-build"]},
             {**o["reviewers"][1]},
             {**o["reviewers"][2]},
         ]), None),
        ("empty lead_rotation",
         lambda o: o.update(lead_rotation=[]),
         "lead_rotation must list at least one entry"),
        ("duplicate lead_rotation name",
         lambda o: o.update(lead_rotation=[dict(o["reviewers"][0]), dict(o["reviewers"][0])]),
         "lead_rotation[1].name opus is used twice"),
        ("lead_rotation bad name",
         lambda o: o.update(lead_rotation=[{**o["reviewers"][0], "name": "Opus!"}]),
         "lead_rotation[0].name must be lowercase letters, digits or dashes"),
        ("lead_rotation tags not array",
         lambda o: o.update(lead_rotation=[{**o["reviewers"][0], "tags": "hard-build"}]),
         "lead_rotation[0].tags must be an array of tags"),
        ("lead_rotation bad tag",
         lambda o: o.update(lead_rotation=[{**o["reviewers"][0], "tags": ["Hard_Build"]}]),
         "lead_rotation[0].tags entry must be lowercase letters, digits or dashes"),
    )

    def test_the_command_and_the_loader_agree_on_every_case(self):
        for name, change, reason in self.CASES:
            with self.subTest(name):
                obj = load_fixture()
                change(obj)
                path = self.dir / "case.json"
                path.write_text(json.dumps(obj), encoding="utf-8")
                policy = REPO_POLICY
                cli = run_cli(["check"], path, extra={"SEATS_POLICY_PATH": str(policy)})
                got = loader_says(path, policy)
                if reason is None:
                    self.assertEqual((got, cli.returncode), ("ok", 0), cli.stderr)
                    continue
                prefix = "seat models file %s is missing or invalid: " % path
                self.assertEqual(got, prefix + reason + ". Run: seat-models check")
                self.assertEqual(cli.returncode, 1, cli.stderr)
                self.assertEqual(cli.stderr.strip(), "seat-models: " + prefix + reason)

    def test_effort_of_reads_reasoningEffort_for_a_codex_route(self):
        self.edited(lambda o: as_codex(o, "lead"))
        r = run_cli(["get", "lead"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("effort=high", r.stdout.splitlines())
        self.assertIn("harness=codex", r.stdout.splitlines())

    def test_the_seed_main_reports_antigravity_and_its_thought_level(self):
        # Seed regression: the table the chezmoi apply creates runs Main on Antigravity with thought_level.
        r = run_cli(["get", "main"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("harness=antigravity", r.stdout.splitlines())
        self.assertIn("effort=medium", r.stdout.splitlines())

    def test_plain_codex_main_reports_codex_and_its_reasoningEffort(self):
        self.edited(lambda o: o["main"].update(instanceId="codex", model="gpt-6.3-astra", label="GPT 6.3 Astra high",
                                              options=[{"id": "reasoningEffort", "value": "high"}]))
        r = run_cli(["get", "main"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("harness=codex", r.stdout.splitlines())
        self.assertIn("effort=high", r.stdout.splitlines())

    def test_set_writes_the_harness_option_id(self):
        r = run_cli(["set", "lead", "--model", "claude-sonnet-5-5", "--instance", "claudeAgent", "--effort", "xhigh",
                     "--label", "Sonnet 5.5 xhigh (via Claude Code)"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["lead"]["options"], [{"id": "effort", "value": "xhigh"}])
        r = run_cli(["set", "main", "--model", "gemini-4-neon", "--instance", "antigravity", "--effort", "high",
                     "--label", "Gemini 4 Neon high"], self.file)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self.file.read_text(encoding="utf-8"))["main"]["options"], [{"id": "thought_level", "value": "high"}])

    def test_set_refuses_retired_codex_instances(self):
        for seat, instance in (("lead", "seat-lead-codex"), ("builder", "seat-builder-codex"), ("lead", "seat-builder-codex"),
                               ("builder", "seat-lead-codex"), ("scout", "seat-builder-codex")):
            with self.subTest(seat=seat, instance=instance):
                before = self.file.read_bytes()
                r = run_cli(["set", seat, "--model", "gpt-6.3-astra", "--instance", instance, "--effort", "high", "--label", "GPT 6.3 Astra high"],
                            self.file)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("not a known instance", r.stderr)
                self.assertEqual(self.file.read_bytes(), before)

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
        stale = json.loads(json.dumps(base))
        stale["harnesses"]["codex"]["models"] = ["gpt-5.5-astra"]
        self.revisions = {}
        for name, policy in (("current", base), ("stale", stale)):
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
        # The first revision admits plain Codex with a current model. The later one lists no current Codex model.
        got = self.load_across_revisions(self.revisions["current"], self.revisions["stale"])
        self.assertEqual(got, {"outcome": "ok", "reads": 1})

    def test_a_load_refuses_on_the_first_revision_even_when_a_later_one_would_admit_the_route(self):
        got = self.load_across_revisions(self.revisions["stale"], self.revisions["current"])
        self.assertEqual(got["reads"], 1)
        self.assertIn("lead model gpt-6.3-astra is not a current codex model", got["outcome"])


class OneReadPerCommandTest(ScratchFile):
    """Lead item (b.1): the command reads seats.json once per command. Run in-process, so the reads can be counted: the second revision would
    give a different answer, so a command that read twice could print a mixed one."""

    def policies(self):
        on = json.loads(REPO_POLICY.read_text(encoding="utf-8"))
        stale = json.loads(REPO_POLICY.read_text(encoding="utf-8"))
        stale["harnesses"]["codex"]["models"] = []
        return on, stale

    def run_counted(self, argv, revisions):
        cli = load_command()
        reads = []

        def read_policy():  # the command's one read of the policy
            reads.append(1)
            return revisions[min(len(reads), len(revisions)) - 1]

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
        command = load_command()
        script = ("import { HAND_MADE } from %s;\n"
                  "console.log(JSON.stringify(Object.fromEntries(HAND_MADE)));\n") % json.dumps(str(LOADER))
        r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), command.HAND_MADE)


class FixtureModelsTest(unittest.TestCase):
    """The original fixture runs Haiku at xhigh on builder and scout, and the command accepts it."""

    def test_the_fixture_runs_haiku_at_xhigh_on_builder_and_scout(self):
        obj = load_fixture()
        for seat in ("builder", "scout"):
            self.assertEqual((obj[seat]["model"], obj[seat]["options"]), ("claude-haiku-5-5", [{"id": "effort", "value": "xhigh"}]), seat)
        r = run_cli(["check"], FIXTURE)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
