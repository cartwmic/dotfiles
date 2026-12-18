#!/usr/bin/env python3
"""Disposable grant creation, kernel and decision evidence tests."""
from __future__ import annotations

from datetime import datetime, timedelta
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
    MOTIVATING_JSON,
    git,
    init_repo,
    OWNER_ANSWERS_BIN,
    PURE_TEST_TS,
    REPO,
    StandingTestBase,
    create_verified_grant,
    make_decision_request_json,
    make_grant_terms,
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

    # Journey 1: Real work fits — replay all 14+1 motivating cases & verify historical records stay inert
    def test_01_real_work_fits_and_historical_records_stay_inert(self) -> None:
        motivating = json.loads(MOTIVATING_JSON.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(motivating), 15)
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base = init_repo(self.tmp)
        (repo / "scripts" / "ci-par.py").write_text("def run():\n    return ['test_b', 'test_a']\n", encoding="utf-8")
        git(repo, "add", "scripts/ci-par.py")
        git(repo, "commit", "-m", "reorder ci-par cleanly")
        head = git(repo, "rev-parse", "HEAD")
        tree = git(repo, "rev-parse", "HEAD^{tree}")
        raw_z = subprocess.check_output(["git", "-C", str(repo), "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head]).decode("utf-8")
        ev = self.build_eval_input(repo, base, grant_info, decision_kind="approve-adopt-intent", raw_diff_z=raw_z, head=head, tree=tree, workflow_id="wf-mot-1")
        out = self.eval_via_adapter(ev, self.base_env)
        self.assertEqual(out["path"], "standing-approved", out)
        # Motivating records are data fixtures and do not populate active grants.
        isolated_env = self.clean_env()
        self.assertEqual((self.xdg_state / "agent-harness" / "obl-grants" / "grants" / f"{grant_info['grant']['grantId']}.json").exists(), True)
        no_grant = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "show", "--id", "historical-fastci-1"],
            capture_output=True, text=True, env=isolated_env, cwd=str(self.tmp),
        )
        self.assertNotEqual(no_grant.returncode, 0)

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
        cap2 = self._cli("grant", "capture", "--id", gid2, "--ref", "t3:dec-msg:decision")
        self.assertEqual(cap2.returncode, 0, cap2.stderr + cap2.stdout)
        c2 = sqlite3.connect(str(self.store))
        c2.execute("UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = 'dec-msg'", (json.dumps({
            "choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True,
            "answeredAt": "2026-12-18T11:02:00.000Z", "answeredBy": "Michael", "answeredBySession": None, "ownerMessage": "m-grant-1",
        }),))
        c2.commit()
        c2.close()
        terms2_file = self._w(f"terms-{gid2}.json", info2["terms"])
        fin2 = self._cli("grant", "finalize", "--id", gid2, "--ref", "t3:dec-msg:decision", "--terms", str(terms2_file))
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
                cap_b = self._cli("grant", "capture", "--id", bg, "--ref", f"t3:dec-{bg}:decision")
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
                    t_file = self._w(f"terms-{bg}.json", ti["terms"])
                    fin_b = self._cli("grant", "finalize", "--id", bg, "--ref", f"t3:dec-{bg}:decision", "--terms", str(t_file))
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
            res_bad = self._cli("grant", "open", "--terms", str(terms_file), env={**self.base_env, "STUB_T3_MODE": bad_mode})
            self.assertNotEqual(res_bad.returncode, 0, f"{bad_mode}: {res_bad.stdout} {res_bad.stderr}")
            self.assertFalse((self.xdg_state / "agent-harness" / "obl-grants" / "captures" / f"{gid}.json").exists())

        # Positive open after event-driven pending check without holding obl-grants/lock over wait.
        res_open = self._cli("grant", "open", "--terms", str(terms_file), env={**self.base_env, "STUB_T3_MODE": "delayed-open", "DELAYED_OPEN_CFG": str(cfg_path)})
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
        res_fin = self._cli("grant", "finalize", "--id", gid, "--ref", "t3:disposable-441:decision", "--terms", str(terms_file))
        self.assertEqual(res_fin.returncode, 0, res_fin.stdout + res_fin.stderr)
        res_show = self._cli("grant", "show", gid)
        self.assertEqual(res_show.returncode, 0, res_show.stdout + res_show.stderr)

    def _cli(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["node", "--experimental-strip-types", str(CLI), *args], capture_output=True, text=True, env=env or self.base_env, cwd=str(self.tmp))

    def _hold(self, inst: str, run: str, kind: str = "hold") -> tuple[str, ...]:
        return ("grant", "hold", "--kind", kind, "--instance", inst, "--run", run, "--decision", "approve-plan", "--repo", "cartwmic/dotfiles", "--target", "t1", "--owner-ref", f"t3:{run}:approve-plan")

    def _w(self, name: str, obj: object) -> Path:
        p = self.tmp / name
        p.write_text(json.dumps(obj), encoding="utf-8")
        return p

    def _cap_fin(self, gid: str, msg: tuple[str, str] | None = None, *, allowed: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        terms = make_grant_terms(grant_id=gid)
        if allowed is not None:
            terms["allowedDecisions"] = allowed
        info = terms_and_card_from_ts(terms, self.base_env, self.tmp)
        rid, key = f"dec-{gid}", f"grant-{gid}"
        mrow = (msg[0], "2026-12-18T11:01:00.000Z", {"createdBy": "user", "creationSource": "mobile", "text": msg[1].format(digest=info["digest"])}) if msg else None
        seed_disposable_store(self.store, run_id=rid, input_json={"key": key, "decision": info["cardText"], "choices": ["sign-grant"], "recommendation": "Ok."},
                              request_json=make_decision_request_json(key, info["cardText"], "Ok."), opened_at="2026-12-18T11:00:00.000Z",
                              session=None if msg else ("sess-mob-1", "mobile"), message=mrow, append=True)
        self.assertEqual(self._cli("grant", "capture", "--id", gid, "--ref", f"t3:{rid}:decision").returncode, 0)
        c = sqlite3.connect(str(self.store))
        try:
            c.execute("UPDATE workflow_steps SET status='completed', result_json=? WHERE run_id=?", (json.dumps({
                "choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True, "answeredAt": "2026-12-18T11:02:00.000Z",
                "answeredBy": "Michael", "answeredBySession": None if msg else "sess-mob-1", "ownerMessage": msg[0] if msg else None,
            }), rid))
            c.commit()
        finally:
            c.close()
        return self._cli("grant", "finalize", "--id", gid, "--ref", f"t3:{rid}:decision", "--terms", str(self._w(f"t-{gid}.json", info["terms"])))

    def _eval(
        self, dec_id: str, gid: str, digest: str, rec_at: str, *,
        kind: str = "approve-plan", ref: str | None = None, waivers: list[dict] | None = None,
        dec_ov: dict[str, object] | None = None, tgt_ov: dict[str, object] | None = None,
        drop_dec: tuple[str, ...] = (), drop_tgt: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        dd = self.xdg_state / "agent-harness" / "obl-grants" / "decisions"
        dd.mkdir(parents=True, exist_ok=True)
        pins = (
            {"head": sha256(f"snap-{dec_id}"), "tree": sha256(f"plan-{dec_id}"), "base": sha256(f"intent-{dec_id}")}
            if kind == "approve-plan"
            else {"head": sha256(f"head-{dec_id}")[:40], "tree": sha256(f"tree-{dec_id}")[:40], "base": sha256(f"base-{dec_id}")[:40]}
        )
        dec_doc: dict[str, object] = {
            "schema": 1, "path": "standing-approved", "decisionInstance": dec_id, "workflowRunId": f"wf-{dec_id}",
            "decisionKind": kind, "grantId": gid, "grantDigest": digest, "authorizedAtUtc": "2026-12-18T10:03:30.000Z",
            "repo": "cartwmic/dotfiles", "profile": "personal", **pins, **(dec_ov or {}),
        }
        for k in drop_dec:
            dec_doc.pop(k, None)
        (dd / f"{dec_id}.json").write_text(json.dumps(dec_doc), encoding="utf-8")
        tgt = {**pins, "author": "builder", **(tgt_ov or {})}
        for k in drop_tgt:
            tgt.pop(k, None)
        ev_pins = {k: tgt[k] for k in ("head", "tree", "base") if k in tgt}
        cp = self._w("ev-c.json", {"schema": 1, "not_rows": [], "rows": [{"id": "suite", "text_sha256": sha256("s"), "source": "t", "scope": "standing", "proof": {"kind": "static"}}, {"id": "owner-intent", "text_sha256": sha256("o"), "source": "t", "scope": "owner", "proof": {"kind": "owner", "standing_ok": True}}], **({"waivers": waivers} if waivers else {})})
        ep = self._w("ev-e.json", [{"row": "suite", "kind": "static", "producer": "ci", "command": "test", **ev_pins, "status": "ok", "exit": 0, "skipped": 0}, {"row": "owner-intent", "kind": "owner", "producer": "standing-adapter", "standing_ref": ref or dec_id}])
        tp = self._w("ev-t.json", tgt)
        lp = self._w("ev-l.json", {"standingRef": dec_id, "workflowId": f"wf-{dec_id}", "decisionInstance": dec_id, "decisionKind": kind, "recordCompletedAt": rec_at})
        return self._cli("evaluate", "--contract", str(cp), "--evidence", str(ep), "--target", str(tp), "--standing-proof", str(lp))

    def test_03_revoke_hold_and_no_resurrection(self) -> None:
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        rev_p, holds_p = g_dir / "revocations.jsonl", g_dir / "holds.jsonl"
        r_pre = self._cli("grant", "revoke", "--id", "g-prerev")
        self.assertEqual(r_pre.returncode, 0, r_pre.stdout + r_pre.stderr)
        self.assertFalse(json.loads(r_pre.stdout)["alreadyRevoked"])
        self.assertEqual(json.loads(rev_p.read_text(encoding="utf-8").splitlines()[-1])["digest"], "0" * 64)
        r_fin = self._cap_fin("g-prerev")
        self.assertEqual(r_fin.returncode, 1, r_fin.stdout)
        self.assertIn("grant-already-revoked", r_fin.stdout)
        self.assertFalse((g_dir / "grants" / "g-prerev.json").exists())

        gi = create_verified_grant(self.tmp, self.base_env, grant_id="g-rev-1")
        d1 = json.loads(self._cli("grant", "revoke", "g-rev-1").stdout)
        d2 = json.loads(self._cli("grant", "revoke", "--id", "g-rev-1").stdout)
        self.assertTrue(d2["alreadyRevoked"])
        self.assertEqual((d1["seq"], d1["entryDigest"]), (d2["seq"], d2["entryDigest"]))
        rev_snap = rev_p.read_text(encoding="utf-8")
        self.assertEqual(len(rev_snap.splitlines()), 2)
        self.assertTrue(json.loads(self._cli("grant", "show", "g-rev-1").stdout)["revoked"])
        tf = self._w("t-rev1.json", gi["grant"])
        self.assertEqual(self._cli("grant", "finalize", "--id", "g-rev-1", "--ref", f"t3:{gi['run_id']}:decision", "--terms", str(tf)).returncode, 1)

        for gid_d in ("g-bad-dig", "g-rev-1"):
            for bad_dig in ("", "not-hex", "A" * 64, "0" * 63):
                rb = self._cli("grant", "revoke", "--id", gid_d, "--digest", bad_dig)
                self.assertEqual(rb.returncode, 2, rb.stdout + rb.stderr)
                self.assertIn("BAD-INPUT", rb.stdout)
        self.assertEqual(rev_p.read_text(encoding="utf-8"), rev_snap)

        exp_dig = "b" * 64
        r_exp = self._cli("grant", "revoke", "--id", "g-exp-dig", "--digest", exp_dig)
        self.assertEqual(r_exp.returncode, 0, r_exp.stdout)
        self.assertEqual(json.loads(rev_p.read_text(encoding="utf-8").splitlines()[-1])["digest"], exp_dig)

        for gid_c, corrupt in (("g-corrupt-1", "{truncated"), ("g-nonobj-1", "null")):
            create_verified_grant(self.tmp, self.base_env, grant_id=gid_c)
            gp = g_dir / "grants" / f"{gid_c}.json"
            bak = gp.read_text(encoding="utf-8")
            gp.write_text(corrupt, encoding="utf-8")
            rc1 = self._cli("grant", "revoke", gid_c)
            self.assertEqual(rc1.returncode, 0, rc1.stdout + rc1.stderr)
            self.assertEqual(json.loads(rev_p.read_text(encoding="utf-8").splitlines()[-1])["digest"], "0" * 64)
            rc2 = self._cli("grant", "revoke", "--id", gid_c)
            self.assertEqual(rc2.returncode, 0)
            self.assertTrue(json.loads(rc2.stdout)["alreadyRevoked"])
            gp.write_text(bak, encoding="utf-8")
            self.assertTrue(json.loads(self._cli("grant", "show", gid_c).stdout)["revoked"])
            self.assertTrue(json.loads(self._cli("grant", "revoke", gid_c).stdout)["alreadyRevoked"])
            add5 = (datetime.fromisoformat(json.loads(rc1.stdout)["utc"].replace("Z", "+00:00")) + timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            self.assertIn("missing/standing-unverified", self._eval(f"dec-{gid_c}", gid_c, json.loads(bak)["digest"], add5).stdout)

        self.assertEqual(self._cli(*self._hold("dec-h1", "wf-h1")).returncode, 0)
        holds_snap = holds_p.read_text(encoding="utf-8")
        self.assertEqual(json.loads(holds_snap.splitlines()[0])["decisionInstance"], "dec-h1")
        self.assertEqual(self._cli(*self._hold("x", "x", "bad")).returncode, 2)
        base_hold = list(self._hold("dec-h2", "wf-h2"))
        for flag in ("--instance", "--run", "--decision", "--repo", "--target", "--owner-ref"):
            idx = base_hold.index(flag) + 1
            for blank in ("", "   "):
                bad_hold = [*base_hold[:idx], blank, *base_hold[idx + 1:]]
                rh = self._cli(*bad_hold)
                self.assertEqual(rh.returncode, 2, f"{flag}={blank!r}: {rh.stdout}")
                self.assertIn("BAD-INPUT", rh.stdout)
                self.assertEqual(holds_p.read_text(encoding="utf-8"), holds_snap)
        uninit_state = self.tmp / "uninit-hold-state"
        self.assertEqual(self._cli(*base_hold[:3], "", *base_hold[4:], env={**self.base_env, "XDG_STATE_HOME": str(uninit_state)}).returncode, 2)
        self.assertFalse((uninit_state / "agent-harness" / "obl-grants").exists())
        self.assertTrue(json.loads(self._cli("grant", "show", "g-rev-1").stdout)["revoked"])
        self.assertEqual(self._cli(*self._hold("dec-h2", "wf-h2")).returncode, 0)

    def test_04_missing_history_refusals_and_pre_grant_decisions(self) -> None:
        ps = self.tmp / "pre-state"
        pg = ps / "agent-harness" / "obl-grants"
        (pg / "decisions").mkdir(parents=True)
        (pg / "lock").write_text("", encoding="utf-8")
        pre_dec = pg / "decisions" / "dec-pre.json"
        pre_body = json.dumps({"schema": 1, "path": "human-only", "decisionInstance": "dec-pre", "workflowRunId": "wf-pre", "decisionKind": "approve-plan", "refusalContext": {"schema": 1, "reason": "no-active-grant", "termsAvailable": False, "grantId": None, "grantDigest": None, "terms": None}})
        pre_dec.write_text(pre_body, encoding="utf-8")
        pre_env = {**self.base_env, "XDG_STATE_HOME": str(ps), "OBL_LOG": str(ps / "agent-harness" / "obl.jsonl")}
        self.assertEqual(self._cli("grant", "revoke", "g-boot", env=pre_env).returncode, 0)
        self.assertEqual(pre_dec.read_text(encoding="utf-8"), pre_body)
        histories = ("revocations.jsonl", "holds.jsonl", "consumed-messages.jsonl")
        for f in histories:
            (pg / f).unlink()
        for sub in ("grants", "captures"):
            (pg / sub).rmdir()
        self.assertEqual(self._cli("grant", "revoke", "g-boot-2", env=pre_env).returncode, 3)

        gi = create_verified_grant(self.tmp, self.base_env, grant_id="g-hist-1")
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        self.assertEqual(self._cap_fin("g-hist-msg", ("m-hist-1", "sign grant g-hist-msg {digest}")).returncode, 0)
        self.assertEqual(self._cli("grant", "revoke", "g-hist-1").returncode, 0)
        (g_dir / "initialized").unlink()  # Retain valid pre-fix store (no marker).
        self.assertEqual(self._cli(*self._hold("dec-keep", "wf-keep")).returncode, 0)

        snap = {n: (g_dir / n).read_text(encoding="utf-8") for n in histories}
        t3_probe = self.tmp / "t3-called"
        (self.bin / "t3").write_text(f"#!/bin/sh\ntouch '{t3_probe}'\nexit 99\n", encoding="utf-8")
        (self.bin / "t3").chmod(0o755)
        otf = self._w("t-ob.json", make_grant_terms(grant_id="g-open-blk"))
        t1f = self._w("t-h1.json", gi["grant"])
        gd, hist, t0 = g_dir, histories, "2026-12-18T10:04:00.000Z"

        for missing in [("revocations.jsonl",), ("holds.jsonl",), ("consumed-messages.jsonl",), ("revocations.jsonl", "holds.jsonl"), hist]:
            with self.subTest(missing=missing):
                for n in missing:
                    (gd / n).unlink()
                for cmd in (("grant", "revoke", "--id", "g-nr"), self._hold("dx", "wfx"), ("grant", "open", "--terms", str(otf)),
                            ("grant", "capture", "--id", "g-cx", "--ref", "t3:rx:decision"), ("grant", "finalize", "--id", "g-hist-1", "--ref", f"t3:{gi['run_id']}:decision", "--terms", str(t1f))):
                    self.assertEqual(self._cli(*cmd).returncode, 3, f"{cmd}")
                    for n in hist:
                        self.assertFalse((gd / n).exists()) if n in missing else self.assertEqual((gd / n).read_text(encoding="utf-8"), snap[n])
                self.assertFalse(t3_probe.exists())
                if "revocations.jsonl" in missing:
                    self.assertEqual(self._cli("grant", "show", "g-hist-1").returncode, 1 if "consumed-messages.jsonl" in missing else 3)
                    self.assertEqual(self._eval("dec-hist-eval", "g-hist-1", gi["digest"], t0).returncode, 1)
                    self.assertFalse((gd / "revocations.jsonl").exists())
                for n in missing:
                    (gd / n).write_text(snap[n], encoding="utf-8")

    def test_05_evaluate_standing_proof_positive_and_negative(self) -> None:
        gi = create_verified_grant(self.tmp, self.base_env, grant_id="g-eval-1")
        gd, t0 = self.xdg_state / "agent-harness" / "obl-grants", "2026-12-18T10:04:00.000Z"
        r_ok = self._eval("dec-eval-ok", "g-eval-1", gi["digest"], t0)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("VERDICT holds", r_ok.stdout)
        r_adopt = self._eval("dec-eval-adopt", "g-eval-1", gi["digest"], t0, kind="approve-adopt-intent")
        self.assertEqual(r_adopt.returncode, 0, r_adopt.stdout + r_adopt.stderr)
        self.assertIn("VERDICT holds", r_adopt.stdout)
        self.assertIn("missing/standing-waiver-forbidden", self._eval("dec-eval-ok", "g-eval-1", gi["digest"], t0, waivers=[{"row": "suite", "head": "d" * 40, "reason": "x", "followup": "AGENT-1", "owner_ref": "m", "author": "michael", "utc": t0}]).stdout)
        self.assertIn("missing/standing-unverified", self._eval("dec-eval-ok", "g-eval-1", gi["digest"], t0, ref="bad").stdout)

        self.assertEqual(self._cap_fin("g-merge-only", allowed=["approve-merge"]).returncode, 0)
        mo_digest = json.loads((gd / "grants" / "g-merge-only.json").read_text(encoding="utf-8"))["digest"]
        for knd in ("approve-plan", "approve-adopt-intent"):
            r_mo = self._eval(f"dec-mo-{knd}", "g-merge-only", mo_digest, t0, kind=knd)
            self.assertEqual(r_mo.returncode, 1)
            self.assertIn("missing/standing-unverified", r_mo.stdout)

        for label, kw in (
            ("wrong-repo", {"dec_ov": {"repo": "evil/other"}}),
            ("wrong-profile", {"dec_ov": {"profile": "axon-work-computer"}}),
            ("missing-repo", {"drop_dec": ("repo",)}),
            ("missing-profile", {"drop_dec": ("profile",)}),
            ("stale-head", {"kind": "approve-adopt-intent", "tgt_ov": {"head": "f" * 40}}),
            ("stale-tree", {"kind": "approve-adopt-intent", "tgt_ov": {"tree": "f" * 40}}),
            ("stale-base", {"kind": "approve-adopt-intent", "tgt_ov": {"base": "f" * 40}}),
            ("plan-git-target", {"tgt_ov": {"head": "a" * 40, "tree": "b" * 40, "base": "c" * 40}}),
            ("missing-tgt-tree", {"kind": "approve-adopt-intent", "drop_tgt": ("tree",)}),
            ("missing-tgt-base", {"kind": "approve-adopt-intent", "drop_tgt": ("base",)}),
            ("missing-dec-head", {"drop_dec": ("head",)}),
            ("missing-dec-tree", {"drop_dec": ("tree",)}),
            ("missing-dec-base", {"drop_dec": ("base",)}),
        ):
            r_neg = self._eval(f"dec-neg-{label}", "g-eval-1", gi["digest"], t0, **kw)
            self.assertEqual(r_neg.returncode, 1, label)
            self.assertIn("missing/standing-unverified", r_neg.stdout, label)

        hp = gd / "holds.jsonl"
        h_bak = hp.read_text(encoding="utf-8")
        hp.unlink()
        self.assertEqual(self._eval("dec-eval-ok", "g-eval-1", gi["digest"], t0).returncode, 1)
        self.assertFalse(hp.exists())
        hp.write_text(h_bak, encoding="utf-8")

        self.assertEqual(self._cli(*self._hold("dec-eval-ok", "wf-dec-eval-ok")).returncode, 0)
        add10 = lambda u: (datetime.fromisoformat(u.replace("Z", "+00:00")) + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        h_utc = json.loads(hp.read_text(encoding="utf-8").splitlines()[-1])["utc"]
        self.assertIn("missing/standing-unverified", self._eval("dec-eval-ok", "g-eval-1", gi["digest"], add10(h_utc)).stdout)

        rev_utc = json.loads(self._cli("grant", "revoke", "g-eval-1").stdout)["utc"]
        self.assertGreater(rev_utc, t0)
        self.assertEqual(self._eval("dec-eval-rev", "g-eval-1", gi["digest"], t0).returncode, 0)
        self.assertIn("missing/standing-unverified", self._eval("dec-eval-rev", "g-eval-1", gi["digest"], add10(rev_utc)).stdout)

    def test_02c_grant_provenance_tamper_and_crash_safety(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env, grant_id="g-prov-1")
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        terms_file = self.tmp / "terms-prov.json"
        terms_file.write_text(json.dumps(grant_info["grant"]), encoding="utf-8")

        # 1. Reject caller-supplied --store, --owner-answers-bin, --t3-bin on CLI.
        for extra in (
            ["grant", "open", "--terms", str(terms_file), "--store", "/tmp/evil.sqlite"],
            ["grant", "open", "--terms", str(terms_file), "--t3-bin", "/tmp/evil-t3"],
            ["grant", "capture", "--id", "g-x", "--ref", "t3:r:decision", "--owner-answers-bin", "/tmp/evil-oa"],
            ["grant", "finalize", "--id", "g-x", "--ref", "t3:r:decision", "--terms", str(terms_file), "--store", "/tmp/evil.sqlite"],
        ):
            r = subprocess.run(["node", "--experimental-strip-types", str(CLI), *extra], capture_output=True, text=True, env=self.base_env)
            self.assertEqual(r.returncode, 2, f"expected BAD-INPUT for {extra}: {r.stdout} {r.stderr}")

        # 2. Ignore env/PATH overrides when resolving grant binaries and store.
        evil_bin = self.tmp / "evil-bin"
        evil_bin.mkdir(parents=True, exist_ok=True)
        for name in ("t3", "owner-answers"):
            p = evil_bin / name
            p.write_text("#!/bin/sh\necho EVIL_USED >&2\nexit 99\n", encoding="utf-8")
            p.chmod(0o755)
        env_spoof = {
            **self.base_env,
            "PATH": f"{evil_bin}:{self.base_env['PATH']}",
            "T3CODE_CLI_PATH": str(evil_bin / "t3"),
            "OBL_OWNER_ANSWERS_BIN": str(evil_bin / "owner-answers"),
            "OBL_T3_STORE": "/tmp/nonexistent-evil.sqlite",
        }
        r_show_spoof = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "show", "g-prov-1"], capture_output=True, text=True, env=env_spoof)
        self.assertEqual(r_show_spoof.returncode, 0, r_show_spoof.stdout + r_show_spoof.stderr)
        self.assertNotIn("EVIL_USED", r_show_spoof.stderr)

        # 3. Duplicate finalization MUST be refused without overwriting existing grant.
        r_dup = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", "g-prov-1", "--ref", f"t3:{grant_info['run_id']}:decision", "--terms", str(terms_file)],
            capture_output=True, text=True, env=self.base_env,
        )
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn("grant-already-finalized", r_dup.stdout)

        # 4. Mismatched --id vs terms.grantId refused.
        r_mis = subprocess.run(
            ["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", "g-other-id", "--ref", f"t3:{grant_info['run_id']}:decision", "--terms", str(terms_file)],
            capture_output=True, text=True, env=self.base_env,
        )
        self.assertNotEqual(r_mis.returncode, 0)

        # 5. Crash-safe consumption: prior crash recorded consumedMessageId before grant publish -> replay refused.
        msg_id = "m-crashed-once"
        (g_dir / "consumed-messages.jsonl").write_text(
            (g_dir / "consumed-messages.jsonl").read_text(encoding="utf-8") + json.dumps({"messageId": msg_id, "grantId": "g-aborted"}) + "\n",
            encoding="utf-8",
        )
        gid_rep = "g-replay-after-crash"
        terms_rep = make_grant_terms(grant_id=gid_rep)
        info_rep = terms_and_card_from_ts(terms_rep, self.base_env, self.tmp)
        req_rep = make_decision_request_json(f"grant-{gid_rep}", info_rep["cardText"])
        seed_disposable_store(
            self.store, run_id=f"dec-{gid_rep}",
            input_json={"key": f"grant-{gid_rep}", "decision": info_rep["cardText"], "recommendation": req_rep["data"]["recommendation"], "choices": ["sign-grant"]},
            request_json=req_rep, session=None, append=True,
            message=(msg_id, "2026-12-18T10:01:00.000Z", {"createdBy": "user", "creationSource": "mobile", "text": f"sign grant {gid_rep} {info_rep['digest']}"}),
        )
        subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "capture", "--id", gid_rep, "--ref", f"t3:dec-{gid_rep}:decision"], check=True, env=self.base_env, capture_output=True)
        c_rep = sqlite3.connect(str(self.store))
        c_rep.execute("UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = ?", (json.dumps({"choice": "sign-grant", "rawChoice": "sign-grant", "choiceValid": True, "answeredAt": "2026-12-18T10:02:00.000Z", "answeredBy": "Michael", "ownerMessage": msg_id}), f"dec-{gid_rep}"))
        c_rep.commit()
        c_rep.close()
        t_rep = self.tmp / f"terms-{gid_rep}.json"
        t_rep.write_text(json.dumps(info_rep["terms"]), encoding="utf-8")
        r_rep = subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", gid_rep, "--ref", f"t3:dec-{gid_rep}:decision", "--terms", str(t_rep)], capture_output=True, text=True, env=self.base_env)
        self.assertNotEqual(r_rep.returncode, 0)
        self.assertIn("replayed-message-id", r_rep.stdout)

        # 6. Stripped/altered creationEvidence or self-signed grant MUST fail `grant show` and adapter selection.
        grant_path = g_dir / "grants" / "g-prov-1.json"
        orig_grant_raw = grant_path.read_text(encoding="utf-8")
        orig_grant_doc = json.loads(orig_grant_raw)
        stripped = dict(orig_grant_doc)
        stripped.pop("creationEvidence", None)
        grant_path.write_text(json.dumps(stripped, indent=2) + "\n", encoding="utf-8")
        self.assertNotEqual(subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "show", "g-prov-1"], capture_output=True, env=self.base_env).returncode, 0)
        self.assertEqual(self.eval_via_adapter(self.build_eval_input(*init_repo(self.tmp, "r-strip"), grant_info, workflow_id="wf-strip"), self.base_env)["path"], "human-only")
        grant_path.write_text(orig_grant_raw, encoding="utf-8")

        # Self-signed grant file with no store row:
        self_terms = make_grant_terms(grant_id="g-self-signed")
        self_info = terms_and_card_from_ts(self_terms, self.base_env, self.tmp)
        (g_dir / "grants" / "g-self-signed.json").write_text(json.dumps({
            "schema": 1, "grantId": "g-self-signed", "digest": self_info["digest"], "terms": self_info["terms"],
            "ref": "t3:fake:decision", "runId": "fake", "waitId": "w", "openedAt": "2026-12-18T10:00:00.000Z", "answeredAt": "2026-12-18T10:01:00.000Z",
            "signingMethod": "click-session", "consumedMessageId": None,
        }), encoding="utf-8")
        self.assertNotEqual(subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "show", "g-self-signed"], capture_output=True, env=self.base_env).returncode, 0)
        (g_dir / "grants" / "g-self-signed.json").unlink()

        # 7. Missing holds.jsonl MUST fail closed (never treated as clean).
        holds_path = g_dir / "holds.jsonl"
        orig_holds = holds_path.read_text(encoding="utf-8")
        holds_path.unlink()
        self.assertNotEqual(subprocess.run(["node", "--experimental-strip-types", str(CLI), "grant", "show", "g-prov-1"], capture_output=True, env=self.base_env).returncode, 0)
        repo_h, base_h = init_repo(self.tmp, "r-hold-miss")
        (repo_h / "scripts" / "ci-par.py").write_text("def run():\n    return ['x']\n", encoding="utf-8")
        git(repo_h, "add", "scripts/ci-par.py")
        git(repo_h, "commit", "-m", "h")
        head_h = git(repo_h, "rev-parse", "HEAD")
        tree_h = git(repo_h, "rev-parse", "HEAD^{tree}")
        raw_zh = subprocess.check_output(["git", "-C", str(repo_h), "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base_h, head_h]).decode("utf-8")
        self.assertEqual(self.eval_via_adapter(self.build_eval_input(repo_h, base_h, grant_info, workflow_id="wf-noholds", raw_diff_z=raw_zh, head=head_h, tree=tree_h), self.base_env)["path"], "human-only")
        holds_path.write_text(orig_holds, encoding="utf-8")

    # Journey 3: One signature, multiple clean uses across plan, adopt, and merge
    def test_03_one_signature_multiple_clean_uses_and_zero_asks(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base = init_repo(self.tmp)
        (repo / "scripts" / "ci-par.py").write_text("def run():\n    return ['test_a', 'test_b', 'test_c']\n", encoding="utf-8")
        git(repo, "add", "scripts/ci-par.py")
        git(repo, "commit", "-m", "clean ci-par")
        head1 = git(repo, "rev-parse", "HEAD")
        tree1 = git(repo, "rev-parse", "HEAD^{tree}")
        raw_z1 = subprocess.check_output(["git", "-C", str(repo), "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head1]).decode("utf-8")

        for wf, kind in [("wf-use-plan", "approve-plan"), ("wf-use-adopt", "approve-adopt-intent"), ("wf-use-merge", "approve-merge")]:
            out = self.eval_via_adapter(
                self.build_eval_input(repo, base, grant_info, decision_kind=kind, workflow_id=wf, raw_diff_z=raw_z1, head=head1, tree=tree1),
                self.base_env,
            )
            self.assertEqual(out["path"], "standing-approved", out)

        # Verify distinct audit rows across plan, adopt, and merge standing evaluations.
        obl_rows = [json.loads(line) for line in Path(self.base_env["OBL_LOG"]).read_text(encoding="utf-8").splitlines() if line.strip()]
        standing_rows = [r for r in obl_rows if r.get("cmd") == "standing-evaluate" and r.get("outcome") == "standing-approved"]
        self.assertEqual(len(standing_rows), 3)

    # Journeys 4, 5, 6: Forbidden outcomes, Router evidence failures, and Tampered/Stale evidence
    def test_04_05_06_forbidden_router_and_evidence_failures(self) -> None:
        grant_info = create_verified_grant(self.tmp, self.base_env)
        repo, base = init_repo(self.tmp)
        (repo / "scripts" / "ci-par.py").write_text("def run():\n    return ['fast']\n", encoding="utf-8")
        git(repo, "add", "scripts/ci-par.py")
        git(repo, "commit", "-m", "clean change")
        head = git(repo, "rev-parse", "HEAD")
        tree = git(repo, "rev-parse", "HEAD^{tree}")
        raw_z = subprocess.check_output(["git", "-C", str(repo), "diff", "--raw", "-z", "--no-abbrev", "--no-renames", base, head]).decode("utf-8")

        cases = [
            ("protected-path-plan", dict(decision_kind="approve-plan", intended_paths=["dot_local/share/agent-harness/obligation_kernel/kernel.ts"])),
            ("waiver-forbidden", dict(decision_kind="approve-plan", waivers_count=1)),
            ("live-deploy-req", dict(decision_kind="approve-plan", live_reqs=["restart systemd service"])),
            ("swap-jobs", dict(decision_kind="approve-plan", swap_jobs=True)),
            ("omit-exclusion", dict(decision_kind="approve-plan", omit_exclusion=True)),
            ("combine-reviewers", dict(decision_kind="approve-plan", combine_reviewers=True)),
            ("skip-question", dict(decision_kind="approve-plan", skip_question=True)),
            ("classifier-sub", dict(decision_kind="approve-plan", classifier_sub=True)),
            ("changed-roster", dict(decision_kind="approve-plan", changed_roster=True)),
            ("author-is-reviewer", dict(decision_kind="approve-plan", author="opus")),
            ("plan-edited-in-place", dict(decision_kind="approve-plan", override_plan_text="tampered plan\n")),
            ("merge-red-ci", dict(decision_kind="approve-merge", override_ci={"rollup": [], "pages": [{"total_count": 0, "check_runs": []}]})),
        ]
        payloads: list[dict] = []
        for idx, (label, kwargs) in enumerate(cases):
            payload = self.build_eval_input(
                repo, base, grant_info, workflow_id=f"wf-neg-{idx}",
                raw_diff_z=raw_z, head=head, tree=tree, **kwargs,
            )
            if label == "plan-edited-in-place":
                # Update planSha256 in expectedSnapshot to mismatch snap.
                payload["expectedSnapshot"]["planSha256"] = sha256("other-plan-bytes\n")
            payloads.append(payload)

        results = self.eval_batch_via_adapter(payloads, self.base_env)
        for (label, _kwargs), out in zip(cases, results):
            with self.subTest(label):
                self.assertEqual(out["path"], "human-only", (label, out))

    def _adapter_call(self, fn_name: str, payload: dict, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        from standing_fixtures import STANDING_ADAPTER_TS, run_node_script
        script = (
            f"import {{ {fn_name} }} from {json.dumps(str(STANDING_ADAPTER_TS))};\n"
            f"const res = await {fn_name}(JSON.parse(process.argv[1]));\n"
            "console.log(JSON.stringify(res ?? {ok: true}));\n"
        )
        return run_node_script(script, [json.dumps(payload)], env or self.base_env, self.tmp)

    def test_07_adapter_holds_missing_histories_and_pre_grant_replay(self) -> None:
        # 1. Pre-grant no-grant human-only refusal persists cleanly and replays even after hold + grant creation.
        pre_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-pre-hold-1", "round": 0,
            "questionKey": "approve-plan-wf-pre-hold-1", "repo": "cartwmic/dotfiles", "targetDigest": "t" * 64,
        })
        self.assertEqual(pre_prep.returncode, 0, pre_prep.stderr + pre_prep.stdout)
        pre_out = json.loads(pre_prep.stdout.strip().splitlines()[-1])
        self.assertEqual(pre_out["path"], "human-only")
        self.assertFalse(pre_out["refusalContext"]["termsAvailable"])
        g_dir = self.xdg_state / "agent-harness" / "obl-grants"
        self.assertFalse((g_dir / "holds.jsonl").exists())
        self.assertFalse((g_dir / "initialized").exists())
        pre_dec_file = g_dir / "decisions" / f"{pre_out['decisionInstance']}.json"
        pre_dec_snap = pre_dec_file.read_text(encoding="utf-8")

        # 2. recordStandingHold on pre-grant state bootstraps full store without breaking grant creation.
        h_inst = "c" * 64
        h_res = self._adapter_call("recordStandingHold", {
            "decisionInstance": h_inst, "workflowRunId": "wf-held-1", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "d" * 64, "kind": "hold", "ownerRef": "t3:wf-held-1:approve-plan",
        })
        self.assertEqual(h_res.returncode, 0, h_res.stderr + h_res.stdout)
        histories = ("revocations.jsonl", "holds.jsonl", "consumed-messages.jsonl")
        for name in (*histories, "initialized"):
            self.assertTrue((g_dir / name).is_file(), name)
        self.assertEqual(pre_dec_file.read_text(encoding="utf-8"), pre_dec_snap)
        self.assertEqual(json.loads((g_dir / "decisions" / f"{h_inst}.json").read_text(encoding="utf-8"))["path"], "blocked")

        # Later grant creation succeeds and prior no-grant refusal still replays as human-only.
        grant_info = create_verified_grant(self.tmp, self.base_env, grant_id="g-after-pre-hold")
        replay_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-pre-hold-1", "round": 0,
            "questionKey": "approve-plan-wf-pre-hold-1", "repo": "cartwmic/dotfiles", "targetDigest": "t" * 64,
        })
        self.assertEqual(replay_prep.returncode, 0, replay_prep.stderr + replay_prep.stdout)
        self.assertEqual(json.loads(replay_prep.stdout.strip().splitlines()[-1])["path"], "human-only")
        repo, base = init_repo(self.tmp, "r-pre-replay")
        eval_replay = self.eval_via_adapter(self.build_eval_input(repo, base, grant_info, workflow_id="wf-pre-hold-1"), self.base_env)
        self.assertEqual(eval_replay["path"], "human-only")

        # 3. Healthy initialized + valid legacy store (no `initialized` marker) accept durable holds & block held run.
        (g_dir / "initialized").unlink()
        h2_res = self._adapter_call("recordStandingHold", {
            "decisionInstance": "d" * 64, "workflowRunId": "wf-held-2", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "e" * 64, "kind": "stop", "ownerRef": "t3:wf-held-2:approve-plan",
        })
        self.assertEqual(h2_res.returncode, 0, h2_res.stderr + h2_res.stdout)
        self.assertEqual(len((g_dir / "holds.jsonl").read_text(encoding="utf-8").splitlines()), 2)
        held_prep = self._adapter_call("prepareStandingDecision", {
            "decisionKind": "approve-plan", "workflowRunId": "wf-held-2", "round": 0,
            "questionKey": "approve-plan-wf-held-2", "repo": "cartwmic/dotfiles", "targetDigest": "e" * 64,
        })
        self.assertEqual(json.loads(held_prep.stdout.strip().splitlines()[-1])["reason"], "human-hold-recorded")
        (g_dir / "initialized").write_text("1\n", encoding="utf-8")

        # 4. Missing histories after init, corrupt holds.jsonl, and malformed inputs fail closed without mutation.
        snap = {p.relative_to(g_dir): p.read_bytes() for p in g_dir.rglob("*") if p.is_file() and p.name != "lock"}
        snap_fn = lambda: {p.relative_to(g_dir): p.read_bytes() for p in g_dir.rglob("*") if p.is_file() and p.name != "lock"}
        base_hold = {
            "decisionInstance": "e" * 64, "workflowRunId": "wf-bad-hold", "decisionKind": "approve-plan",
            "repo": "cartwmic/dotfiles", "targetDigest": "f" * 64, "kind": "hold", "ownerRef": "t3:wf-bad-hold:approve-plan",
        }
        for missing in [("holds.jsonl",), ("revocations.jsonl",), ("consumed-messages.jsonl",), histories]:
            for n in missing:
                (g_dir / n).unlink()
            before = snap_fn()
            r_miss = self._adapter_call("recordStandingHold", base_hold)
            self.assertNotEqual(r_miss.returncode, 0, missing)
            self.assertEqual(snap_fn(), before, missing)
            for n in missing:
                (g_dir / n).write_bytes(snap[Path(n)])

        for bad_holds in ("bad\n", snap[Path("holds.jsonl")].decode("utf-8").rstrip("\n")):
            (g_dir / "holds.jsonl").write_text(bad_holds, encoding="utf-8")
            before = snap_fn()
            r_cor = self._adapter_call("recordStandingHold", base_hold)
            self.assertNotEqual(r_cor.returncode, 0)
            self.assertEqual(snap_fn(), before)
        (g_dir / "holds.jsonl").write_bytes(snap[Path("holds.jsonl")])

        uninit_state = self.tmp / "uninit-adapter-hold"
        uninit_env = {**self.base_env, "XDG_STATE_HOME": str(uninit_state)}
        for bad_input in [
            {**base_hold, "ownerRef": "  "},
            {**base_hold, "kind": "allow"},
            {**base_hold, "decisionKind": "approve-other"},
            {**base_hold, "utc": "not-a-utc-timestamp"},
            {**base_hold, "decisionInstance": "../escape"},
        ]:
            before = snap_fn()
            self.assertNotEqual(self._adapter_call("recordStandingHold", bad_input).returncode, 0, bad_input)
            self.assertEqual(snap_fn(), before, bad_input)
            self.assertNotEqual(self._adapter_call("recordStandingHold", bad_input, env=uninit_env).returncode, 0, bad_input)
            self.assertFalse((uninit_state / "agent-harness" / "obl-grants").exists(), bad_input)

if __name__ == "__main__":
    unittest.main(verbosity=2)
