from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
CLI = REPO_ROOT / "dot_local" / "bin" / "executable_session-recap"
IMPLEMENTATION = REPO_ROOT / "dot_local" / "share" / "session-recap" / "session_recap.py"
FAKE_BACKEND = REPO_ROOT / "tests" / "recap-proof" / "fake_recap_backend.py"
sys.path.insert(0, str(REPO_ROOT / "tests" / "support"))
import inproc  # noqa: E402  (repeats of a subcommand run in this process: tests/support/inproc.py)
_STARTED = set()
SUCCESS = "Recent work is complete. Present state: ready for the next step."


class SessionRecapCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.config_dir = self.base / "config" / "session-recap"
        self.data_dir = self.base / "data" / "session-recap"
        self.config_dir.mkdir(parents=True)
        self.capture = self.base / "backend-stdin"
        self.single_prompt = (
            REPO_ROOT / "dot_config" / "session-recap" / "single-prompt.md.tmpl"
        ).read_text(encoding="utf-8")
        self.group_prompt = (
            REPO_ROOT / "dot_config" / "session-recap" / "group-prompt.md.tmpl"
        ).read_text(encoding="utf-8")
        (self.config_dir / "single-prompt.md").write_text(self.single_prompt, encoding="utf-8")
        (self.config_dir / "group-prompt.md").write_text(self.group_prompt, encoding="utf-8")
        self.write_config("success")

    def environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = str(self.base / "config")
        env["XDG_DATA_HOME"] = str(self.base / "data")
        env["FAKE_RECAP_CAPTURE"] = str(self.capture)
        return env

    def write_config(self, mode: str) -> None:
        command = [sys.executable, str(FAKE_BACKEND), mode]
        (self.config_dir / "config.toml").write_text(
            "command = " + json.dumps(command) + "\n", encoding="utf-8"
        )

    def run_cli(
        self,
        *args: str,
        input_text: str | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        # Each subcommand starts for real through the CLI wrapper the first time it is used; after that the implementation the wrapper
        # execs (`python session_recap.py ARGS`, not -I) runs in this process with the same environment and input.
        if args[:1] and args[0] not in _STARTED:
            _STARTED.add(args[0])
            result = subprocess.run(
                [str(CLI), *args],
                input=input_text,
                text=True,
                encoding="utf-8",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.environment(),
                check=False,
            )
        else:
            result = inproc.run_script(IMPLEMENTATION, *args, input=input_text, env=self.environment(), isolated=False)
        if check and result.returncode != 0:
            self.fail(f"CLI failed ({result.returncode}): {result.stderr}")
        return result

    def latest(self) -> dict:
        return json.loads((self.data_dir / "latest.json").read_text(encoding="utf-8"))

    def records(self) -> list[dict]:
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((self.data_dir / "records").glob("*/*.json"))
        ]

    def source_entry(self, source_kind: str, source_id: str) -> dict:
        return next(
            item
            for item in self.latest()["sources"]
            if item["source_kind"] == source_kind and item["source_id"] == source_id
        )

    def create_single(self, text: str) -> str:
        return self.run_cli("create", "--kind", "single", input_text=text).stdout.strip()

    def create_workspace_group(self, workspace_id: str, member_ids: list[str]) -> str:
        members = [
            {"text": f"Published input {index}", "record_id": record_id}
            for index, record_id in enumerate(member_ids, start=1)
        ]
        result = self.run_cli(
            "create",
            "--kind",
            "group",
            "--source-kind",
            "workspace",
            "--source-id",
            workspace_id,
            input_text=json.dumps({"members": members}),
        )
        return result.stdout.strip()

    def test_generic_records_public_contract(self) -> None:
        record_id = self.run_cli("create", "--kind", "single", "--source-kind", "other",
                                 "--source-id", "caller", "--metadata-json",
                                 '{"coverage":{"end":3}}', input_text="PRIVATE INPUT").stdout.strip()
        before = json.loads(self.run_cli("read", record_id, "--json").stdout)["record"]
        self.assertEqual(before["metadata"], {"coverage": {"end": 3}})
        self.run_cli("annotate", record_id, "--namespace", "consumer", "--metadata-json", '{"group":"g"}')
        after = json.loads(self.run_cli("read", record_id, "--json").stdout)["record"]
        self.assertEqual(after.pop("annotations"), {"consumer": {"group": "g"}})
        before.pop("annotations")
        self.assertEqual(after, before)
        listing = json.loads(self.run_cli("list", "--json", "--source-kind", "other",
                                         "--source-id", "caller", "--status", "published").stdout)
        self.assertEqual(len(listing["records"]), 1)
        self.assertNotIn("PRIVATE INPUT", json.dumps(self.records()))
        self.assertNotIn(str(FAKE_BACKEND), json.dumps(self.records()))
        # A broken convenience index cannot hide a committed success.
        (self.data_dir / "latest.json").write_text("broken", encoding="utf-8")
        second = self.create_single("Second")
        self.assertEqual(json.loads(self.run_cli("read", second, "--json").stdout)["record"]["status"], "published")
        legacy = dict(before, schema_version=1, record_id="legacy", metadata={"argv": "SECRET"},
                      annotations={"auth": "SECRET"}, failure={"message": "SECRET", "exit_code": 4})
        path = self.data_dir / "records" / "2000-01-01" / "legacy.json"
        path.parent.mkdir()
        path.write_text(json.dumps(legacy), encoding="utf-8")
        safe = self.run_cli("read", "legacy", "--json").stdout
        self.assertNotIn("SECRET", safe)
        self.assertEqual(json.loads(safe)["record"]["schema_version"], 1)
        self.run_cli("annotate", "legacy", "--namespace", "new", "--metadata-json", '{"ok":true}')
        self.assertEqual(json.loads(self.run_cli("read", "legacy", "--json").stdout)["record"]["annotations"], {"new": {"ok": True}})

    def test_undrained_read_does_not_hold_the_store_lock(self) -> None:
        # Regression: a Pi caller spawned `read` with pipes, then blocked its
        # event loop on a synchronous `current`. A record larger than the pipe
        # buffer left `read` stuck writing while holding the global lock.
        record_id = self.create_single("Large")
        path = next((self.data_dir / "records").glob(f"*/{record_id}.json"))
        record = json.loads(path.read_text(encoding="utf-8"))
        record["summary"] = "x" * (512 * 1024)
        path.write_text(json.dumps(record), encoding="utf-8")
        reader = subprocess.Popen([str(CLI), "read", record_id, "--json"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=self.environment())
        self.addCleanup(reader.stdout.close)
        self.addCleanup(reader.wait)
        self.addCleanup(reader.kill)
        # Give the reader time to take the lock and fill the pipe.
        reader.stdout.peek(1)
        current = subprocess.run([str(CLI), "current", "--key", "k", "--json"], capture_output=True,
                                 text=True, env=self.environment(), timeout=10, check=True)
        self.assertEqual(json.loads(current.stdout)["status"], "absent")
        self.assertEqual(len(json.loads(reader.stdout.read())["record"]["summary"]), 512 * 1024)

    def test_managed_default_is_off_until_host_opts_in(self) -> None:
        (self.config_dir / "config.toml").write_text("auto_publish = false\n", encoding="utf-8")
        self.assertEqual(self.run_cli("config", "auto-publish").stdout.strip(), "disabled")
        self.assertFalse((self.data_dir / "records").exists())
        missing = self.run_cli("create", "--kind", "single", input_text="Current task.", check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("config.local.toml", missing.stderr)

        command = [sys.executable, str(FAKE_BACKEND), "success"]
        local = self.config_dir / "config.local.toml"
        local.write_text("auto_publish = true\ncommand = " + json.dumps(command) + "\n", encoding="utf-8")
        self.assertEqual(self.run_cli("config", "auto-publish").stdout.strip(), "enabled")
        self.assertRegex(self.create_single("Now opted in."), r"^[0-9a-f]{32}$")

        local.write_text("auto_publish = false\ncommand = " + json.dumps(command) + "\n", encoding="utf-8")
        self.assertEqual(self.run_cli("config", "auto-publish").stdout.strip(), "disabled")
        self.assertRegex(self.create_single("Manual-only recap."), r"^[0-9a-f]{32}$")

    def test_auto_opt_in_without_backend_fails_closed(self) -> None:
        (self.config_dir / "config.toml").write_text("auto_publish = true\n", encoding="utf-8")
        result = self.run_cli("config", "auto-publish", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config.local.toml", result.stderr)

        (self.config_dir / "config.toml").write_text('auto_publish = "true"\n', encoding="utf-8")
        invalid = self.run_cli("config", "auto-publish", check=False)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("auto_publish must be a boolean", invalid.stderr)

    def test_single_without_label_publishes_a_dated_record(self) -> None:
        text = "Fixed the café ordering flow; next, verify the receipt email."
        record_id = self.create_single(text)
        record = next(item for item in self.records() if item["record_id"] == record_id)

        self.assertRegex(record_id, r"^[0-9a-f]{32}$")
        self.assertEqual(record["schema_version"], 2)
        self.assertEqual(record["source_kind"], "manual")
        self.assertEqual(record["source_id"], record_id)
        self.assertEqual(record["kind"], "single")
        self.assertEqual(record["status"], "published")
        self.assertEqual(record["summary"], SUCCESS)
        self.assertNotIn("label", record)
        self.assertEqual(record["created_at"][:10], record["published_at"][:10])
        self.assertEqual(
            list((self.data_dir / "records" / record["created_at"][:10]).glob(f"{record_id}.json")),
            [self.data_dir / "records" / record["created_at"][:10] / f"{record_id}.json"],
        )
        self.assertIn(text, self.capture.read_text(encoding="utf-8"))
        entry = self.source_entry("manual", record_id)
        self.assertEqual(entry["latest_success_id"], record_id)
        self.assertEqual(entry["last_attempt_id"], record_id)

    def test_manual_group_and_coordinator_groups_retain_members_and_source_keys(self) -> None:
        first_id = self.create_single("Implemented the report export.")
        second_id = self.create_single("Added validation for the exported report.")
        manual_members = {
            "members": [
                {"text": "Implemented the report export.", "label": "Export", "record_id": first_id},
                {"text": "Added report validation.", "record_id": second_id},
            ]
        }
        manual_id = self.run_cli(
            "create", "--kind", "group", input_text=json.dumps(manual_members)
        ).stdout.strip()
        manual_record = next(item for item in self.records() if item["record_id"] == manual_id)
        self.assertEqual(manual_record["kind"], "group")
        self.assertEqual(manual_record["member_record_ids"], [first_id, second_id])
        self.assertIn("label: Export", self.capture.read_text(encoding="utf-8"))

        workspace_id = self.create_workspace_group("native-workspace-42", [first_id, second_id])
        session_id = self.run_cli(
            "create",
            "--kind",
            "group",
            "--source-kind",
            "herdr-session",
            "--source-id",
            "active",
            input_text=json.dumps(
                {"members": [{"text": "Current workspace recap", "record_id": workspace_id}]}
            ),
        ).stdout.strip()
        workspace_record = next(item for item in self.records() if item["record_id"] == workspace_id)
        session_record = next(item for item in self.records() if item["record_id"] == session_id)
        self.assertEqual(workspace_record["source_id"], "native-workspace-42")
        self.assertEqual(workspace_record["member_record_ids"], [first_id, second_id])
        self.assertEqual(session_record["source_kind"], "herdr-session")
        self.assertEqual(session_record["source_id"], "active")
        self.assertEqual(session_record["member_record_ids"], [workspace_id])

        # A separate CLI process reads the persisted source index before updating it.
        next_workspace_id = self.create_workspace_group("native-workspace-42", [first_id])
        entry = self.source_entry("workspace", "native-workspace-42")
        self.assertEqual(entry["latest_success_id"], next_workspace_id)
        self.assertEqual(entry["last_attempt_id"], next_workspace_id)
        self.assertTrue((self.data_dir / "records" / workspace_record["created_at"][:10] / f"{workspace_id}.json").is_file())
        self.assertEqual(workspace_record["member_record_ids"], [first_id, second_id])

    def test_blank_and_nonzero_attempts_do_not_replace_latest_success(self) -> None:
        member_id = self.create_single("Published member recap.")
        success_id = self.create_workspace_group("ws-failures", [member_id])
        entry = self.source_entry("workspace", "ws-failures")
        self.assertEqual(entry["latest_success_id"], success_id)

        for mode in ("blank", "nonzero"):
            self.write_config(mode)
            result = self.run_cli(
                "create",
                "--kind",
                "group",
                "--source-kind",
                "workspace",
                "--source-id",
                "ws-failures",
                input_text=json.dumps(
                    {"members": [{"text": "Published member recap.", "record_id": member_id}]}
                ),
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("session-recap:", result.stderr)
            entry = self.source_entry("workspace", "ws-failures")
            self.assertEqual(entry["latest_success_id"], success_id)
            self.assertNotEqual(entry["last_attempt_id"], success_id)
            failed = next(
                item for item in self.records() if item["record_id"] == entry["last_attempt_id"]
            )
            self.assertEqual(failed["status"], "failed")
            self.assertIn("failure", failed)

        self.assertEqual(self.source_entry("workspace", "ws-failures")["latest_success_id"], success_id)
        self.assertEqual(len(self.records()), 4)

    def test_retired_commands_rejected_without_mutation_and_legacy_history_readable(self) -> None:
        record_id = self.run_cli("create", "--kind", "single", input_text="Existing success").stdout.strip()
        path = next(self.data_dir.glob("records/*/*.json"))
        legacy = json.loads(path.read_text(encoding="utf-8"))
        legacy.update(schema_version=1, source_kind="pi-session", source_id="old-session")
        path.write_text(json.dumps(legacy), encoding="utf-8")
        for directory in ("prepared", "prompts"):
            target = self.data_dir / directory / "legacy.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('{"schema_version":1,"text":"preserved"}', encoding="utf-8")
        before = {str(p.relative_to(self.data_dir)): p.read_bytes()
                  for p in self.data_dir.rglob("*") if p.is_file()}
        capture_before = self.capture.read_bytes()
        for args in (("prepare", "--source-id", "new"),
                     ("publish", "--prepared-id", record_id),
                     ("prompt", "set", "--session-id", "old-session"),
                     ("prompt", "settle", "--session-id", "old-session"),
                     ("prompt", "rekey", "--session-id", "old-session", "--pane-id", "new")):
            result = self.run_cli(*args, input_text="Must not generate", check=False)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("invalid choice", result.stderr)
        self.assertEqual(self.capture.read_bytes(), capture_before)
        record = json.loads(self.run_cli("read", record_id, "--json").stdout)["record"]
        self.assertEqual(record["schema_version"], 1)
        self.assertEqual(record["summary"], legacy["summary"])
        records = json.loads(self.run_cli("list", "--json", "--source-kind", "pi-session").stdout)["records"]
        self.assertEqual([r["record_id"] for r in records], [record_id])
        after = {str(p.relative_to(self.data_dir)): p.read_bytes()
                 for p in self.data_dir.rglob("*") if p.is_file()}
        after.pop("list-index.json")  # list's own cache (not a record); the dated records and everything else must be unchanged
        self.assertEqual(after, before)

    def test_local_argv_override_and_both_editable_prompts_reach_backend(self) -> None:
        self.write_config("nonzero")
        override = [sys.executable, str(FAKE_BACKEND), "success"]
        (self.config_dir / "config.local.toml").write_text(
            "command = " + json.dumps(override) + "\n", encoding="utf-8"
        )
        (self.config_dir / "single-prompt.md").write_text(
            "host single [[LABEL]]\n[[TEXT]]\n", encoding="utf-8"
        )
        (self.config_dir / "group-prompt.md").write_text(
            "host group\n[[MEMBERS]]\n", encoding="utf-8"
        )

        self.run_cli("create", "--kind", "single", "--label", "label-a", input_text="text-a")
        self.assertEqual(self.capture.read_text(encoding="utf-8"), "host single label-a\ntext-a\n")

        group = {"members": [{"text": "text-b", "label": "label-b"}]}
        self.run_cli("create", "--kind", "group", input_text=json.dumps(group))
        self.assertEqual(
            self.capture.read_text(encoding="utf-8"),
            "host group\nMember 1 (label: label-b):\ntext-b\n",
        )

    def test_wrapper_uses_selected_python_when_a_hosted_agent_resets_path(self) -> None:
        env = self.environment()
        env["PATH"] = "/usr/bin:/bin"
        env["SESSION_RECAP_PYTHON"] = sys.executable
        result = subprocess.run(
            [str(CLI), "create", "--kind", "single", "--source-kind", "other", "--source-id", "hosted"],
            input="Current user prompt from Herdr-hosted Pi",
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[0]["source_kind"], "other")

    def test_implementation_runs_under_python_and_cli_help_is_available(self) -> None:
        result = subprocess.run(
            [sys.executable, str(IMPLEMENTATION), "--help"],
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("create", result.stdout)
        choices = result.stdout.split("{", 1)[1].split("}", 1)[0].split(",")
        for retired in ("prepare", "publish", "prompt"):
            self.assertNotIn(retired, choices)


if __name__ == "__main__":
    unittest.main()
