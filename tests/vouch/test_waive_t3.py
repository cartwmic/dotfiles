"""Tests for waiving vouch checks with native T3 decision cards (read-only via `t3 workflow show` + agent-ops logs)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "dot_local/share/vouch"
VOUCH = ROOT / "dot_local/bin/executable_vouch"
sys.path.insert(0, str(PKG))

from vouch import vouch_actions as u  # noqa: E402
from vouch import vouch_cli  # noqa: E402
from vouch import vouch_rules as d  # noqa: E402
from vouch.vouch_ledger import (  # noqa: E402
    OwnerLedger,
    SqliteLedger,
    T3DecisionLedger,
    parse_decision_run,
    parse_jsonl,
    verify_decision_logs,
)


def _write_fake_t3(directory: Path, expected_run_id: str | None = None) -> tuple[Path, Path, Path, Path]:
    """Install a lightweight POSIX sh stub that asserts exact `workflow show <id> --json` arguments."""
    out_file = directory / "t3.stdout"
    err_file = directory / "t3.stderr"
    code_file = directory / "t3.exit"
    out_file.write_text("{}", encoding="utf-8")
    err_file.write_text("", encoding="utf-8")
    code_file.write_text("0", encoding="utf-8")
    id_check = f'[ "$3" = "{expected_run_id}" ]' if expected_run_id else '[ -n "$3" ]'
    script = directory / "t3"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$#" -ne 4 ] || [ "$1" != "workflow" ] || [ "$2" != "show" ] || ! {id_check} || [ "$4" != "--json" ]; then\n'
        '  printf "unexpected args: %s\\n" "$*" >&2\n'
        "  exit 99\n"
        "fi\n"
        f'cat "{out_file}"\n'
        f'cat "{err_file}" >&2\n'
        f'exit "$(cat "{code_file}")"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, out_file, err_file, code_file


def _set_fake_t3(files: tuple[Path, Path, Path, Path], payload: dict | str, exit_code: int = 0, stderr: str = "") -> None:
    _, out_file, err_file, code_file = files
    out_file.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    err_file.write_text(stderr, encoding="utf-8")
    code_file.write_text(str(exit_code), encoding="utf-8")


def _decision_payload(
    run_id: str,
    choice: str,
    *,
    workflow: str = "decision",
    key: str = "tier6-waive-20261220-1",
    answered_by: str = "Main",
    owner_message: str | None = "72923954-5221-4dca-a155-c439d532c935",
    reason: str = "Michael waived in Main: yes waive",
    status: str = "completed",
    outcome: str = "answered",
    answered_at: str = "2026-12-20T19:05:00.286Z",
    step_choice: str | None = None,
    steps_override=None,
) -> dict:
    step_result = {
        "choice": choice if step_choice is None else step_choice,
        "reason": reason,
        "answeredBy": answered_by,
        "answeredAt": answered_at,
    }
    if owner_message is not None:
        step_result["ownerMessage"] = owner_message
    steps = [{"name": "decision", "kind": "ask", "status": "completed", "result": step_result}] if steps_override is None else steps_override
    return {
        "run": {"runId": run_id, "workflow": workflow, "status": status,
                "result": {"outcome": outcome, "key": key, "choice": choice}},
        "steps": steps,
    }


def _write_logs(
    ops: Path,
    run_id: str,
    choice: str,
    *,
    key: str = "tier6-waive-20261220-1",
    answered_by: str = "Main",
    owner_message: str | None = "72923954-5221-4dca-a155-c439d532c935",
    choice_valid: bool = True,
    write_wf: bool = True,
    write_cli: bool = True,
) -> tuple[Path, Path]:
    ops.mkdir(parents=True, exist_ok=True)
    wf = ops / "workflows.jsonl"
    if write_wf:
        wf.write_text(json.dumps({
            "utc": "2026-12-20T19:05:00.349Z", "workflow": "decision", "run": run_id,
            "stage": "decision", "key": key, "outcome": "answered", "choice": choice,
            "choiceValid": choice_valid, "answeredBy": answered_by,
        }) + "\n", encoding="utf-8")
    else:
        wf.write_text("", encoding="utf-8")
    cli = ops / "decision-cli.jsonl"
    if write_cli and owner_message is not None:
        row = {
            "action": "send", "cmd": "decision-answer send", "outcome": "ok",
            "run_id": run_id, "choice": choice, "owner_message": owner_message,
        }
        cli.write_text(json.dumps(row) + "\n", encoding="utf-8")
    elif cli.exists():
        cli.unlink()
    return wf, cli


class T3WaivePure(unittest.TestCase):
    """Pure in-memory tests for SHA-prefix matching, hyphenated slugs, actor rules, routing, and answer_sha (no disk or subprocess I/O)."""

    FP = "c3d99d6398df3532eaa98b90f8b2cf10c234826b3c4b0e3d084a8e8a76dd1e2f"
    SHORT34 = FP[:34]

    def test_t3_sha_prefix_and_slug_verdicts(self):
        cases = [
            (f"waive-{self.FP[:31]}", False, False, False, "31 hex chars is too short"),
            (f"waive-{self.FP[:32]}", False, True, True, "32 hex chars matches prefix"),
            (f"waive-{self.SHORT34}", False, True, True, "34 hex chars matches prefix"),
            (f"waive-{self.SHORT34.upper()}", False, True, True, "case-insensitive prefix"),
            (f"waive-{self.FP[:33]}{'0' if self.FP[33] != '0' else '1'}", False, False, False, "wrong nibble"),
            (f"waive-{self.FP[:34]}{'0' if self.FP[34] != '0' else '1'}", False, False, False, "35th hex diverges"),
            (f"waive-{self.FP}", False, True, True, "full 64 hex matches"),
            (f"waive-{self.FP}0", False, False, False, "65 hex token must not bypass boundary"),
            (f"no-waive-{self.SHORT34}", True, True, False, "negative hyphenated slug"),
            (f"-waive-{self.SHORT34}", False, True, False, "leading hyphen yields empty segment"),
            (f"reject-{self.SHORT34}", True, True, False, "reject slug"),
            (f"do-not-waive-{self.SHORT34}", False, True, False, "non-affirmative slug"),
            (f"non-waive-{self.SHORT34}", False, True, False, "non-affirmative prefix"),
            ("waive-generic", False, False, False, "generic choice without SHA"),
        ]
        for choice, exp_neg, exp_sha, exp_aff, msg in cases:
            with self.subTest(msg=msg):
                row = u.AskRow(id="r", state="answered", options=[choice], answer_choice=1,
                               answered_at="2026-12-20T19:00:00Z", answered_by="Main",
                               source="t3", detail=f"waive {self.FP}")
                self.assertEqual(u.negative_answer(row), exp_neg, msg)
                self.assertEqual(u.sha_named(row, self.FP), exp_sha, msg)
                self.assertEqual(u.affirmed(row, self.FP), exp_aff, msg)

    def test_owner_answer_fault_and_reason_binding(self):
        base = dict(id="r", state="answered", options=[f"waive-{self.SHORT34}"],
                    answer_choice=1, answered_at="2026-12-20T19:00:00Z", source="t3")
        self.assertIsNone(u.owner_answer_fault(u.AskRow(**base, answered_by="Main")))
        self.assertIsNone(u.owner_answer_fault(u.AskRow(**base, answered_by="owner")))
        self.assertEqual(u.owner_answer_fault(u.AskRow(**base, answered_by="Lead")), "not-michael")
        self.assertEqual(u.owner_answer_fault(u.AskRow(**base, answered_by=None)), "not-michael")
        r1 = u.AskRow(**base, answered_by="Main", detail="Michael waived in Main")
        r2 = u.AskRow(**base, answered_by="Main", detail="altered reason text")
        self.assertTrue(u.other_affirmed(r1))
        self.assertNotEqual(u.answer_sha(r1), u.answer_sha(r2))

    def test_legacy_sqlite_keeps_full_sha_and_whole_word_rules(self):
        short_row = u.AskRow(
            id="42", state="answered", options=[f"waive-{self.SHORT34}"],
            answer_choice=1, answered_at="2026-12-20T19:00:00Z", answered_by="michael", source="sqlite",
        )
        self.assertFalse(u.sha_named(short_row, self.FP))
        self.assertFalse(u.affirmed(short_row, self.FP))
        hyphen_row = u.AskRow(
            id="43", state="answered", options=[f"yes-but-hold {self.FP}"],
            answer_choice=1, answered_at="2026-12-20T19:00:00Z", answered_by="michael", source="sqlite",
        )
        self.assertFalse(u.affirmed(hyphen_row, self.FP))
        full_row = u.AskRow(
            id="44", state="answered", options=[f"waive {self.FP}"],
            answer_choice=1, answered_at="2026-12-20T19:00:00Z", answered_by="michael", source="sqlite",
        )
        self.assertTrue(u.sha_named(full_row, self.FP))
        self.assertTrue(u.affirmed(full_row, self.FP))

    def test_parse_decision_id_rejects_unicode_digits_and_routes_by_kind(self):
        all_digit_run = "12345678901234567890123456789012"
        hex_run = "B86308E7BA504BE18EDA55FE7A25FC1B"
        self.assertEqual(d.parse_decision_id(all_digit_run), ("t3", all_digit_run))
        self.assertEqual(d.parse_decision_id(hex_run), ("t3", hex_run.lower()))
        self.assertEqual(d.parse_decision_id("42"), ("sqlite", "42"))
        self.assertEqual(d.parse_decision_id("0" * 29 + "42"), ("sqlite", "0" * 29 + "42"))
        self.assertEqual(d.parse_decision_id("0" * 30 + "42"), ("t3", "0" * 30 + "42"))
        self.assertIsNone(d.parse_decision_id("0" * 31 + "42"))
        self.assertIsNone(d.parse_decision_id("\uff11" * 32))
        self.assertIsNone(d.parse_decision_id("\u00b2" * 32))
        self.assertIsNone(d.parse_decision_id("/tmp/secret"))
        self.assertIsNone(d.parse_decision_id("not-an-id"))

    def test_parse_jsonl_preserves_unicode_line_separators(self):
        raw = '{"note":"before\u2028after\u2029end"}\r\n\n{"ok":true}\n'
        rows = parse_jsonl(raw, "test.jsonl")
        self.assertEqual(rows, [{"note": "before\u2028after\u2029end"}, {"ok": True}])
        with self.assertRaisesRegex(d.LedgerError, "malformed JSON"):
            parse_jsonl("{bad json}\n", "test.jsonl")
        with self.assertRaisesRegex(d.LedgerError, "malformed JSON"):
            parse_jsonl('{"a":1}\r{"b":2}\n', "test.jsonl")
        with self.assertRaises(d.LedgerError) as ctx:
            parse_jsonl("[" * 500_000 + "]" * 500_000 + "\n", "test.jsonl", tag="workflows")
        self.assertEqual(ctx.exception.cause, "workflows-malformed-json")

    def test_parse_decision_run_and_verify_decision_logs(self):
        run_id = "b86308e7ba504be18eda55fe7a25fc1b"
        choice = f"waive-{self.SHORT34}"
        bad_result_list = _decision_payload(run_id, choice)
        bad_result_list["run"]["result"] = []
        bad_result_null = _decision_payload(run_id, choice)
        bad_result_null["run"]["result"] = None
        for bad_payload, expected_cause, msg in (
            (bad_result_list, "t3-result-invalid", "non-dict result list"),
            (bad_result_null, "t3-result-invalid", "non-dict result null"),
            (_decision_payload(run_id, choice, outcome=""), "t3-result-invalid", "empty outcome"),
            (_decision_payload(run_id, choice, outcome=123), "t3-result-invalid", "non-string outcome"),
            (_decision_payload(run_id, choice, status=""), "t3-status-invalid", "empty status"),
            (_decision_payload(run_id, choice, status=None), "t3-status-invalid", "null status"),
            (_decision_payload(run_id, choice, workflow="land"), "t3-run-mismatch", "not decision workflow"),
            (_decision_payload("0" * 32, choice), "t3-run-mismatch", "mismatched runId"),
            (_decision_payload(run_id, choice, key=""), "t3-key-invalid", "empty key"),
            (_decision_payload(run_id, choice, key=None), "t3-key-invalid", "null key"),
            (_decision_payload(run_id, ""), "t3-choice-invalid", "blank choice"),
            (_decision_payload(run_id, choice, steps_override=[]), "t3-step-invalid", "missing decision step"),
            (_decision_payload(run_id, choice, reason=123), "t3-field-invalid", "non-string reason"),
            (_decision_payload(run_id, choice, step_choice=f"waive-{'0' * 34}"), "t3-choice-mismatch", "run/step choice mismatch"),
            (_decision_payload(run_id, choice, steps_override=123), "t3-steps-invalid", "non-list steps int"),
            (_decision_payload(run_id, choice, steps_override=True), "t3-steps-invalid", "non-list steps bool"),
        ):
            with self.subTest(msg=msg):
                with self.assertRaises(d.LedgerError) as ctx:
                    parse_decision_run(run_id, bad_payload)
                self.assertEqual(ctx.exception.cause, expected_cause, msg)

        row_open = parse_decision_run(run_id, _decision_payload(run_id, choice, status="running"))
        self.assertIsInstance(row_open, u.AskRow)
        self.assertEqual(u.owner_answer_fault(row_open), "no-answer")
        row_timeout = parse_decision_run(run_id, _decision_payload(run_id, choice, outcome="timeout"))
        self.assertIsInstance(row_timeout, u.AskRow)
        self.assertEqual(u.owner_answer_fault(row_timeout), "no-answer")

        ok_wf = [{
            "workflow": "decision", "stage": "decision", "run": run_id, "outcome": "answered",
            "key": "tier6-waive-20261220-1", "choice": choice, "choiceValid": True, "answeredBy": "Main",
        }]
        ok_cli = [{
            "cmd": "decision-answer send", "outcome": "ok",
            "run_id": run_id, "choice": choice, "owner_message": "msg-1",
        }]
        verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "Main", "msg-1", ok_wf, ok_cli)
        verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "owner", None,
                             [{**ok_wf[0], "answeredBy": "owner"}], None)
        # A spoken approval: the log says "owner's assistant" in place of the sign-in; a line from before still holds it.
        spoken = "message:mcp:client%3Amade-up-sign-in:thread-send:m1"
        logged = "message:mcp:client%3Aowner's assistant:thread-send:m1"
        for row in (logged, spoken):
            verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "Main", spoken, ok_wf, [{**ok_cli[0], "owner_message": row}])
        with self.assertRaises(d.LedgerError):
            verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "Main", spoken + "2", ok_wf, [{**ok_cli[0], "owner_message": logged}])
        # Direct-owner row with wrong `run` id (every other field matching) must fail.
        with self.assertRaises(d.LedgerError) as ctx:
            verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "owner", None,
                                 [{**ok_wf[0], "answeredBy": "owner", "run": "0" * 32}], None)
        self.assertEqual(ctx.exception.cause, "workflows-missing")
        for wf_rows, cli_rows, expected_cause, msg in (
            ([], ok_cli, "workflows-missing", "missing workflows answered row"),
            ([{**ok_wf[0], "choiceValid": False}], ok_cli, "workflows-mismatch", "choiceValid=False"),
            ([{**ok_wf[0], "key": "other-key"}], ok_cli, "workflows-mismatch", "key mismatch"),
            ([{**ok_wf[0], "answeredBy": "owner"}], ok_cli, "workflows-mismatch", "answeredBy mismatch"),
            (ok_wf, [], "decision-cli-missing", "missing Main relay send"),
            (ok_wf, [{**ok_cli[0], "outcome": "error"}], "decision-cli-missing", "non-ok Main relay send"),
            (ok_wf, [{**ok_cli[0], "run_id": "0" * 32}], "decision-cli-missing", "run_id mismatch"),
            (ok_wf, [{**ok_cli[0], "choice": f"waive-{'0' * 34}"}], "decision-cli-missing", "choice mismatch"),
            (ok_wf, [{**ok_cli[0], "owner_message": "other-msg"}], "decision-cli-missing", "owner_message mismatch"),
        ):
            with self.subTest(msg=msg):
                with self.assertRaises(d.LedgerError) as ctx:
                    verify_decision_logs(run_id, "tier6-waive-20261220-1", choice, "Main", "msg-1", wf_rows, cli_rows)
                self.assertEqual(ctx.exception.cause, expected_cause, msg)


class T3WaiveAdapterAndCli(unittest.TestCase):
    """Adapter tests calling T3DecisionLedger.ask directly plus end-to-end CLI journeys."""

    RUN_ID = "b86308e7ba504be18eda55fe7a25fc1b"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.ops = self.root / "state/agent-ops"
        self.report = self.root / "REPORT.md"
        self.report.write_text("report body\n", encoding="utf-8")
        self.fp = d.fingerprint(self.report.read_bytes())
        self.short34 = self.fp[:34]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_t3_decision_ledger_subprocess_errors_and_invalid_utf8(self):
        choice = f"waive-{self.short34}"
        fake = _write_fake_t3(self.bin_dir, expected_run_id=self.RUN_ID)
        wf, cli = _write_logs(self.ops, self.RUN_ID, choice)
        ledger = T3DecisionLedger(str(fake[0]), str(wf), str(cli))

        # Exact missing-run message -> None; unrelated "not found" errors -> LedgerError.
        _set_fake_t3(fake, "", exit_code=1, stderr=f"Workflow run {self.RUN_ID} was not found.\n")
        self.assertIsNone(ledger.ask(self.RUN_ID))
        for err_msg in ("t3: command not found\n", "configuration file not found\n"):
            with self.subTest(stderr=err_msg):
                _set_fake_t3(fake, "", exit_code=1, stderr=err_msg)
                with self.assertRaisesRegex(d.LedgerError, "failed"):
                    ledger.ask(self.RUN_ID)

        # Composed wiring checks: removing verify_decision_logs or choice matching must fail these.
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice))
        _write_logs(self.ops, self.RUN_ID, f"waive-{'0' * 34}")
        with self.assertRaises(d.LedgerError) as ctx:
            ledger.ask(self.RUN_ID)
        self.assertEqual(ctx.exception.cause, "workflows-mismatch")
        _write_logs(self.ops, self.RUN_ID, choice, write_cli=False)
        cli.write_text(json.dumps({
            "action": "send", "cmd": "decision-answer send", "outcome": "ok",
            "run_id": self.RUN_ID, "choice": f"waive-{'0' * 34}",
            "owner_message": "72923954-5221-4dca-a155-c439d532c935",
        }) + "\n", encoding="utf-8")
        with self.assertRaises(d.LedgerError) as ctx:
            ledger.ask(self.RUN_ID)
        self.assertEqual(ctx.exception.cause, "decision-cli-missing")

        # Bare CR in workflows.jsonl must not be translated to LF by _read_jsonl.
        wf.write_bytes(b'{"a":1}\r{"b":2}\n')
        with self.assertRaises(d.LedgerError) as ctx:
            ledger.ask(self.RUN_ID)
        self.assertEqual(ctx.exception.cause, "workflows-malformed-json")

        # Invalid UTF-8 in workflows.jsonl (with matching payload and decision-cli.jsonl restored) -> distinct cause.
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice))
        _write_logs(self.ops, self.RUN_ID, choice)
        wf.write_bytes(b"\xff\xfeinvalid-utf8")
        with self.assertRaisesRegex(d.LedgerError, "cannot read") as ctx:
            ledger.ask(self.RUN_ID)
        self.assertEqual(ctx.exception.cause, "workflows-read-error")

        # Deeply nested JSON from `t3 workflow show` stdout -> LedgerError (not uncaught RecursionError).
        fake[1].write_text("[" * 500_000 + "]" * 500_000, encoding="utf-8")
        fake[2].write_text("", encoding="utf-8")
        fake[3].write_text("0", encoding="utf-8")
        with self.assertRaises(d.LedgerError) as ctx:
            ledger.ask(self.RUN_ID)
        self.assertEqual(ctx.exception.cause, "t3-invalid-json")

        # Invalid UTF-8 from `t3 workflow show` stdout -> LedgerError (not uncaught UnicodeDecodeError).
        _write_logs(self.ops, self.RUN_ID, choice)
        fake[1].write_bytes(b"\xff\xfe")
        fake[2].write_text("", encoding="utf-8")
        fake[3].write_text("0", encoding="utf-8")
        with self.assertRaisesRegex(d.LedgerError, "cannot run t3 workflow show"):
            ledger.ask(self.RUN_ID)

    def test_owner_ledger_routes_all_digit_32_hex_and_numeric_id(self):
        choice = f"waive-{self.short34}"
        all_digit = "12345678901234567890123456789012"
        db_file = self.root / "ledger.sqlite"
        with sqlite3.connect(db_file) as con:
            con.execute(
                "CREATE TABLE asks (id INTEGER PRIMARY KEY, state TEXT, question TEXT, summary TEXT, evidence TEXT, "
                "cites TEXT, recommendation TEXT, why TEXT, answer TEXT, answer_other TEXT, answer_choice INTEGER, "
                "answered_at TEXT, answered_by TEXT, closed_by TEXT, options TEXT)"
            )
            con.execute(
                "INSERT INTO asks (id, state, answered_at, answered_by, answer_choice, options) VALUES (?, ?, ?, ?, ?, ?)",
                (42, "answered", "2026-12-20T19:00:00Z", "michael", 1, json.dumps([f"waive {self.fp}"])),
            )
        bin_digit = self.root / "bin_digit"
        bin_digit.mkdir()
        fake_all_digit = _write_fake_t3(bin_digit, expected_run_id=all_digit)
        _set_fake_t3(fake_all_digit, _decision_payload(all_digit, choice))
        wf_d, cli_d = _write_logs(self.root / "ops_digit", all_digit, choice)
        owner = OwnerLedger(sqlite=SqliteLedger(str(db_file)), t3=T3DecisionLedger(str(fake_all_digit[0]), str(wf_d), str(cli_d)))
        self.assertEqual(owner.ask(all_digit).source, "t3")
        self.assertEqual(owner.ask("42").source, "sqlite")
        # 31-digit padded alias still reaches SQLite row 42; 32-digit routes only to T3; 33-digit is refused without querying SQLite.
        padded_31 = "0" * 29 + "42"
        padded_32 = "0" * 30 + "42"
        padded_33 = "0" * 31 + "42"
        self.assertEqual(SqliteLedger(str(db_file)).ask(padded_32).id, "42")
        bin_pad = self.root / "bin_pad"
        bin_pad.mkdir()
        fake_pad = _write_fake_t3(bin_pad, expected_run_id=padded_32)
        _set_fake_t3(fake_pad, "", exit_code=1, stderr=f"Workflow run {padded_32} was not found.\n")
        owner_pad = OwnerLedger(sqlite=SqliteLedger(str(db_file)), t3=T3DecisionLedger(str(fake_pad[0]), str(wf_d), str(cli_d)))
        self.assertEqual(owner_pad.ask(padded_31).source, "sqlite")
        self.assertIsNone(owner_pad.ask(padded_32))
        self.assertIsNone(owner_pad.ask(padded_33))

    def test_cli_waive_and_verify_main_and_direct_owner(self):
        choice = f"waive-{self.short34}"
        vouch_log = self.root / "vouch.jsonl"
        env = dict(os.environ, HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"),
                   PATH=f"{self.bin_dir}:{os.environ.get('PATH', '')}", VOUCH_LOG=str(vouch_log))
        fake = _write_fake_t3(self.bin_dir, expected_run_id=self.RUN_ID)
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice))
        _write_logs(self.ops, self.RUN_ID, choice)

        def run_cli(*args: str, stdin: str | None = None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            run_env = {**env, **extra_env} if extra_env else env
            return subprocess.run([str(VOUCH), *args], input=stdin, env=run_env, cwd=self.root,
                                  text=True, capture_output=True, timeout=15)

        def run_inproc(*args: str) -> int:
            saved = {k: os.environ.get(k) for k in ("HOME", "XDG_STATE_HOME", "PATH", "VOUCH_LOG")}
            os.environ.update(HOME=env["HOME"], XDG_STATE_HOME=env["XDG_STATE_HOME"], PATH=env["PATH"], VOUCH_LOG=env["VOUCH_LOG"])
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    return vouch_cli.main(list(args))
            finally:
                for key, old in saved.items():
                    if old is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old

        def record_failed_review(target: Path) -> None:
            reviewer = {"name": "neon", "model": "gemini-4-neon"}
            seats = self.root / ".config/agent-harness/seat-models.json"
            seats.parent.mkdir(parents=True, exist_ok=True)
            seats.write_text(json.dumps(dict(reviewers=[reviewer, dict(name="astra", model="gpt-6.3-astra")])))
            checked = run_cli("check", str(target), "--by", "alice", "--json", extra_env={"VOUCH_WORKFLOW_INTERNAL": "1"})
            self.assertEqual(checked.returncode, 0, checked.stderr + checked.stdout)
            receipt = json.loads(checked.stdout)
            replies = {"neon": {"model": reviewer["model"], "tries": [{"reader": "r-n", "reply": {"file_sha256": receipt["sha256"], "unread": [], "findings": [
                {"kind": "hidden-risk", "section": "1", "detail": "omission", "misleads": "Thinks it can be undone"}]}}]}}
            replies["astra"] = dict(model="gpt-6.3-astra", tries=[dict(reader="r-a", reply=dict(
                file_sha256=receipt["sha256"], unread=[], findings=[]))])
            judged = run_cli("judge", str(target), "--submission", receipt["submission"], stdin=json.dumps(replies), extra_env={"VOUCH_WORKFLOW_INTERNAL": "1"})
            self.assertEqual(judged.returncode, 0, judged.stderr + judged.stdout)

        record_failed_review(self.report)
        # Repeated refusal-logging cases run in-process (keeping real subprocess coverage for both waiver journeys).
        t3_secret = "SECRET-T3-STDERR-MARKER-99"
        _set_fake_t3(fake, "", exit_code=1, stderr=f"{t3_secret}\n")
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "test"), 1)
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice))

        secret_like = "/tmp/secret-path-token"
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", secret_like, "--reason", "test"), 1)
        padded_33 = "0" * 31 + "42"
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", padded_33, "--reason", "test"), 1)

        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice, status=None))
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "test"), 1)

        bad_res = _decision_payload(self.RUN_ID, choice)
        bad_res["run"]["result"] = []
        _set_fake_t3(fake, bad_res)
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "test"), 1)

        _set_fake_t3(fake, _decision_payload(self.RUN_ID, ""))
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "test"), 1)
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice))

        _write_logs(self.ops, self.RUN_ID, choice, write_cli=False)
        self.assertEqual(run_inproc("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "accepted in Main"), 1)
        _write_logs(self.ops, self.RUN_ID, choice)

        w = run_cli("waive", str(self.report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "accepted in Main")
        self.assertEqual(w.returncode, 0, w.stderr + w.stdout)
        v = run_cli("verify", "--json", str(self.report))
        self.assertEqual(v.returncode, 0, v.stderr + v.stdout)
        data = json.loads(v.stdout)
        self.assertEqual(data["state"], "waived")
        self.assertTrue(data["sign_off"])
        self.assertEqual(data["failed"], ["recall"])

        # Mutating T3 `reason` invalidates verify via `answer_sha`.
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, choice, reason="altered reason text"))
        v2 = run_cli("verify", "--json", str(self.report))
        self.assertEqual(v2.returncode, 1)
        data2 = json.loads(v2.stdout)
        self.assertEqual(data2["state"], "failed")
        self.assertFalse(data2["sign_off"])

        # Assert VOUCH_LOG recorded safe cause codes and validated decision ids only (no raw paths/secrets/detail).
        raw_log = vouch_log.read_text(encoding="utf-8")
        self.assertNotIn(str(self.report), raw_log)
        self.assertNotIn(str(self.ops / "decision-cli.jsonl"), raw_log)
        self.assertNotIn(t3_secret, raw_log)
        self.assertNotIn(secret_like, raw_log)
        self.assertNotIn(padded_33, raw_log)
        log_rows = [json.loads(line) for line in raw_log.splitlines() if line.strip()]
        invalid_rows = [r for r in log_rows if r.get("action") == "waive" and r.get("why") == "no-ask"]
        self.assertEqual(len(invalid_rows), 2)
        for row in invalid_rows:
            self.assertNotIn("decision", row)
        refused_rows = [r for r in log_rows if r.get("action") == "waive" and r.get("why") == "ledger"]
        self.assertEqual([(r["cause"], r["decision"]) for r in refused_rows], [
            ("t3-exit-error", self.RUN_ID),
            ("t3-status-invalid", self.RUN_ID),
            ("t3-result-invalid", self.RUN_ID),
            ("t3-choice-invalid", self.RUN_ID),
            ("decision-cli-read-error", self.RUN_ID),
        ])
        for row in refused_rows:
            self.assertNotIn("detail", row)
        waived_rows = [r for r in log_rows if r.get("action") == "waive" and r.get("outcome") == "waived"]
        self.assertEqual(len(waived_rows), 1)
        self.assertEqual(waived_rows[0]["decision"], self.RUN_ID)
        failed_verify = [r for r in log_rows if r.get("action") == "verify" and r.get("outcome") == "not-passed"]
        self.assertEqual(len(failed_verify), 1)
        self.assertEqual(failed_verify[0]["fp"], waived_rows[0]["fp"])
        self.assertEqual(failed_verify[0]["waive_fault"], "answer-sha-mismatch")
        self.assertEqual(failed_verify[0]["decision"], self.RUN_ID)

        # Direct owner click succeeds through `waive` and `verify` with no decision-cli.jsonl send row.
        direct_report = self.root / "DIRECT.md"
        direct_report.write_text("direct owner report\n", encoding="utf-8")
        direct_fp = d.fingerprint(direct_report.read_bytes())
        direct_choice = f"waive-{direct_fp[:34]}"
        _set_fake_t3(fake, _decision_payload(self.RUN_ID, direct_choice, answered_by="owner", owner_message=None))
        _write_logs(self.ops, self.RUN_ID, direct_choice, answered_by="owner", owner_message=None, write_cli=False)
        record_failed_review(direct_report)
        wd = run_cli("waive", str(direct_report), "--by", "owner", "--decision", self.RUN_ID, "--reason", "owner clicked card")
        self.assertEqual(wd.returncode, 0, wd.stderr + wd.stdout)
        vd = run_cli("verify", "--json", str(direct_report))
        self.assertEqual(vd.returncode, 0, vd.stderr + vd.stdout)
        self.assertTrue(json.loads(vd.stdout)["sign_off"])


if __name__ == "__main__":
    unittest.main()
