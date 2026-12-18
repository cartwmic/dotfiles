"""Shared non-test helpers and disposable fixtures for AGENT-441 standing approval suites.

Not a test file: it has no test_ prefix, so unittest discovery never collects it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import node_worker  # noqa: E402
from harness_lib import run_harness  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
KERNEL = REPO / "dot_local" / "share" / "agent-harness" / "obligation_kernel"
CLI = KERNEL / "cli.ts"
RECORD_TS = KERNEL / "record.ts"
STANDING_TS = KERNEL / "standing.ts"
STANDING_ADAPTER_TS = KERNEL / "standing-adapter.ts"
GITHUB_MERGE_TS = REPO / "dot_local" / "share" / "agent-harness" / "workflow_clients" / "github-merge.ts"
TS_LOADER_JS = Path(__file__).resolve().parent / "ts_loader.js"
OWNER_ANSWERS_BIN = REPO / "dot_local" / "bin" / "executable_owner-answers"
PURE_TEST_TS = Path(__file__).resolve().parent / "test_standing_pure.ts"
STORE_SCHEMA_SQL = Path(__file__).resolve().parent / "fixtures" / "standing-approval" / "grant-store-schema.sql"
MOTIVATING_JSON = Path(__file__).resolve().parent / "fixtures" / "standing-approval" / "motivating-cases.json"
SEATS_JSON = REPO / "dot_local" / "share" / "agent-harness" / "config" / "seat-models.json"
MSG_TABLE = "orchestration_v2_" + "projection_messages"

AGENT_ENV_KEYS = [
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


def _restore_node_compile_cache(prior: str | None, cache_dir: str) -> None:
    if prior is None:
        os.environ.pop("NODE_COMPILE_CACHE", None)
    else:
        os.environ["NODE_COMPILE_CACHE"] = prior
    shutil.rmtree(cache_dir, ignore_errors=True)


def setup_module_runtime() -> None:
    """Configure an isolated per-module NODE_COMPILE_CACHE and register cleanups."""
    prior = os.environ.get("NODE_COMPILE_CACHE")
    cache_dir = tempfile.mkdtemp(prefix="agent441-node-cache-")
    unittest.addModuleCleanup(_restore_node_compile_cache, prior, cache_dir)
    unittest.addModuleCleanup(node_worker.close)
    os.environ["NODE_COMPILE_CACHE"] = cache_dir


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run_node_script(script: str, args: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", script, *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd),
    )


def generate_ephemeral_tls_cert(cert_file: Path, key_file: Path) -> None:
    """Generate a disposable prime256v1 key and self-signed certificate for loopback TLS tests."""
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-keyout", str(key_file), "-out", str(cert_file),
            "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def make_grant_terms(grant_id: str = "g-441-1", repo: str = "cartwmic/dotfiles", expires: str = "2099-01-01T00:00:00Z") -> dict:
    return {
        "schema": 1,
        "grantId": grant_id,
        "repo": repo,
        "profile": "personal",
        "allowedDecisions": ["approve-plan", "approve-adopt-intent", "approve-merge"],
        "automaticAuthorityNotice": (
            f"Automatically approve matching clean plan, adoption, and merge decisions in {repo} "
            "(personal profile) without asking Michael when every obligation kernel condition holds."
        ),
        "scope": (
            "Improve Fast CI scheduling in scripts/ci-par.py preserving all required tests, "
            "and improve offline System-1 example classification in agent-check."
        ),
        "exclusions": [
            "dropping or hiding tests",
            "raising budgets",
            "changing what a passing result means",
            "changing approval authority",
            "making the classifier an approver",
            "deploying to a live host",
        ],
        "expiresAtUtc": expires,
        "revokeCommand": f"obl grant revoke {grant_id}",
    }


def terms_and_card_from_ts(terms: dict, env: dict[str, str], cwd: Path) -> dict:
    script = f"""
const {{ loadTs }} = require({json.dumps(str(TS_LOADER_JS))});
const {{ canonicalGrantTerms, formatGrantCardText }} = loadTs({json.dumps(str(STANDING_TS))});
const terms = JSON.parse(process.argv[1]);
const canon = canonicalGrantTerms(terms);
const cardText = formatGrantCardText(canon.terms, canon.digest);
console.log(JSON.stringify({{ ...canon, cardText }}));
"""
    res = node_worker.run_node(script, [json.dumps(terms)], 60, env)
    if res.returncode != 0:
        raise AssertionError(f"standing.ts failed: {res.stderr}\n{res.stdout}")
    return json.loads(res.stdout.strip().splitlines()[-1])


def make_decision_request_json(
    key: str,
    card_text: str,
    recommendation: str = "Verify scope, exclusions, UTC expiry, and digest before signing.",
) -> dict:
    norm_choices = [
        {"value": "sign-grant"},
        {"value": "other", "description": "None of these: say what you want", "requireReason": True},
    ]
    return {
        "kind": "decision",
        "title": f"{key}: {card_text} Recommendation: {recommendation}",
        "choices": ["sign-grant", "other"],
        "choiceDetails": [
            {"value": "other", "description": "None of these: say what you want", "requireReason": True},
        ],
        "data": {
            "key": key,
            "decision": card_text,
            "recommendation": recommendation,
            "choices": norm_choices,
        },
    }


def seed_disposable_store(
    db_path: Path,
    *,
    run_id: str,
    input_json: dict,
    request_json: dict | None,
    opened_at: str = "2026-12-18T10:00:00.000Z",
    result_json: dict | None = None,
    session: tuple[str, str] | None = ("sess-mob-1", "mobile"),
    message: tuple[str, str, dict] | None = None,
    duplicate_wait: bool = False,
    append: bool = False,
    run_status: str = "running",
    ended_at: str | None = None,
    idempotency_key: str | None = None,
    signalled_at: str | None = None,
    woke_json: str | None = None,
    revoked_at: str | None = None,
) -> None:
    if db_path.exists() and not append:
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    need_schema = not db_path.exists() or db_path.stat().st_size == 0
    conn = sqlite3.connect(str(db_path))
    try:
        if need_schema:
            conn.executescript(STORE_SCHEMA_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT OR REPLACE INTO workflow_runs (run_id, idempotency_key, workflow, status, input_json, result_json, ended_at) VALUES (?, ?, 'decision', ?, ?, ?, ?)",
            (run_id, idempotency_key or input_json.get("key"), run_status, json.dumps(input_json), json.dumps(result_json) if result_json is not None else None, ended_at),
        )
        conn.execute(
            "INSERT INTO workflow_steps (run_id, name, kind, status, started_at, result_json) VALUES (?, 'decision', 'ask', ?, ?, ?)",
            (run_id, "completed" if result_json is not None else "waiting", opened_at, json.dumps(result_json) if result_json is not None else None),
        )
        if request_json is not None:
            conn.execute(
                "INSERT INTO workflow_waits (token, run_id, name, workflow, key, request_json, opened_at, signalled_at, woke_json) VALUES (?, ?, 'decision', 'decision', ?, ?, ?, ?, ?)",
                (f"wait-{run_id}-1", run_id, input_json.get("key"), json.dumps(request_json), opened_at, signalled_at, woke_json),
            )
            if duplicate_wait:
                conn.execute(
                    "INSERT INTO workflow_waits (token, run_id, name, workflow, key, request_json, opened_at, signalled_at, woke_json) VALUES (?, ?, 'decision', 'decision', ?, ?, ?, ?, ?)",
                    (f"wait-{run_id}-2", run_id, input_json.get("key"), json.dumps(request_json), opened_at, signalled_at, woke_json),
                )
        if session is not None:
            conn.execute(
                "INSERT OR REPLACE INTO auth_sessions (session_id, client_device_type, revoked_at) VALUES (?, ?, ?)",
                (session[0], session[1], revoked_at),
            )
        if message is not None:
            msg_id, created_at, payload = message
            conn.execute(
                f"INSERT OR REPLACE INTO {MSG_TABLE} (message_id, created_at, payload_json) VALUES (?, ?, ?)",
                (msg_id, created_at, json.dumps(payload)),
            )
        conn.commit()
    finally:
        conn.close()


def create_verified_grant(td: Path, env: dict[str, str], grant_id: str = "g-441-1", expires: str = "2099-01-01T00:00:00Z") -> dict:
    terms = make_grant_terms(grant_id=grant_id, expires=expires)
    info = terms_and_card_from_ts(terms, env, td)
    key = f"grant-{grant_id}"
    rec_text = f"Verify scope, exclusions, UTC expiry ({terms['expiresAtUtc']}), and digest {info['digest']} before signing."
    input_json = {
        "key": key,
        "gate": "standing-grant",
        "grantId": grant_id,
        "grantDigest": info["digest"],
        "terms": info["terms"],
        "decision": info["cardText"],
        "recommendation": rec_text,
        "choices": ["sign-grant"],
    }
    request_json = make_decision_request_json(key, info["cardText"], rec_text)
    db_path = Path(env["HOME"]) / ".t3" / "userdata" / "statev2.sqlite"
    run_id = f"dec-{grant_id}"
    seed_disposable_store(db_path, run_id=run_id, input_json=input_json, request_json=request_json, append=True)
    cap_res = subprocess.run(
        ["node", "--experimental-strip-types", str(CLI), "grant", "capture", "--id", grant_id, "--ref", f"t3:{run_id}:decision"],
        capture_output=True, text=True, env=env, cwd=str(td),
    )
    if cap_res.returncode != 0:
        raise AssertionError(f"grant capture failed: {cap_res.stdout} {cap_res.stderr}")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE workflow_steps SET status = 'completed', result_json = ? WHERE run_id = ? AND name = 'decision'",
            (json.dumps({
                "choice": "sign-grant",
                "rawChoice": "sign-grant",
                "choiceValid": True,
                "answeredAt": "2026-12-18T10:03:00.000Z",
                "answeredBy": "Michael",
                "answeredBySession": "sess-mob-1",
                "ownerMessage": None,
            }), run_id),
        )
        conn.commit()
    finally:
        conn.close()
    terms_file = td / f"terms-{grant_id}.json"
    terms_file.write_text(json.dumps(info["terms"]), encoding="utf-8")
    fin_res = subprocess.run(
        ["node", "--experimental-strip-types", str(CLI), "grant", "finalize", "--id", grant_id, "--ref", f"t3:{run_id}:decision", "--terms", str(terms_file)],
        capture_output=True, text=True, env=env, cwd=str(td),
    )
    if fin_res.returncode != 0:
        raise AssertionError(f"grant finalize failed: {fin_res.stdout} {fin_res.stderr}")
    return {"grant": info["terms"], "digest": info["digest"], "cardText": info["cardText"], "run_id": run_id, "db_path": db_path}


def git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def init_repo(td: Path, name: str = "dotfiles-sim", remote: str = "https://github.com/cartwmic/dotfiles.git") -> tuple[Path, str]:
    repo = td / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "remote", "add", "origin", remote)
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "ci-par.py").write_text("def run():\n    return ['test_a', 'test_b']\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        """name: CI
on:
  pull_request: {}
  workflow_dispatch: {}
jobs:
  plan:
    if: github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    steps: []
  fast:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps: []
  guard:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps: []
  tests:
    runs-on: ubuntu-latest
    steps: []
  tests-workflows-shard-2:
    runs-on: ubuntu-latest
    steps: []
  tests-pool-3:
    runs-on: ubuntu-latest
    steps: []
  ci-time-budget:
    needs: [tests, tests-workflows-shard-2, tests-pool-3]
    runs-on: ubuntu-latest
    steps: []
  release-pins:
    runs-on: ubuntu-latest
    steps: []
  mise-tests:
    runs-on: ubuntu-latest
    steps: []
""",
        encoding="utf-8",
    )
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    return repo, base


class StandingTestBase(unittest.TestCase):
    INIT_STORE = True

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="agent441-")
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.xdg_state = self.tmp / "state"
        self.xdg_cfg = self.tmp / "config"
        self.bin = self.home / ".local" / "bin"
        self.store = self.home / ".t3" / "userdata" / "statev2.sqlite"
        if self.INIT_STORE:
            self.home.mkdir(parents=True, exist_ok=True)
            (self.xdg_cfg / "agent-harness").mkdir(parents=True, exist_ok=True)
            (self.xdg_cfg / "chezmoi").mkdir(parents=True, exist_ok=True)
            (self.xdg_state / "agent-harness").mkdir(parents=True, exist_ok=True)
            (self.xdg_cfg / "agent-harness" / "obligations-mode").write_text("enforce\n", encoding="utf-8")
            (self.home / ".config" / "agent-harness").mkdir(parents=True, exist_ok=True)
            (self.home / ".config" / "agent-harness" / "obligations-mode").write_text("enforce\n", encoding="utf-8")
            src_seats = next(
                (p for p in (
                    SEATS_JSON,
                    REPO / "dot_local" / "share" / "agent-harness" / "seats" / "seat-models.json",
                    REPO / "tests" / "seat-models" / "fixtures" / "seat-models.json",
                ) if p.exists()),
                None,
            )
            seats_dst = self.xdg_cfg / "agent-harness" / "seat-models.json"
            if src_seats is not None:
                seats_dst.write_text(src_seats.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                seats_dst.write_text(json.dumps({
                    "reviewers": [
                        {"name": "opus", "instanceId": "inst-opus", "model": "claude-opus-5-5"},
                        {"name": "neon", "instanceId": "inst-neon", "model": "gemini-4-neon-medium"},
                    ]
                }), encoding="utf-8")
            (self.home / ".config" / "agent-harness" / "seat-models.json").write_text(
                seats_dst.read_text(encoding="utf-8"), encoding="utf-8",
            )
            (self.xdg_cfg / "chezmoi" / "chezmoi.yaml").write_text("data:\n  profile: personal\n", encoding="utf-8")
            (self.home / ".config" / "chezmoi").mkdir(parents=True, exist_ok=True)
            (self.home / ".config" / "chezmoi" / "chezmoi.yaml").write_text("data:\n  profile: personal\n", encoding="utf-8")
            self.bin.mkdir(parents=True, exist_ok=True)
            (self.bin / "owner-answers").write_text(f"#!/bin/sh\nexec '{sys.executable}' '{OWNER_ANSWERS_BIN}' \"$@\"\n", encoding="utf-8")
            (self.bin / "owner-answers").chmod(0o755)
            (self.bin / "obl").write_text(f"#!/bin/sh\nexec node --experimental-strip-types '{CLI}' \"$@\"\n", encoding="utf-8")
            (self.bin / "obl").chmod(0o755)
            (self.home / ".t3" / "userdata").mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(self.store))
            con.executescript(STORE_SCHEMA_SQL.read_text(encoding="utf-8"))
            con.commit()
            con.close()
        self.base_env = self.clean_env()

    def tearDown(self) -> None:
        self._td.cleanup()

    def clean_env(self, *, standing_enabled: str = "1") -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("OBL_")}
        for k in AGENT_ENV_KEYS:
            env.pop(k, None)
        env["PATH"] = f"{self.bin}:{env.get('PATH', '')}"
        env["HOME"] = str(self.home)
        env["XDG_STATE_HOME"] = str(self.xdg_state)
        env["XDG_CONFIG_HOME"] = str(self.xdg_cfg)
        env["OBLIGATIONS_MODE"] = "enforce"
        env["OBL_LOG"] = str(self.xdg_state / "agent-harness" / "obl.jsonl")
        env["BARS_PATH"] = str(REPO / "dot_local" / "share" / "agent-harness" / "seats" / "bars.json")
        env["SEAT_MODELS_PATH"] = str(self.xdg_cfg / "agent-harness" / "seat-models.json")
        env["SEATS_POLICY_PATH"] = str(REPO / "dot_local" / "share" / "agent-harness" / "seats" / "seats.json")
        env["OBL_STANDING_APPROVAL"] = standing_enabled
        return env

    def build_eval_input(
        self,
        repo: Path,
        base: str,
        grant_info: dict,
        *,
        decision_kind: str = "approve-plan",
        workflow_id: str = "wf-clean-1",
        round_num: int = 0,
        rev_sfx: str = "",
        raw_diff_z: str = "",
        intended_paths: list[str] | None = None,
        head: str = "",
        tree: str = "",
        author: str = "planner",
        exclusions: list[str] | None = None,
        override_plan_text: str | None = None,
        override_ci: dict | None = None,
        swap_jobs: bool = False,
        omit_exclusion: bool = False,
        combine_reviewers: bool = False,
        skip_question: bool = False,
        classifier_sub: bool = False,
        changed_roster: bool = False,
        waivers_count: int = 0,
        live_reqs: list[str] | None = None,
        chain_ledger_path: Path | None = None,
    ) -> dict:
        seats = json.loads((self.xdg_cfg / "agent-harness" / "seat-models.json").read_text(encoding="utf-8"))["reviewers"]
        roster_canon = json.dumps([{"instanceId": r["instanceId"], "name": r["name"]} for r in seats], separators=(",", ":"), sort_keys=True)
        roster_sha = sha256(roster_canon)
        intent_text = "Improve Fast CI scheduling in scripts/ci-par.py without dropping required tests."
        intent_sha = sha256(intent_text)
        plan_text = override_plan_text or "1. Update scripts/ci-par.py scheduler queue order.\n2. Keep all tests intact.\n"
        plan_sha = sha256(plan_text)
        cases_sha = sha256(MOTIVATING_JSON.read_text(encoding="utf-8"))
        terms = grant_info["grant"]
        excl_list = exclusions if exclusions is not None else terms["exclusions"]
        snap_line_map = {"plan.md": len(plan_text.splitlines())}
        diff_sha = sha256(raw_diff_z)
        snap_step_name = f"freeze-standing-snapshot-{('plan' + rev_sfx) if decision_kind == 'approve-plan' else ('adopt' if decision_kind == 'approve-adopt-intent' else 'merge')}"
        snap_sha = sha256(json.dumps({
            "decision": "plan" if decision_kind == "approve-plan" else ("adopt" if decision_kind == "approve-adopt-intent" else "merge"),
            "repo": "cartwmic/dotfiles",
            "grantId": terms["grantId"],
            "grantDigest": grant_info["digest"],
            "intentSha256": intent_sha,
            "termsSha256": grant_info["digest"],
            "rosterSha256": roster_sha,
            "planSha256": plan_sha if decision_kind == "approve-plan" else None,
            "casesSha256": cases_sha if decision_kind == "approve-plan" else None,
            "diffSha256": diff_sha if decision_kind == "approve-merge" else None,
        }, sort_keys=True))

        ledger_path = chain_ledger_path or (self.tmp / f"chain-{workflow_id}.jsonl")
        if not ledger_path.exists():
            ledger_path.write_text("", encoding="utf-8")

        steps: list[dict] = [
            {
                "name": snap_step_name,
                "kind": "step",
                "status": "completed",
                "attempts": 1,
                "startedAt": "2026-12-18T10:10:00.000Z",
                "endedAt": "2026-12-18T10:10:01.000Z",
                "result": {
                    "ok": True,
                    "snapshotSha256": snap_sha,
                    "termsSha256": grant_info["digest"],
                    "intentSha256": intent_sha,
                    "planSha256": plan_sha,
                    "casesSha256": cases_sha,
                    "diffSha256": diff_sha,
                    "rosterSha256": roster_sha,
                    "grantId": terms["grantId"],
                    "grantDigest": grant_info["digest"],
                    "repo": "cartwmic/dotfiles",
                    "base": base,
                    "head": head or base,
                    "tree": tree or ("c" * 40),
                    "lineMap": snap_line_map,
                    "contractHistory": {"chainSource": workflow_id, "observedLedgerLength": 0},
                },
            }
        ]
        if decision_kind == "approve-adopt-intent":
            steps.append({"name": "check-adopt-preconditions", "kind": "step", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:09:00.000Z", "endedAt": "2026-12-18T10:09:01.000Z", "result": {"ok": True, "baseSha": base, "pinnedHead": head}})
        elif decision_kind == "approve-merge":
            steps.append({"name": "check-worktree-preconditions", "kind": "step", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:09:00.000Z", "endedAt": "2026-12-18T10:09:01.000Z", "result": {"ok": True, "baseSha": base}})
            steps.append({"name": "commit-work", "kind": "step", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:09:10.000Z", "endedAt": "2026-12-18T10:09:11.000Z", "result": {"ok": True, "head": head}})

        reads: list[dict] = []
        stage_pins: dict[str, dict] = {}
        line_ref = {"file": "plan.md", "line": 1} if decision_kind == "approve-plan" else {"file": "scripts/ci-par.py", "line": 1}

        for idx, seat in enumerate(seats):
            r_name = seat["name"]
            inst = seat["instanceId"]
            model = seat["model"]
            if decision_kind == "approve-plan":
                pc_stage = f"plan-check-{r_name}{rev_sfx}"
                pc_val = {"verdict": "pass", "findings": "", "deferrals": []}
                pc_thr = f"th-pc-{workflow_id}-{idx}"
                steps.append({"name": pc_stage, "threadId": pc_thr, "kind": "agent", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:11:00.000Z", "endedAt": "2026-12-18T10:11:10.000Z", "result": pc_val})
                reads.append({"stage": pc_stage, "threadRead": {"thread": {"threadId": pc_thr, "providerInstanceId": inst, "runCount": 1}, "recentRuns": [{"runId": f"r-pc-{workflow_id}-{idx}", "status": "completed", "providerInstanceId": inst, "executedModel": model, "startedAt": "2026-12-18T10:11:00.000Z", "completedAt": "2026-12-18T10:11:10.000Z"}]}})
                stage_pins[pc_stage] = {"stage": pc_stage, "threadId": pc_thr, "output_sha256": sha256(json.dumps(pc_val, separators=(",", ":")))}

            dec_short = "plan" if decision_kind == "approve-plan" else ("adopt" if decision_kind == "approve-adopt-intent" else "merge")
            sfx = rev_sfx if decision_kind == "approve-plan" else ""
            fit_stage = f"scope-fit-{dec_short}-{r_name}{sfx}"
            excl_stage = f"scope-excl-{dec_short}-{r_name}{sfx}"
            fit_val = {"fitsStandingApproval": True, "citations": [line_ref]}
            excl_items = excl_list[:-1] if omit_exclusion else excl_list
            excl_val = {"exclusionsClear": True, "exclusionResults": [{"exclusion": ex, "clear": True, "citations": [line_ref]} for ex in excl_items]}
            if classifier_sub:
                fit_val = {"classifierPassed": True}
            if swap_jobs:
                fit_val, excl_val = excl_val, fit_val
            if skip_question and idx == 0:
                continue

            fit_thr = f"th-fit-{workflow_id}-{idx}"
            excl_thr = f"th-fit-{workflow_id}-{idx}" if combine_reviewers else f"th-excl-{workflow_id}-{idx}"
            steps.append({"name": fit_stage, "threadId": fit_thr, "kind": "agent", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:12:00.000Z", "endedAt": "2026-12-18T10:12:10.000Z", "result": fit_val})
            steps.append({"name": excl_stage, "threadId": excl_thr, "kind": "agent", "status": "completed", "attempts": 1, "startedAt": "2026-12-18T10:13:00.000Z", "endedAt": "2026-12-18T10:13:10.000Z", "result": excl_val})
            reads.append({"stage": fit_stage, "threadRead": {"thread": {"threadId": fit_thr, "providerInstanceId": inst, "runCount": 1}, "recentRuns": [{"runId": f"r-fit-{workflow_id}-{idx}", "status": "completed", "providerInstanceId": inst, "executedModel": model, "startedAt": "2026-12-18T10:12:00.000Z", "completedAt": "2026-12-18T10:12:10.000Z"}]}})
            reads.append({"stage": excl_stage, "threadRead": {"thread": {"threadId": excl_thr, "providerInstanceId": inst, "runCount": 1}, "recentRuns": [{"runId": f"r-excl-{workflow_id}-{idx}", "status": "completed", "providerInstanceId": inst, "executedModel": model, "startedAt": "2026-12-18T10:13:00.000Z", "completedAt": "2026-12-18T10:13:10.000Z"}]}})
            stage_pins[fit_stage] = {"stage": fit_stage, "threadId": fit_thr, "output_sha256": sha256(json.dumps(fit_val, separators=(",", ":")))}
            stage_pins[excl_stage] = {"stage": excl_stage, "threadId": excl_thr, "output_sha256": sha256(json.dumps(excl_val, separators=(",", ":")))}

        journal_reviewers = [{"name": r["name"], "instanceId": r["instanceId"]} for r in seats]
        if changed_roster:
            journal_reviewers.pop()

        target_head = head or base
        target_tree = tree or ("c" * 40)
        lines_map = snap_line_map if decision_kind == "approve-plan" else {"scripts/ci-par.py": 20}

        full_ci = override_ci
        if full_ci is None and decision_kind == "approve-merge":
            expected_full = ["plan", "tests", "tests-workflows-shard-2", "tests-pool-3", "ci-time-budget", "release-pins", "mise-tests"]
            expected_pr = ["fast", "guard"]
            ci_run_id = 771001
            pr_run_id = 771000
            dispatch_jobs = [
                {"id": 100 + i, "name": n, "run_id": ci_run_id, "run_attempt": 1, "head_sha": target_head, "status": "completed", "conclusion": "success"}
                for i, n in enumerate(expected_full)
            ] + [
                {"id": 200 + i, "name": n, "run_id": ci_run_id, "run_attempt": 1, "head_sha": target_head, "status": "completed", "conclusion": "skipped"}
                for i, n in enumerate(expected_pr)
            ]
            pr_check_runs = [
                {"id": 100 + i, "name": n, "head_sha": target_head, "status": "completed", "conclusion": "success", "details_url": f"https://github.com/cartwmic/dotfiles/actions/runs/{ci_run_id}/job/{100 + i}"}
                for i, n in enumerate(expected_full)
            ] + [
                {"id": 200 + i, "name": n, "head_sha": target_head, "status": "completed", "conclusion": "skipped", "details_url": f"https://github.com/cartwmic/dotfiles/actions/runs/{ci_run_id}/job/{200 + i}"}
                for i, n in enumerate(expected_pr)
            ] + [
                {"id": 300 + i, "name": n, "head_sha": target_head, "status": "completed", "conclusion": "success", "details_url": f"https://github.com/cartwmic/dotfiles/actions/runs/{pr_run_id}/job/{300 + i}"}
                for i, n in enumerate(expected_pr)
            ]
            full_ci = {
                "rollup": [
                    {"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": f"https://github.com/cartwmic/dotfiles/actions/runs/{ci_run_id}/job/{100 + i}"}
                    for i, n in enumerate(["tests", "ci-time-budget"])
                ] + [
                    {"__typename": "CheckRun", "name": n, "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": f"https://github.com/cartwmic/dotfiles/actions/runs/{pr_run_id}/job/{300 + i}"}
                    for i, n in enumerate(expected_pr)
                ],
                "pages": [{"total_count": len(pr_check_runs), "check_runs": pr_check_runs}],
                "expectedFullJobs": expected_full,
                "expectedPrOnlyJobs": expected_pr,
                "fullRunEvidence": {
                    "run": {"id": ci_run_id, "head_sha": target_head, "status": "completed", "conclusion": "success", "run_attempt": 1, "event": "workflow_dispatch", "path": ".github/workflows/ci.yml", "workflow_id": 9901, "repository": {"full_name": "cartwmic/dotfiles"}},
                    "jobsTotalCount": len(dispatch_jobs),
                    "jobs": dispatch_jobs,
                },
                "expectedWorkflowId": 9901,
            }

        return {
            "decisionKind": decision_kind,
            "repo": "cartwmic/dotfiles",
            "workflowRunId": workflow_id,
            "round": round_num,
            "questionKey": f"{decision_kind}-{workflow_id}",
            "target": {"head": target_head, "tree": target_tree, "base": base, "lines": lines_map},
            "author": author,
            "intendedPaths": intended_paths if intended_paths is not None else ["scripts/ci-par.py"],
            "rawDiffZ": raw_diff_z,
            "waiversCount": waivers_count,
            "liveRequirements": live_reqs if live_reqs is not None else [],
            "snapshotStep": snap_step_name,
            "expectedSnapshot": {
                "snapshotSha256": snap_sha,
                "termsSha256": grant_info["digest"],
                "intentSha256": intent_sha,
                "planSha256": plan_sha,
                "casesSha256": cases_sha,
                "diffSha256": diff_sha,
            },
            "planRevSuffix": rev_sfx,
            "fixSuffix": "",
            "isAdopt": decision_kind == "approve-adopt-intent",
            "stagePins": stage_pins,
            "jobsResult": {
                "ok": True,
                "familyByModel": [{"executedModel": s["model"], "family": ("claude" if "claude" in s["model"] else "gemini")} for s in seats],
                "journal": {"run": {"runId": workflow_id, "workflow": "change", "status": "completed", "result": {"outcome": "completed"}}, "reviewers": journal_reviewers, "steps": steps},
                "reads": reads,
            },
            "prChecks": full_ci,
            "contractHistory": {"chainSource": workflow_id, "ledgerLength": 0, "historyTip": "r" * 64, "contractRoot": "r" * 64, "chainLedgerPath": str(ledger_path)},
        }

    def eval_via_adapter(self, payload: dict, env: dict[str, str]) -> dict:
        script = f"""
import {{ evaluateStandingDecision }} from {json.dumps(str(STANDING_ADAPTER_TS))};
const payload = JSON.parse(process.argv[1]);
const out = await evaluateStandingDecision(payload);
console.log(JSON.stringify(out));
"""
        res = run_node_script(script, [json.dumps(payload)], env, self.tmp)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return json.loads(res.stdout.strip().splitlines()[-1])

    def eval_batch_via_adapter(self, payloads: list[dict], env: dict[str, str]) -> list[dict]:
        script = f"""
import {{ evaluateStandingDecision }} from {json.dumps(str(STANDING_ADAPTER_TS))};
const payloads = JSON.parse(process.argv[1]);
const results = [];
for (const payload of payloads) {{
  results.push(await evaluateStandingDecision(payload));
}}
console.log(JSON.stringify(results));
"""
        res = run_node_script(script, [json.dumps(payloads)], env, self.tmp)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        return json.loads(res.stdout.strip().splitlines()[-1])
