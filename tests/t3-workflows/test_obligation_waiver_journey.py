#!/usr/bin/env python3
"""Journeys for obl waive and head-pinned waiver verification in owner-answers.ts.

Runs cli.ts as a real subprocess (and owner-answers against a scratch SQLite store) with no mocks.

    python3 tests/t3-workflows/test_obligation_waiver_journey.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
KERNEL = REPO / "dot_local" / "share" / "agent-harness" / "obligation_kernel"
CLI = KERNEL / "cli.ts"
OWNER_ANSWERS_BIN = REPO / "dot_local" / "bin" / "executable_owner-answers"
FIXTURES = Path(__file__).parent / "fixtures" / "obligation-gate"

AGENT_SESSION_MARKERS = [
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_AGENT_SDK_VERSION",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "PI_SESSION_FILE",
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "T3CODE_THREAD_ID",
    "COORDINATOR_SEAT",
    "T3_SEAT",
]
MAIN_THREAD = "a6ef7baf-c273-4a3e-91f8-535cef4d7aaf"

HEAD_A = "a" * 40
HEAD_B = "b" * 40
TREE_A = "1" * 40
BASE_A = "0" * 40
ISSUE_URL = "https://github.com/cartwmic/dotfiles/issues/9"
PLANE_KEY = "WORK-12"


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_contract(extra_rows: list[dict] | None = None) -> dict:
    rows = [
        {
            "id": "suite",
            "text_sha256": sha256("suite"),
            "source": "standing",
            "scope": "standing",
            "proof": {"kind": "static"},
        },
        {
            "id": "judge-reviewer-a",
            "text_sha256": sha256("judge-reviewer-a"),
            "source": "standing",
            "scope": "standing",
            "proof": {"kind": "judge", "legacy_review_ok": True},
        },
        {
            "id": "judge-neon",
            "text_sha256": sha256("judge-neon"),
            "source": "standing",
            "scope": "standing",
            "proof": {"kind": "judge", "legacy_review_ok": True},
        },
        {
            "id": "owner-intent",
            "text_sha256": sha256("owner-intent"),
            "source": "owner",
            "scope": "owner",
            "proof": {"kind": "owner"},
        },
    ]
    if extra_rows:
        rows.extend(extra_rows)
    return {"schema": 1, "rows": rows, "not_rows": []}


def make_target(head: str = HEAD_A) -> dict:
    return {"head": head, "tree": TREE_A, "base": BASE_A, "author": "change-builder"}


def make_evidence(
    *,
    head: str = HEAD_A,
    suite_exit: int = 0,
    reviewer_a: str = "pass",
    neon: str = "pass",
    owner_ref: str = "t3:wf-1:approve-plan",
    extra: list[dict] | None = None,
) -> list[dict]:
    items = [
        {
            "row": "suite",
            "kind": "static",
            "producer": "suite-proof",
            "command": "pytest",
            "head": head,
            "tree": TREE_A,
            "base": BASE_A,
            "status": "ok",
            "exit": suite_exit,
            "skipped": 0,
        },
        {
            "row": "judge-reviewer-a",
            "kind": "judge",
            "producer": "reviewer-a",
            "head": head,
            "verdict": reviewer_a,
            "citations": [],
            "legacy": True,
        },
        {
            "row": "judge-neon",
            "kind": "judge",
            "producer": "neon",
            "head": head,
            "verdict": neon,
            "citations": [],
            "legacy": True,
        },
        {
            "row": "owner-intent",
            "kind": "owner",
            "producer": "owner-answers",
            "owner_ref": owner_ref,
        },
    ]
    if extra:
        items.extend(extra)
    return items


def approve_answer(
    ref: str = "t3:wf-1:approve-plan",
    *,
    session: dict | None = None,
    message: dict | None = None,
) -> dict:
    if session is None and message is None:
        session = {"id": "s-approve", "deviceType": "mobile"}
    return {
        "ref": ref,
        "choice": "approve",
        "openedAt": "2026-12-16T10:00:00.000Z",
        "answeredAt": "2026-12-16T10:05:00.000Z",
        "answeredBy": "Michael",
        "session": session,
        "ownerMessage": message,
    }


def waiver_answer(
    ref: str = "t3:wf-1:waive-1",
    *,
    choice: str = "waive",
    msg_id: str = "msg-w1",
    text: str = f"waive suite on {HEAD_A}",
    created_by: str = "user",
    creation_source: str = "mobile",
    created_at: str = "2026-12-16T10:02:00.000Z",
    opened_at: str = "2026-12-16T10:00:00.000Z",
    answered_at: str = "2026-12-16T10:05:00.000Z",
    answered_by: str | None = "Michael",
    session: dict | None = None,
    include_message: bool = True,
    explicit_row: object = None,
    explicit_head: object = None,
) -> dict:
    entry: dict = {
        "ref": ref,
        "choice": choice,
        "openedAt": opened_at,
        "answeredAt": answered_at,
        "answeredBy": answered_by,
        "session": session,
        "ownerMessage": (
            {
                "id": msg_id,
                "createdBy": created_by,
                "creationSource": creation_source,
                "createdAt": created_at,
                "text": text,
            }
            if include_message
            else None
        ),
    }
    if explicit_row is not None:
        entry["row"] = explicit_row
    if explicit_head is not None:
        entry["head"] = explicit_head
    return entry


class WaiverJourney(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="obl-waiver-")
        self.tmp = Path(self._td.name)
        self.log_path = self.tmp / "obl.jsonl"
        self.state = self.tmp / "state"
        self.counter = 0

    def tearDown(self) -> None:
        self._td.cleanup()

    def write_json(self, name: str, data: object) -> Path:
        path = self.tmp / name
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path

    def next_name(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}.json"

    def clean_env(self, *, mode: str | None = "enforce", thread_id: str | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("OBL_")}
        for marker in AGENT_SESSION_MARKERS:
            env.pop(marker, None)
        env["OBL_LOG"] = str(self.log_path)
        env["XDG_STATE_HOME"] = str(self.state)
        if mode is not None:
            env["OBLIGATIONS_MODE"] = mode
        else:
            env.pop("OBLIGATIONS_MODE", None)
        if thread_id is not None:
            env["T3CODE_THREAD_ID"] = thread_id
        return env

    def obl(self, *args: str, mode: str | None = "enforce", thread_id: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), *args],
            capture_output=True,
            text=True,
            env=self.clean_env(mode=mode, thread_id=thread_id),
            cwd=str(self.tmp),
        )

    def log_rows(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_missing_owner_message_or_answers_refuses_not_owner_and_logs(self) -> None:
        contract_path = self.write_json(self.next_name("c"), make_contract())
        before = contract_path.read_bytes()
        frozen = self.obl("freeze", "--contract", str(contract_path), "--sentences", str(self.write_json(
            "s.json", [r["text_sha256"] for r in make_contract()["rows"]]
        )))
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        frozen_sha = frozen.stdout.strip().split(" ")[1]

        no_answers = self.obl(
            "waive",
            "--contract", str(contract_path),
            "--row", "suite",
            "--head", HEAD_A,
            "--reason", "flaky test",
            "--followup", ISSUE_URL,
        )
        self.assertEqual(no_answers.returncode, 1, no_answers.stdout + no_answers.stderr)
        self.assertEqual(no_answers.stdout, "REFUSED waive row=suite reason=not-owner\n")
        self.assertEqual(contract_path.read_bytes(), before)

        row = self.log_rows()[-1]
        self.assertEqual(row["cmd"], "waive")
        self.assertEqual(row["outcome"], "refused")
        self.assertEqual(row["verdict"], "refused")
        self.assertEqual(row["contract_sha256"], frozen_sha)
        self.assertEqual(row["head"], HEAD_A)
        self.assertEqual(row["row"], "suite")
        self.assertEqual(row["followup"], ISSUE_URL)
        self.assertEqual(row["reason"], "not-owner")

        answers_path = self.write_json(self.next_name("a"), {"schema": 1, "answers": [waiver_answer()]})
        no_msg = self.obl(
            "waive",
            "--contract", str(contract_path),
            "--row", "suite",
            "--head", HEAD_A,
            "--reason", "flaky test",
            "--followup", ISSUE_URL,
            "--owner-answers", str(answers_path),
        )
        self.assertEqual(no_msg.returncode, 1, no_msg.stdout + no_msg.stderr)
        self.assertEqual(no_msg.stdout, "REFUSED waive row=suite reason=not-owner\n")
        self.assertEqual(contract_path.read_bytes(), before)

    def test_agent_session_only_and_card_ref_only_waives_refused_and_exporter_works(self) -> None:
        contract_path = self.write_json(self.next_name("c"), make_contract())
        before = contract_path.read_bytes()

        bad_answers = [
            ("agent createdBy", waiver_answer(msg_id="m-agent", created_by="agent"), "m-agent"),
            ("server source", waiver_answer(msg_id="m-srv", creation_source="server"), "m-srv"),
            ("mcp source", waiver_answer(msg_id="m-mcp", creation_source="mcp"), "m-mcp"),
            ("pending null answeredBy", waiver_answer(msg_id="m-pend", answered_by=None), "m-pend"),
            ("approve choice", waiver_answer(msg_id="m-app", choice="approve"), "m-app"),
            ("createdAt == openedAt", waiver_answer(msg_id="m-eq-open", created_at="2026-12-16T10:00:00.000Z"), "m-eq-open"),
            ("createdAt == answeredAt", waiver_answer(msg_id="m-eq-ans", created_at="2026-12-16T10:05:00.000Z"), "m-eq-ans"),
        ]
        for label, ans, msg_id in bad_answers:
            with self.subTest(label):
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [ans]})
                res = self.obl(
                    "waive", "--contract", str(contract_path), "--row", "suite", "--head", HEAD_A,
                    "--reason", "why", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", msg_id,
                )
                self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"), label)

        # Session-only waivers (ownerMessage=null) are always refused even with explicit matching row/head and mobile/desktop session.
        for device in ("mobile", "desktop"):
            for choice in ("waive", "override"):
                sess_ans = waiver_answer(
                    ref=f"t3:wf-1:sess-{device}-{choice}",
                    choice=choice,
                    session={"id": "sess-1", "deviceType": device},
                    include_message=False,
                    explicit_row="suite",
                    explicit_head=HEAD_A,
                )
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [sess_ans]})
                for owner_msg in (sess_ans["ref"], "sess-1"):
                    res = self.obl(
                        "waive", "--contract", str(contract_path), "--row", "suite", "--head", HEAD_A,
                        "--reason", "why", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", owner_msg,
                    )
                    self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        # Card-reference-only waiver refused when --owner-message passes entry.ref; succeeds with exact ownerMessage.id.
        card_ans = waiver_answer(
            ref="t3:wf-1:card-waive",
            msg_id="msg-real-1",
            explicit_row="suite",
            explicit_head=HEAD_A,
        )
        ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [card_ans]})
        by_card_ref = self.obl(
            "waive", "--contract", str(contract_path), "--row", "suite", "--head", HEAD_A,
            "--reason", "flaky", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "t3:wf-1:card-waive",
        )
        self.assertEqual((by_card_ref.returncode, by_card_ref.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))
        self.assertEqual(contract_path.read_bytes(), before)

        by_msg_id = self.obl(
            "waive", "--contract", str(contract_path), "--row", "suite", "--head", HEAD_A,
            "--reason", "flaky", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "msg-real-1",
        )
        self.assertEqual(by_msg_id.returncode, 0, by_msg_id.stdout + by_msg_id.stderr)
        self.assertTrue(by_msg_id.stdout.startswith(f"ACCEPTED waive row=suite head={HEAD_A} digest="))

        # End-to-end through the real Python owner-answers exporter from a scratch T3 SQLite store.
        db = self.tmp / "statev2.sqlite"
        con = sqlite3.connect(db)
        con.executescript((FIXTURES / "store-schema.sql").read_text())
        con.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?, ?, ?)",
            ("m-db-1", "2026-12-16T10:02:00.000Z", json.dumps({
                "createdBy": "user", "creationSource": "web", "text": f"override judge-reviewer-a on {HEAD_A}.",
            })),
        )
        con.execute(
            "INSERT INTO workflow_steps VALUES (?, ?, 'ask', ?, ?)",
            ("wf-db", "waive-step", "2026-12-16T10:00:00.000Z", json.dumps({
                "choice": "override", "answeredAt": "2026-12-16T10:05:00.000Z",
                "answeredBy": "Michael", "ownerMessage": "m-db-1",
            })),
        )
        con.commit()
        con.close()
        exported = self.tmp / "exported.json"
        exp = subprocess.run(
            [sys.executable, str(OWNER_ANSWERS_BIN), "--store", str(db), "--out", str(exported)],
            capture_output=True, text=True,
            env={**self.clean_env(), "OWNER_ANSWERS_LOG": str(self.tmp / "owner-answers.jsonl")},
        )
        self.assertEqual(exp.returncode, 0, exp.stdout + exp.stderr)
        db_waive = self.obl(
            "waive", "--contract", str(contract_path), "--row", "judge-reviewer-a", "--head", HEAD_A,
            "--reason", "reviewer misread revert", "--followup", ISSUE_URL,
            "--owner-answers", str(exported), "--owner-message", "m-db-1",
        )
        self.assertEqual(db_waive.returncode, 0, db_waive.stdout + db_waive.stderr)

    def test_exact_command_grammar_case_sensitivity_and_strict_rejections(self) -> None:
        accepted_cases = [
            ("plain waive", "suite", HEAD_A, "waive", f"waive suite on {HEAD_A}"),
            ("capitalized Waive with period", "suite", HEAD_A, "waive", f"Waive suite on {HEAD_A}."),
            ("outer whitespace override with period", "judge-reviewer-a", HEAD_A, "override", f"  override judge-reviewer-a on {HEAD_A}.  \n"),
        ]
        for label, row, head, choice, msg_text in accepted_cases:
            with self.subTest(label):
                cp = self.write_json(self.next_name("c"), make_contract())
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
                    waiver_answer(choice=choice, msg_id="m-ok", text=msg_text),
                ]})
                res = self.obl(
                    "waive", "--contract", str(cp), "--row", row, "--head", head,
                    "--reason", "known flake", "--followup", ISSUE_URL,
                    "--owner-answers", str(ap), "--owner-message", "m-ok",
                )
                self.assertEqual(res.returncode, 0, f"{label}: {res.stdout}{res.stderr}")

        rejected_texts = [
            ("row uppercase mismatch", "suite", f"waive SUITE on {HEAD_A}"),
            ("head uppercase mismatch", "suite", f"waive suite on {HEAD_A.upper()}"),
            ("extra prose trailing", "suite", f"waive suite on {HEAD_A} because flaky"),
            ("multi-sentence prose for judge-neon", "judge-neon", f"Waive judge-neon on {HEAD_A}. Keep suite required."),
            ("multi-sentence prose for suite", "suite", f"Waive judge-neon on {HEAD_A}. Keep suite required."),
            ("extra prose leading", "suite", f"Please waive suite on {HEAD_A}"),
            ("question trailing mark", "suite", f"waive suite on {HEAD_A}?"),
            ("question form", "suite", f"Should we waive suite on {HEAD_A}?"),
            ("negation do not", "suite", f"do not waive suite on {HEAD_A}"),
            ("negation never", "suite", f"never override suite on {HEAD_A}"),
            ("extra target with and", "suite", f"waive judge-neon and suite on {HEAD_A}"),
            ("extra target with comma", "suite", f"waive judge-neon, suite on {HEAD_A}"),
            ("extra head target", "suite", f"waive suite on {HEAD_A} and {HEAD_B}"),
            ("two commands in one message", "suite", f"waive judge-neon on {HEAD_A}. waive suite on {HEAD_B}."),
            ("non-canonical on commit", "judge-reviewer-a", f"override judge-reviewer-a on commit {HEAD_A}"),
            ("non-canonical key:val", "suite", f"waive row:suite head:{HEAD_A}"),
            ("backticked tokens", "suite", f"waive `suite` on `{HEAD_A}`"),
            ("double trailing period", "suite", f"waive suite on {HEAD_A}.."),
            ("double inner space", "suite", f"waive  suite on {HEAD_A}"),
            ("tab separator", "suite", f"waive suite\ton {HEAD_A}"),
            ("newline separator", "suite", f"waive suite\non {HEAD_A}"),
            ("wrong row", "suite", f"waive judge-neon on {HEAD_A}"),
            ("wrong head", "suite", f"waive suite on {HEAD_B}"),
            ("row suffix collision", "suite", f"waive suite-extra on {HEAD_A}"),
            ("row dot collision", "suite", f"waive suite.extra on {HEAD_A}"),
            ("row colon collision", "suite", f"waive suite:extra on {HEAD_A}"),
            ("row slash collision", "suite", f"waive foo/suite on {HEAD_A}"),
            ("head suffix collision", "suite", f"waive suite on {HEAD_A}extra"),
        ]
        cp = self.write_json(self.next_name("c"), make_contract())
        for label, target_row, msg_text in rejected_texts:
            with self.subTest(label):
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
                    waiver_answer(msg_id="m-bad", text=msg_text),
                ]})
                res = self.obl(
                    "waive", "--contract", str(cp), "--row", target_row, "--head", HEAD_A,
                    "--reason", "reason", "--followup", PLANE_KEY,
                    "--owner-answers", str(ap), "--owner-message", "m-bad",
                )
                self.assertEqual((res.returncode, res.stdout), (1, f"REFUSED waive row={target_row} reason=not-owner\n"), label)

        # Explicit row/head mismatch on answer row refuses even if ownerMessage matches.
        for label, exp_r, exp_h in [
            ("explicit row mismatch", "judge-neon", HEAD_A),
            ("explicit head mismatch", "suite", HEAD_B),
            ("explicit row non-string", 123, HEAD_A),
        ]:
            with self.subTest(label):
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
                    waiver_answer(msg_id="m-exp", explicit_row=exp_r, explicit_head=exp_h),
                ]})
                res = self.obl(
                    "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
                    "--reason", "reason", "--followup", PLANE_KEY,
                    "--owner-answers", str(ap), "--owner-message", "m-exp",
                )
                self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"), label)

    def test_duplicate_key_poisoning_and_approve_preservation(self) -> None:
        cp = self.write_json(self.next_name("c"), make_contract())

        # 1. Two entries sharing ref with distinct ownerMessage.ids -> both msgIds poisoned for waivers.
        dup_ref = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            waiver_answer(ref="t3:wf:dup", msg_id="m-dup-1"),
            waiver_answer(ref="t3:wf:dup", msg_id="m-dup-2"),
        ]})
        for mid in ("m-dup-1", "m-dup-2"):
            res = self.obl(
                "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
                "--reason", "r", "--followup", PLANE_KEY, "--owner-answers", str(dup_ref), "--owner-message", mid,
            )
            self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        # 2. Two entries sharing ownerMessage.id with distinct refs -> msgId poisoned for waivers.
        dup_msg = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            waiver_answer(ref="t3:wf:a1", msg_id="m-shared"),
            waiver_answer(ref="t3:wf:a2", msg_id="m-shared"),
        ]})
        res = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "r", "--followup", PLANE_KEY, "--owner-answers", str(dup_msg), "--owner-message", "m-shared",
        )
        self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        # 3. Malformed second entry reusing ownerMessage.id or ref poisons the valid waiver entry.
        malformed_msg = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            waiver_answer(ref="t3:wf:good1", msg_id="m-poison-1"),
            {"ref": 999, "ownerMessage": {"id": "m-poison-1"}},
        ]})
        res = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "r", "--followup", PLANE_KEY, "--owner-answers", str(malformed_msg), "--owner-message", "m-poison-1",
        )
        self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        malformed_ref = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            waiver_answer(ref="t3:wf:good2", msg_id="m-poison-2"),
            {"ref": "t3:wf:good2", "ownerMessage": None},
        ]})
        res = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "r", "--followup", PLANE_KEY, "--owner-answers", str(malformed_ref), "--owner-message", "m-poison-2",
        )
        self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        # 4. Two distinct approve cards sharing one ownerMessage.id both remain verified for evaluate.
        shared_approve_msg = {
            "id": "m-approve-shared", "createdBy": "user", "creationSource": "mobile",
            "createdAt": "2026-12-16T10:02:00.000Z", "text": "approve both plans",
        }
        ap_shared = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            approve_answer("t3:wf-1:plan-a", session=None, message=shared_approve_msg),
            approve_answer("t3:wf-1:plan-b", session=None, message=shared_approve_msg),
        ]})
        tp = self.write_json(self.next_name("t"), make_target(HEAD_A))
        for ref in ("t3:wf-1:plan-a", "t3:wf-1:plan-b"):
            ep = self.write_json(self.next_name("e"), make_evidence(owner_ref=ref))
            ev = self.obl("evaluate", "--contract", str(cp), "--evidence", str(ep), "--target", str(tp), "--owner-answers", str(ap_shared))
            self.assertEqual(ev.returncode, 0, ev.stdout + ev.stderr)
            self.assertIn("VERDICT holds", ev.stdout)

        # 5. Direct mobile/desktop session approval without ownerMessage still holds.
        for dev in ("mobile", "desktop"):
            ap_sess = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
                approve_answer("t3:wf-1:approve-plan", session={"id": f"s-{dev}", "deviceType": dev}, message=None),
            ]})
            ep = self.write_json(self.next_name("e"), make_evidence(owner_ref="t3:wf-1:approve-plan"))
            ev = self.obl("evaluate", "--contract", str(cp), "--evidence", str(ep), "--target", str(tp), "--owner-answers", str(ap_sess))
            self.assertEqual(ev.returncode, 0, ev.stdout + ev.stderr)
            self.assertIn("VERDICT holds", ev.stdout)

    def test_off_limits_rails_refused_in_waive_and_evaluate(self) -> None:
        rail_rows = [
            {"id": "leaked-secret", "text_sha256": sha256("s1"), "source": "standing", "scope": "standing", "proof": {"kind": "static"}},
            {"id": "store-corrupt", "text_sha256": sha256("s2"), "source": "standing", "scope": "standing", "proof": {"kind": "static"}},
            {"id": "signed-file-mutation", "text_sha256": sha256("s3"), "source": "standing", "scope": "standing", "proof": {"kind": "static"}},
            {"id": "W-DENY", "text_sha256": sha256("wdeny"), "source": "standing", "scope": "standing", "proof": {"kind": "observe", "watched": ["signed.txt"]}},
        ]
        contract = make_contract(rail_rows)
        cp = self.write_json(self.next_name("c"), contract)

        for rail in ("leaked-secret", "store-corrupt", "signed-file-mutation", "W-DENY"):
            with self.subTest(rail):
                ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
                    waiver_answer(ref=f"t3:wf:{rail}", msg_id=f"m-{rail}", text=f"waive {rail} on {HEAD_A}"),
                ]})
                res = self.obl(
                    "waive", "--contract", str(cp), "--row", rail, "--head", HEAD_A,
                    "--reason", "cannot waive", "--followup", ISSUE_URL,
                    "--owner-answers", str(ap), "--owner-message", f"m-{rail}",
                )
                self.assertEqual((res.returncode, res.stdout), (1, f"REFUSED waive row={rail} reason=off-limits\n"), rail)

        # Even a hand-crafted waiver on W-DENY cannot bypass evaluate() for missing evidence, missing digest, or watched-path-changed.
        hand_contract = make_contract([rail_rows[3]])
        hand_contract["waivers"] = [{
            "row": "W-DENY", "head": HEAD_A, "reason": "hand crafted", "followup": ISSUE_URL,
            "owner_ref": "m-wdeny", "author": "michael", "utc": "2026-12-16T10:03:00.000Z",
        }]
        hcp = self.write_json(self.next_name("c-hand"), hand_contract)
        ap = self.write_json(self.next_name("a-hand"), {"schema": 1, "answers": [
            approve_answer(),
            waiver_answer(ref="t3:wf:wdeny", msg_id="m-wdeny", text=f"waive W-DENY on {HEAD_A}"),
        ]})
        tp = self.write_json(self.next_name("t-hand"), make_target(HEAD_A))

        no_ev = self.write_json(self.next_name("e"), make_evidence())
        r1 = self.obl("evaluate", "--contract", str(hcp), "--evidence", str(no_ev), "--target", str(tp), "--owner-answers", str(ap))
        self.assertEqual(r1.returncode, 1)
        self.assertIn("REFUSED row=W-DENY causes=missing/no-evidence", r1.stdout)

        no_dig = self.write_json(self.next_name("e"), make_evidence(extra=[{
            "row": "W-DENY", "kind": "observe", "producer": "watcher", "command": "watch",
            "head": HEAD_A, "tree": TREE_A, "base": BASE_A, "status": "ok", "exit": 0, "skipped": 0,
        }]))
        r2 = self.obl("evaluate", "--contract", str(hcp), "--evidence", str(no_dig), "--target", str(tp), "--owner-answers", str(ap))
        self.assertEqual(r2.returncode, 1)
        self.assertIn("REFUSED row=W-DENY causes=missing/no-digest", r2.stdout)

        changed = self.write_json(self.next_name("e"), make_evidence(extra=[{
            "row": "W-DENY", "kind": "observe", "producer": "watcher", "command": "watch",
            "head": HEAD_A, "tree": TREE_A, "base": BASE_A, "status": "ok", "exit": 0, "skipped": 0,
            "watched_before": {"signed.txt": "aaa"}, "watched_after": {"signed.txt": "bbb"},
        }]))
        r3 = self.obl("evaluate", "--contract", str(hcp), "--evidence", str(changed), "--target", str(tp), "--owner-answers", str(ap))
        self.assertEqual(r3.returncode, 1)
        self.assertIn("REFUSED row=W-DENY causes=watched-path-changed", r3.stdout)

    def test_followup_validation_and_duplicate_waiver_check(self) -> None:
        cp = self.write_json(self.next_name("c"), make_contract())
        ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            waiver_answer(ref="t3:wf:1", msg_id="m-1", text=f"waive suite on {HEAD_A}"),
            waiver_answer(ref="t3:wf:2", msg_id="m-2", text=f"waive judge-neon on {HEAD_A}"),
            waiver_answer(ref="t3:wf:3", msg_id="m-3", text=f"waive suite on {HEAD_B}"),
        ]})

        for bad in ("fix later", "https://github.com/cartwmic/dotfiles/pull/9", "https://gitlab.com/cartwmic/dotfiles/issues/9", f" {PLANE_KEY}"):
            res = self.obl(
                "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
                "--reason", "why", "--followup", bad, "--owner-answers", str(ap), "--owner-message", "m-1",
            )
            self.assertEqual((res.returncode, res.stdout), (1, "REFUSED waive row=suite reason=bad-followup\n"), bad)

        ok_gh = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "gh issue", "--followup", ISSUE_URL, "--owner-answers", str(ap), "--owner-message", "m-1",
        )
        self.assertEqual(ok_gh.returncode, 0, ok_gh.stdout + ok_gh.stderr)

        ok_plane = self.obl(
            "waive", "--contract", str(cp), "--row", "judge-neon", "--head", HEAD_A,
            "--reason", "plane key", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "m-2",
        )
        self.assertEqual(ok_plane.returncode, 0, ok_plane.stdout + ok_plane.stderr)

        dup = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "again", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "m-1",
        )
        self.assertEqual((dup.returncode, dup.stdout), (1, "REFUSED waive row=suite reason=duplicate-waiver\n"))

        # Same row on a different head is allowed.
        other_head = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_B,
            "--reason", "other head", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "m-3",
        )
        self.assertEqual(other_head.returncode, 0, other_head.stdout + other_head.stderr)

    def test_waive_and_override_hold_only_named_row_and_head_and_render(self) -> None:
        cp = self.write_json(self.next_name("c"), make_contract())
        ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            approve_answer(),
            waiver_answer(ref="t3:wf:w1", msg_id="m-w1", choice="waive", text=f"waive suite on {HEAD_A}"),
            waiver_answer(ref="t3:wf:w2", msg_id="m-w2", choice="override", text=f"override judge-reviewer-a on {HEAD_A}"),
        ]})

        # Waive suite on HEAD_A
        w1 = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "flaky suite", "--followup", ISSUE_URL, "--owner-answers", str(ap), "--owner-message", "m-w1",
        )
        self.assertEqual(w1.returncode, 0, w1.stdout + w1.stderr)

        # Evaluate on HEAD_A with failing suite and passing judges -> holds.
        ev_ok = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_A, suite_exit=1))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_A))),
            "--owner-answers", str(ap),
        )
        self.assertEqual(ev_ok.returncode, 0, ev_ok.stdout + ev_ok.stderr)
        self.assertIn("VERDICT holds", ev_ok.stdout)

        # Moved head HEAD_B -> unproven (waiver is pinned to HEAD_A).
        ev_moved = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_B, suite_exit=1))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_B))),
            "--owner-answers", str(ap),
        )
        self.assertEqual(ev_moved.returncode, 1)
        self.assertIn("REFUSED row=suite causes=errored", ev_moved.stdout)
        self.assertIn("VERDICT unproven", ev_moved.stdout)

        # Without --owner-answers -> waiver is unverified/unavailable, does not hold.
        ev_no_ans = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_A, suite_exit=1))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_A))),
        )
        self.assertEqual(ev_no_ans.returncode, 1)
        self.assertIn("REFUSED row=suite causes=errored", ev_no_ans.stdout)

        # Another failing row (judge-reviewer-a) stays VIOLATED until waived.
        ev_other = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_A, suite_exit=1, reviewer_a="fail"))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_A))),
            "--owner-answers", str(ap),
        )
        self.assertEqual(ev_other.returncode, 1)
        self.assertIn("VIOLATED row=judge-reviewer-a", ev_other.stdout)
        self.assertIn("VERDICT violated", ev_other.stdout)

        # Override judge-reviewer-a on HEAD_A -> now holds on HEAD_A, still VIOLATED on HEAD_B.
        w2 = self.obl(
            "waive", "--contract", str(cp), "--row", "judge-reviewer-a", "--head", HEAD_A,
            "--reason", "reviewer misread", "--followup", PLANE_KEY, "--owner-answers", str(ap), "--owner-message", "m-w2",
        )
        self.assertEqual(w2.returncode, 0, w2.stdout + w2.stderr)

        ev_both = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_A, suite_exit=1, reviewer_a="fail"))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_A))),
            "--owner-answers", str(ap),
        )
        self.assertEqual(ev_both.returncode, 0, ev_both.stdout + ev_both.stderr)
        self.assertIn("VERDICT holds", ev_both.stdout)

        ev_both_b = self.obl(
            "evaluate", "--contract", str(cp),
            "--evidence", str(self.write_json(self.next_name("e"), make_evidence(head=HEAD_B, suite_exit=1, reviewer_a="fail"))),
            "--target", str(self.write_json(self.next_name("t"), make_target(HEAD_B))),
            "--owner-answers", str(ap),
        )
        self.assertEqual(ev_both_b.returncode, 1)
        self.assertIn("VIOLATED row=judge-reviewer-a", ev_both_b.stdout)

        # Pass recorded contract.waivers directly to render-context --waivers --head.
        saved = json.loads(cp.read_text(encoding="utf-8"))
        waivers_file = self.write_json(self.next_name("w"), saved["waivers"])
        intent_file = self.tmp / "intent.md"
        intent_file.write_text("Ship with pinned waivers.\n", encoding="utf-8")
        rendered = self.obl(
            "render-context", "--intent", str(intent_file), "--waivers", str(waivers_file), "--head", HEAD_A,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
        self.assertIn("## Waivers (owner-approved, pinned to one row and one commit)", rendered.stdout)
        self.assertIn(f"- row=suite head={HEAD_A} reason=flaky suite followup={ISSUE_URL} (by michael,", rendered.stdout)
        self.assertIn(f"- row=judge-reviewer-a head={HEAD_A} reason=reviewer misread followup={PLANE_KEY} (by michael,", rendered.stdout)

    def test_preservation_rulings_amend_and_chain_replay(self) -> None:
        cp = self.write_json(self.next_name("c"), make_contract())
        ap = self.write_json(self.next_name("a"), {"schema": 1, "answers": [
            approve_answer("t3:wf-1:approve-plan"),
            waiver_answer(ref="t3:wf:w1", msg_id="m-w1", text=f"waive suite on {HEAD_A}"),
        ]})
        tp = self.write_json(self.next_name("t"), make_target(HEAD_A))

        # A waive answer cannot verify an owner row, and an approve answer cannot verify a waiver.
        ep_bad_owner = self.write_json(self.next_name("e"), make_evidence(owner_ref="m-w1"))
        r_bad_owner = self.obl("evaluate", "--contract", str(cp), "--evidence", str(ep_bad_owner), "--target", str(tp), "--owner-answers", str(ap))
        self.assertEqual(r_bad_owner.returncode, 1)
        self.assertIn("REFUSED row=owner-intent causes=missing/owner-unverified", r_bad_owner.stdout)

        r_bad_waive = self.obl(
            "waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A,
            "--reason", "cannot use approve card", "--followup", PLANE_KEY,
            "--owner-answers", str(ap), "--owner-message", "t3:wf-1:approve-plan",
        )
        self.assertEqual((r_bad_waive.returncode, r_bad_waive.stdout), (1, "REFUSED waive row=suite reason=not-owner\n"))

        # Freeze initial contract, add a ruling, then replay an op:"waive" delta through amend and chain.
        sentences = self.write_json(self.next_name("s"), [r["text_sha256"] for r in make_contract()["rows"]])
        frozen = self.obl("freeze", "--contract", str(cp), "--sentences", str(sentences))
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        frozen_digest = frozen.stdout.strip().split(" ")[1]

        waive_copy = self.write_json(self.next_name("c-copy"), make_contract())
        w_res = self.obl(
            "waive", "--contract", str(waive_copy), "--row", "suite", "--head", HEAD_A,
            "--reason", "flaky", "--followup", ISSUE_URL, "--owner-answers", str(ap), "--owner-message", "m-w1",
        )
        self.assertEqual(w_res.returncode, 0, w_res.stdout + w_res.stderr)
        waiver_obj = json.loads(waive_copy.read_text(encoding="utf-8"))["waivers"][0]
        waive_digest = w_res.stdout.strip().split("digest=")[1]

        deltas = self.write_json(self.next_name("d"), [{"op": "waive", "author": "michael", "waiver": waiver_obj}])
        amended = self.obl("amend", "--contract", str(cp), "--deltas", str(deltas), "--owner-answers", str(ap))
        self.assertEqual((amended.returncode, amended.stdout), (0, "ACCEPTED delta=0\n"))

        records = self.write_json(self.next_name("r"), [{
            "prev_digest": frozen_digest,
            "digest": waive_digest,
            "type": "waive",
            "source": "michael",
            "delta": {"op": "waive", "author": "michael", "waiver": waiver_obj},
        }])
        chained = self.obl(
            "chain", "--contract", str(cp), "--digest", frozen_digest, "--records", str(records), "--owner-answers", str(ap),
        )
        self.assertEqual(chained.returncode, 0, chained.stdout + chained.stderr)
        self.assertEqual(chained.stdout, f"ACCEPTED chain records=1 digest={waive_digest}\n")

        # obl ruling add works alongside waivers on the waived contract.
        ruling = self.obl(
            "ruling", "add", "--contract", str(waive_copy), "--id", "R1", "--text", "Keep revert.", thread_id=MAIN_THREAD,
        )
        self.assertEqual(ruling.returncode, 0, ruling.stdout + ruling.stderr)
        saved = json.loads(waive_copy.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["waivers"]), 1)
        self.assertEqual(len(saved["rulings"]), 1)

    def test_fail_closed_cli_errors_and_bad_mode(self) -> None:
        cp = self.write_json(self.next_name("c"), make_contract())
        cases = [
            (["waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A, "--reason", "r", "--followup", PLANE_KEY, "--bogus", "x"], "BAD-INPUT bad-args"),
            (["waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A, "--reason", "r"], "BAD-INPUT bad-args"),
            (["waive", "--contract", str(cp), "--row", "   ", "--head", HEAD_A, "--reason", "r", "--followup", PLANE_KEY], "BAD-INPUT field=row reason=empty"),
            (["waive", "--contract", str(cp), "--row", "suite", "--head", " ", "--reason", "r", "--followup", PLANE_KEY], "BAD-INPUT field=head reason=empty"),
            (["waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A, "--reason", " \t", "--followup", PLANE_KEY], "BAD-INPUT field=reason reason=empty"),
            (["waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A, "--reason", "r", "--followup", " "], "BAD-INPUT field=followup reason=empty"),
            (["waive", "--contract", str(self.tmp / "missing.json"), "--row", "suite", "--head", HEAD_A, "--reason", "r", "--followup", PLANE_KEY], "BAD-INPUT no-file"),
            (["waive", "--contract", str(cp), "--row", "suite", "--head", HEAD_A, "--reason", "r", "--followup", PLANE_KEY, "--owner-answers", str(self.tmp / "missing-a.json")], "BAD-INPUT owner-answers-no-file"),
        ]
        for args, want in cases:
            with self.subTest(want):
                res = self.obl(*args)
                self.assertEqual((res.returncode, res.stdout), (2, want + "\n"))

        bad_mode = self.obl(
            "waive", "--contract", str(self.tmp / "never-read.json"),
            "--row", "suite", "--head", HEAD_A, "--reason", "r", "--followup", PLANE_KEY,
            mode="bogus",
        )
        self.assertEqual((bad_mode.returncode, bad_mode.stdout), (3, "EXECUTION-FAILURE mode-unknown\n"))
        last = self.log_rows()[-1]
        self.assertEqual((last["cmd"], last["outcome"], last["mode"]), ("waive", "execution-failure", "unknown"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
