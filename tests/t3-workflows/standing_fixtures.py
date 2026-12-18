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
