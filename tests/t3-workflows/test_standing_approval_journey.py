#!/usr/bin/env python3
"""Disposable grant creation and kernel tests."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from standing_fixtures import (  # noqa: E402
    CLI,
    GITHUB_MERGE_TS,
    KERNEL,
    MOTIVATING_JSON,
    OWNER_ANSWERS_BIN,
    PURE_TEST_TS,
    RECORD_TS,
    REPO,
    STANDING_ADAPTER_TS,
    StandingTestBase,
    create_verified_grant,
    generate_ephemeral_tls_cert,
    git,
    init_repo,
    make_decision_request_json,
    make_grant_terms,
    run_node_script,
    seed_disposable_store,
    setup_module_runtime,
    sha256,
    terms_and_card_from_ts,
)


def setUpModule() -> None:
    setup_module_runtime()


class StandingApprovalJourneyTests(StandingTestBase):
    # Journey 0: Pure TypeScript module suite (zero mocks, 15 motivating cases + Builder clarifications)
    def test_00_pure_module_suite(self) -> None:
        res = subprocess.run(
            ["node", "--experimental-strip-types", str(PURE_TEST_TS)],
            capture_output=True, text=True, env=self.base_env, cwd=str(REPO),
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    # Journey 2: Human creation — both signing paths + every negative attempt creates zero grants
    def test_02_human_creation_both_paths_and_refusals(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env, grant_id="g-click")
        self.assertEqual(grant_info["grant"]["grantId"], "g-click")

        # Second valid path: verified mobile/web text message strictly between opened & answered, plus built-in other present.
        gid2 = "g-msg"
        terms2 = make_grant_terms(grant_id=gid2)
        info2 = terms_and_card_from_ts(terms2, self.base_env, self.tmp)
        input2 = {
            "key": f"grant-{gid2}",
            "gate": "standing-grant", "grantId": gid2, "grantDigest": info2["digest"],
            "terms": info2["terms"], "decision": info2["cardText"], "choices": ["sign-grant"],
        }
        req2 = make_decision_request_json(f"grant-{gid2}", info2["cardText"])
        input2["recommendation"] = req2["data"]["recommendation"]
        seed_disposable_store(
            self.store, run_id="dec-msg", input_json=input2, request_json=req2,
            opened_at="2026-12-18T11:00:00.000Z", session=None, append=True,
            message=("m-grant-1", "2026-12-18T11:01:00.000Z", {"createdBy": "user", "creationSource": "mobile", "text": f"sign grant {gid2} {info2['digest']}"}),
        )
        cap2 = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "capture", "--id", gid2, "--ref", "t3:dec-msg:decision"], capture_output=True, text=True, env=self.base_env)
        self.assertEqual(cap2.returncode, 0, cap2.stderr + cap2.stdout)
        c2 = sqlite3.connect(str(self.store))
        c2.execute("UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = 'dec-msg'", (json.dumps({
            "choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True,
            "answeredAt": "2026-12-18T11:02:00.000Z", "answeredBy": "Michael", "answeredBySession": None, "ownerMessage": "m-grant-1",
        }),))
        c2.commit()
        c2.close()
        terms2_file = self.tmp / f"terms-{gid2}.json"
        terms2_file.write_text(json.dumps(info2["terms"]), encoding="utf-8")
        fin2 = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", gid2, "--ref", "t3:dec-msg:decision", "--terms", str(terms2_file)], capture_output=True, text=True, env=self.base_env)
        self.assertEqual(fin2.returncode, 0, fin2.stderr + fin2.stdout)

        # Negative cases: missing wait row (answer won race), replay message m-grant-1, agent message, choosing 'other', duplicate wait rows.
        for bad_name, opts in [
            ("raced-capture", {"request_json": None}),
            ("duplicate-wait", {"duplicate_wait": True}),
            ("agent-message", {"session": None, "message": ("m-agent", "2026-12-18T11:01:00.000Z", {"createdBy": "agent", "creationSource": "mobile", "text": f"sign grant g-bad {info2['digest']}"})}),
            ("replay-message", {"session": None, "message": ("m-grant-1", "2026-12-18T11:01:00.000Z", {"createdBy": "user", "creationSource": "mobile", "text": f"sign grant g-bad {info2['digest']}"})}),
            ("picked-other", {"result_json": {"choice": "other", "rawChoice": "other", "choiceValid": True, "answeredAt": "2026-12-18T11:02:00.000Z", "answeredBy": "Michael", "answeredBySession": "sess-mob-1"}}),
        ]:
            with self.subTest(bad_name):
                bg = f"g-{bad_name}"
                t = make_grant_terms(grant_id=bg)
                ti = terms_and_card_from_ts(t, self.base_env, self.tmp)
                in_j = {"key": f"grant-{bg}", "gate": "standing-grant", "grantId": bg, "grantDigest": ti["digest"], "terms": ti["terms"], "decision": ti["cardText"], "choices": ["sign-grant"]}
                rq_j = make_decision_request_json(f"grant-{bg}", ti["cardText"])
                in_j["recommendation"] = rq_j["data"]["recommendation"]
                seed_disposable_store(
                    self.store, run_id=f"dec-{bg}", input_json=in_j,
                    request_json=None if opts.get("request_json", "x") is None else rq_j,
                    duplicate_wait=bool(opts.get("duplicate_wait", False)),
                    session=opts.get("session", ("sess-mob-1", "mobile")),
                    message=opts.get("message"),
                    append=True,
                )
                cap_b = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "capture", "--id", bg, "--ref", f"t3:dec-{bg}:decision"], capture_output=True, text=True, env=self.base_env)
                if "request_json" in opts or opts.get("duplicate_wait"):
                    self.assertNotEqual(cap_b.returncode, 0)
                else:
                    self.assertEqual(cap_b.returncode, 0, cap_b.stderr)
                    bc = sqlite3.connect(str(self.store))
                    rjson = opts.get("result_json", {
                        "choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True,
                        "answeredAt": "2026-12-18T11:02:00.000Z", "answeredBy": "Michael",
                        "answeredBySession": "sess-mob-1" if opts.get("session", ("x",)) else None,
                        "ownerMessage": opts["message"][0] if opts.get("message") else None,
                    })
                    bc.execute("UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = ?", (json.dumps(rjson), f"dec-{bg}"))
                    bc.commit()
                    bc.close()
                    t_file = self.tmp / f"terms-{bg}.json"
                    t_file.write_text(json.dumps(ti["terms"]), encoding="utf-8")
                    fin_b = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", bg, "--ref", f"t3:dec-{bg}:decision", "--terms", str(t_file)], capture_output=True, text=True, env=self.base_env)
                    self.assertNotEqual(fin_b.returncode, 0)
                self.assertFalse((self.xdg_state / "agent-harness" / "obl-grants" / "grants" / f"{bg}.json").exists())

    def test_02b_grant_open_nested_run_delay_and_refusals(self) -> None:
        gid = "g-open-delayed"
        terms = make_grant_terms(grant_id=gid)
        info = terms_and_card_from_ts(terms, self.base_env, self.tmp)
        terms_file = self.tmp / f"terms-{gid}.json"
        terms_file.write_text(json.dumps(info["terms"]), encoding="utf-8")
        lock_probe = self.tmp / "lock-probe.json"
        grants_lock = self.xdg_state / "agent-harness" / "obl-grants" / "lock"
        # Helper invoked synchronously after the first real --check-grant-open returns 2 (pending):
        # probes obl-grants/lock and inserts workflow_waits into disposable statev2.sqlite.
        t3_helper = self.tmp / "delayed-t3-helper.py"
        t3_helper.write_text(
            """import fcntl, json, pathlib, sqlite3, sys
cfg = json.loads(pathlib.Path(sys.argv[1]).read_text())
lock_p = pathlib.Path(cfg["lockPath"])
lock_ok = True
if lock_p.exists():
    fd = lock_p.open("r+")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
    except BlockingIOError:
        lock_ok = False
    finally:
        fd.close()
pathlib.Path(cfg["lockProbe"]).write_text(json.dumps({
    "firstCheckCode": int(sys.argv[2]),
    "lockFreeDuringWait": lock_ok,
    "checkCalls": 1,
}))
conn = sqlite3.connect(cfg["store"])
conn.execute(
    "INSERT OR REPLACE INTO workflow_runs (run_id, idempotency_key, workflow, status, input_json) VALUES (?, ?, 'decision', 'running', ?)",
    (cfg["runId"], cfg["key"], json.dumps(cfg["inputJson"])),
)
conn.execute(
    "INSERT INTO workflow_steps (run_id, name, kind, status, started_at, result_json) VALUES (?, 'decision', 'ask', 'waiting', '2026-12-18T10:00:00.000Z', NULL)",
    (cfg["runId"],),
)
conn.execute(
    "INSERT INTO workflow_waits (token, run_id, name, workflow, key, request_json, opened_at) VALUES ('wait-disp-441', ?, 'decision', 'decision', ?, ?, '2026-12-18T10:00:00.000Z')",
    (cfg["runId"], cfg["key"], json.dumps(cfg["requestJson"])),
)
conn.execute("INSERT OR REPLACE INTO auth_sessions (session_id, client_device_type, revoked_at) VALUES ('sess-mob-open', 'mobile', NULL)")
conn.commit()
conn.close()
""",
            encoding="utf-8",
        )
        key = f"grant-{gid}"
        inp_json = {
            "key": key,
            "gate": "standing-grant",
            "grantId": gid,
            "grantDigest": info["digest"],
            "terms": info["terms"],
            "decision": info["cardText"],
            "choices": ["sign-grant"],
        }
        rec_text = f"Verify scope, exclusions, UTC expiry ({terms['expiresAtUtc']}), and digest {info['digest']} before signing."
        req_json = make_decision_request_json(key, info["cardText"], rec_text)
        inp_json["recommendation"] = req_json["data"]["recommendation"]
        cfg_path = self.tmp / "delayed-cfg.json"
        cfg_path.write_text(
            json.dumps({
                "lockPath": str(grants_lock),
                "lockProbe": str(lock_probe),
                "store": str(self.store),
                "runId": "disposable-441",
                "key": key,
                "inputJson": inp_json,
                "requestJson": req_json,
            }),
            encoding="utf-8",
        )

        # Disposable event-driven owner-answers wrapper: runs real owner-answers, and when
        # DELAYED_OPEN_CFG is set, intercepts the first pending --check-grant-open (exit 2)
        # to probe the lock and insert the wait row synchronously before propagating exit 2.
        oa_wrapper = self.bin / "owner-answers"
        oa_wrapper.write_text(
            f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
res = subprocess.run([sys.executable, {json.dumps(str(OWNER_ANSWERS_BIN))}, *args], capture_output=True, text=True)
cfg_env = os.environ.get("DELAYED_OPEN_CFG")
if cfg_env and "--check-grant-open" in args:
    probe_p = pathlib.Path({json.dumps(str(lock_probe))})
    if not probe_p.exists():
        if res.returncode == 2:
            subprocess.run([sys.executable, {json.dumps(str(t3_helper))}, cfg_env, str(res.returncode)], check=True)
    else:
        doc = json.loads(probe_p.read_text(encoding="utf-8"))
        doc["checkCalls"] = int(doc.get("checkCalls", 1)) + 1
        probe_p.write_text(json.dumps(doc), encoding="utf-8")
sys.stdout.write(res.stdout)
sys.stderr.write(res.stderr)
sys.exit(res.returncode)
""",
            encoding="utf-8",
        )
        oa_wrapper.chmod(0o755)

        t3_stub = self.bin / "t3"
        t3_stub.write_text(
            f"""#!{sys.executable}
import json, os, pathlib, sqlite3, sys
args = sys.argv[1:]
mode = os.environ.get('STUB_T3_MODE', 'delayed-open')
store = pathlib.Path({json.dumps(str(self.store))})
key = json.loads({json.dumps(json.dumps(key))})
inp = json.loads({json.dumps(json.dumps(inp_json))})
req_json = json.loads({json.dumps(json.dumps(req_json))})
if args[:2] == ['workflow', 'start']:
    wf = args[2]
    if mode == 'missing-run-id':
        print(json.dumps({{'run': {{'workflow': wf, 'status': 'running'}}}}))
        sys.exit(0)
    run_id = 'bad-wf-441' if mode == 'wrong-workflow' else ('disposable-441' if mode == 'delayed-open' else 'already-answered-441')
    if mode == 'already-answered':
        conn = sqlite3.connect(str(store))
        conn.execute("INSERT OR REPLACE INTO workflow_runs (run_id, idempotency_key, workflow, status, input_json, ended_at) VALUES (?, ?, 'decision', 'running', ?, NULL)", (run_id, key, json.dumps(inp)))
        conn.execute("INSERT INTO workflow_steps (run_id, name, kind, status, started_at, result_json) VALUES (?, 'decision', 'ask', 'completed', '2026-12-18T10:00:00.000Z', ?)", (run_id, json.dumps({{'choice': 'sign-grant', 'answeredAt': '2026-12-18T10:01:00.000Z'}})))
        conn.execute("INSERT INTO workflow_waits (token, run_id, name, workflow, key, request_json, opened_at, signalled_at) VALUES (?, ?, 'decision', 'decision', ?, ?, '2026-12-18T10:00:00.000Z', '2026-12-18T10:01:00.000Z')", ('wait-ans-1', run_id, key, json.dumps(req_json)))
        conn.commit()
        conn.close()
    print(json.dumps({{'run': {{'runId': run_id, 'workflow': wf, 'status': 'running'}}}}))
    sys.exit(0)
if len(args) >= 3 and args[0] == 'workflow' and args[1] == 'show':
    if mode == 'missing-run-id':
        print(json.dumps({{'run': {{'workflow': 'decision', 'status': 'running'}}, 'steps': []}}))
        sys.exit(0)
    if mode == 'wrong-workflow':
        print(json.dumps({{'run': {{'runId': 'bad-wf-441', 'workflow': 'change', 'status': 'running'}}, 'steps': []}}))
        sys.exit(0)
    run_id = 'disposable-441' if mode == 'delayed-open' else 'already-answered-441'
    print(json.dumps({{'run': {{'runId': run_id, 'workflow': 'decision', 'status': 'running'}}, 'steps': []}}))
""",
            encoding="utf-8",
        )
        t3_stub.chmod(0o755)

        # Negative open cases: missing runId, wrong workflow, already-answered wait.
        for bad_mode in ("missing-run-id", "wrong-workflow", "already-answered"):
            env_bad = {**self.base_env, "STUB_T3_MODE": bad_mode}
            res_bad = subprocess.run(
                ["node", "--experimental-strip-types", str(CLI), "grant", "open", "--terms", str(terms_file)],
                capture_output=True, text=True, env=env_bad, cwd=str(self.tmp),
            )
            self.assertNotEqual(res_bad.returncode, 0, f"{bad_mode}: {res_bad.stdout} {res_bad.stderr}")
            self.assertFalse((self.xdg_state / "agent-harness" / "obl-grants" / "captures" / f"{gid}.json").exists())

        # Positive open after event-driven pending check without holding obl-grants/lock over wait.
        res_open = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "open", "--terms", str(terms_file)],
            capture_output=True, text=True,
            env={**self.base_env, "STUB_T3_MODE": "delayed-open", "DELAYED_OPEN_CFG": str(cfg_path)},
            cwd=str(self.tmp),
        )
        self.assertEqual(res_open.returncode, 0, res_open.stdout + res_open.stderr)
        opened = json.loads(res_open.stdout.strip().splitlines()[-1])
        self.assertEqual(opened["runId"], "disposable-441")
        self.assertEqual(opened["ref"], "t3:disposable-441:decision")
        probe = json.loads(lock_probe.read_text(encoding="utf-8"))
        self.assertEqual(probe["firstCheckCode"], 2)
        self.assertTrue(probe["lockFreeDuringWait"])
        self.assertGreaterEqual(probe["checkCalls"], 2)

        # Finalize opened grant and verify `obl grant show`.
        conn = sqlite3.connect(str(self.store))
        conn.execute(
            "UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = 'disposable-441'",
            (json.dumps({
                "choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True,
                "answeredAt": "2026-12-18T10:02:00.000Z", "answeredBy": "Michael", "answeredBySession": "sess-mob-open",
            }),),
        )
        conn.commit()
        conn.close()
        res_fin = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", gid, "--ref", "t3:disposable-441:decision", "--terms", str(terms_file)],
            capture_output=True, text=True, env=self.base_env, cwd=str(self.tmp),
        )
        self.assertEqual(res_fin.returncode, 0, res_fin.stdout + res_fin.stderr)
        res_show = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "show", gid],
            capture_output=True, text=True, env=self.base_env, cwd=str(self.tmp),
        )
        self.assertEqual(res_show.returncode, 0, res_show.stdout + res_show.stderr)

if __name__ == "__main__":
    unittest.main(verbosity=2)
