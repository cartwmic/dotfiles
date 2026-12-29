#!/usr/bin/env python3
"""blood/lead-next: end-to-end CLI tests against the compiled Blood `lead-next` binary.

Runs against the compiled binary when Blood + Clang 16+ are available (the CI `blood` job and personal machines).

    python3 tests/blood/test_lead_next.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/lead-next"
sys.path.insert(0, str(REPO / "tests/support"))
import t3_store  # noqa: E402

_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)


def _find_blood() -> str | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    cand = Path.home() / ".local/bin/blood"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    return shutil.which("blood")


def _write_fake_bin(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class LeadNextCli(unittest.TestCase):
    _build_dir: tempfile.TemporaryDirectory | None = None
    _binary: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        blood_bin = _find_blood()
        cc_ok, _, cc_detail = BLOOD_CLI.check_clang()
        if not blood_bin or not cc_ok:
            if os.environ.get("BLOOD_BIN"):
                raise RuntimeError(f"BLOOD_BIN is set but blood or clang 16+ is unusable ({blood_bin=}, {cc_detail})")
            raise unittest.SkipTest(f"blood toolchain or clang 16+ unavailable ({blood_bin=}, {cc_detail})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="lead-next-blood-test-")
        out = Path(cls._build_dir.name) / "lead-next"
        db = Path(cls._build_dir.name) / "db"
        db.mkdir()
        r = subprocess.run(
            [blood_bin, "--db", str(db), "build", "--release", "-o", str(out)],
            cwd=PKG_DIR,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if r.returncode != 0:
            raise RuntimeError(f"blood build failed:\n{r.stdout}\n{r.stderr}")
        cls._binary = out

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._build_dir is not None:
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="lead-next-case-")
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.state_dir = self.dir / "agent-ops"
        self.state_dir.mkdir()
        self.seat_models = self.dir / "seat-models.json"
        self.workflows_log = self.state_dir / "workflows.jsonl"
        self.log_path = self.state_dir / "lead-next.jsonl"
        self.t3_home = self.dir / ".t3"
        self.t3_db = self.t3_home / "userdata/statev2.sqlite"
        self.plane_file = self.dir / "plane.json"
        self.open_items_file = self.dir / "open-items.json"

        # Real seat-models.json shape: `lead` has no `name` field.
        self.seat_models.write_text(json.dumps({
            "version": 1,
            "lead": {"label": "Sonnet 5.5", "instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": []},
            "reviewers": [
                {"name": "opus", "label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6"},
                {"name": "neon", "label": "Gemini 4 Neon high", "instanceId": "antigravity", "model": "gemini-4-neon"},
                {"name": "astra", "label": "GPT 6.3 Astra medium", "instanceId": "codex", "model": "gpt-6.3-astra"},
            ],
            "lead_rotation": [
                {"name": "opus", "label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "tags": ["hard-build"]},
                {"name": "neon", "label": "Gemini 4 Neon high", "instanceId": "antigravity", "model": "gemini-4-neon"},
                {"name": "astra", "label": "GPT 6.3 Astra medium", "instanceId": "codex", "model": "gpt-6.3-astra"},
            ],
        }), encoding="utf-8")
        self.plane_file.write_text("[]", encoding="utf-8")
        self.open_items_file.write_text("[]", encoding="utf-8")
        self.plane_calls = self.dir / "plane-calls.log"
        self.plane_bin = _write_fake_bin(
            self.dir / "fake-plane-item",
            f'printf "%s\\n" "$*" >> "{self.plane_calls}"\nif [ "${{1:-}}" = "list" ]; then cat "{self.plane_file}"; fi',
        )
        self.open_items_bin = _write_fake_bin(self.dir / "fake-open-items", f'cat "{self.open_items_file}"')

    def _add_thread(self, tid: str, driver: str, created_at: str, settled_at: str | None = None, seat: str = "Lead", title: str = "") -> None:
        payload = {
            "createdBy": "agent", "title": title,
            "providerInstanceId": driver,
            "modelSelection": {"instanceId": driver},
            "lineage": {"parentThreadId": None},
            "settledAt": settled_at,
        }
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_threads",
            thread_id=tid,
            deleted_at=None,
            archived_at=None,
            created_at=created_at,
            payload_json=json.dumps(payload),
        )
        t3_store.add(
            self.t3_home,
            "orchestration_v2_projection_messages",
            message_id=f"m-{tid}",
            thread_id=tid,
            role="user",
            created_at=created_at,
            payload_json=json.dumps({"text": f"Seat: {seat} — task"}),
        )

    def _write_allowances(self, scan_utc: str, rows: list[dict], *, pad_bytes: int = 0) -> None:
        lines: list[str] = []
        if pad_bytes > 0:
            filler = json.dumps({"utc": "2026-12-20T00:00:00Z", "action": "scan", "detail": "x" * 1000})
            lines.extend([filler] * ((pad_bytes // len(filler)) + 1))
        lines.append(json.dumps({
            "utc": scan_utc,
            "checkedAt": scan_utc,
            "workflow": "watchdog-hourly",
            "action": "allowances",
            "outcome": "ok",
            "allowances": rows,
        }))
        self.workflows_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_cli(self, *args: str, now: str = "2026-12-25T07:05:00Z", extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        assert self._binary is not None
        env = dict(os.environ)
        env.update({
            "HOME": str(self.dir),
            "TZ": "UTC",
            "LEAD_NEXT_NOW": now,
            "LEAD_NEXT_STATE_DIR": str(self.state_dir),
            "LEAD_NEXT_LOG": str(self.log_path),
            "LEAD_NEXT_PLANE_BIN": str(self.plane_bin),
            "LEAD_NEXT_OPEN_ITEMS_BIN": str(self.open_items_bin),
            "LEAD_NEXT_WORKFLOWS_LOG": str(self.workflows_log),
            "LEAD_NEXT_T3_DB": str(self.t3_db),
            "SEAT_MODELS_PATH": str(self.seat_models),
        })
        if extra_env:
            env.update(extra_env)
        if args and args[0] in ("--start", "--player"):
            output = self.dir / "caller-output"
            with output.open("w") as stream:
                result = subprocess.run([str(self._binary), *args], stdout=stream, stderr=subprocess.PIPE, text=True, timeout=30, env=env)
            result.stdout = output.read_text()
            return result
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, timeout=30, env=env)

    def _log_rows(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_fresh_install_after_report_edit_without_compiler(self):
        plat = BLOOD_CLI.host_platform()
        if not plat:
            self.skipTest("unsupported download platform")
        fresh = self.dir / "fresh"
        for name in ("repo-facts", "components", "common", "lead-next"):
            shutil.copytree(REPO / "blood" / name, fresh / "blood" / name, ignore=shutil.ignore_patterns(".blood"))
        for name in ("workspace.blood", "package.lock"):
            shutil.copyfile(REPO / "blood" / name, fresh / "blood" / name)
        (fresh / "scripts").mkdir()
        shutil.copy2(REPO / "scripts/ci-install-tool.sh", fresh / "scripts/ci-install-tool.sh")
        pins = REPO / "scripts/ci-tool-pins.txt"
        version, repo, filename, digest, _ = BLOOD_CLI.read_pin(pins, "lead-next", plat)
        data = pins.read_text()
        archive = self.dir / repo / "releases/download" / version / filename
        archive.parent.mkdir(parents=True)
        BLOOD_CLI._write_deterministic_tar_gz(archive, "lead-next", self._binary)
        local = fresh / "scripts/ci-tool-pins.txt"
        local.write_text(data.replace(digest, BLOOD_CLI.sha256_file(archive)))
        with (fresh / "blood/repo-facts/main.blood").open("a") as report:
            report.write("\n// report-only edit\n")
        env = dict(HOME=str(fresh), PATH="/usr/bin:/bin", BLOOD_CC="/missing/clang",
                   CI_TOOL_BASE_URL=self.dir.as_uri(), CI_TOOL_RETRY_DELAY="0")
        self._binary = fresh / ".local/share/blood/bin/lead-next"
        self.assertFalse(self._binary.exists())
        subprocess.run([sys.executable, REPO / "scripts/blood.py", "apply", fresh], env=env, check=True, timeout=60)
        log = fresh / ".local/state/blood/install.jsonl"
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])["packages"],
                         {"repo-facts": "prebuilt-stale", "lead-next": "prebuilt-ok"})
        self._add_thread("t", "antigravity", "2026-12-25T05:00:00Z")
        self._write_allowances("2026-12-25T06:58:00Z", [])
        result = self.run_cli("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["actionId"])

    def test_rendered_container_redirects_only_to_a_usable_picker(self):
        import source_tree
        cm = source_tree.ScratchChezmoi("personal")
        cm.config.write_text("data:\n  profile: personal\n  container:\n    enabled: true\n")
        hooks = cm.home / ".local/share/agent-harness/hooks"
        rendered = cm.run("apply", "--exclude=scripts,externals", text=True)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        picker = cm.home / ".local/share/blood/bin/lead-next"
        picker.parent.mkdir(parents=True, exist_ok=True)
        picker.symlink_to(self._binary)
        history = cm.home / ".local/state/steward-checks/allowances/history.jsonl"
        history.parent.mkdir(parents=True, exist_ok=True)
        path = str(cm.home / ".local/bin") + ":/usr/bin:/bin"
        ready = str(picker.parent) + ":" + path
        for tool, field, seat in (("t3_thread_launch", "message", "Lead"), ("delegate_task", "task", "Test Player")):
            payload = dict(tool_name="mcp__t3_code__" + tool, tool_input={field: "Seat: " + seat + "\nJOB-1"})

            def check(search, code):
                result = subprocess.run([sys.executable, "-I", hooks / "t3_text_gate.py", "--harness", "codex"],
                                        env=dict(HOME=str(cm.home), PATH=search), input=json.dumps(payload),
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, code, result.stderr)
                if code == 2:
                    self.assertIn("lead-next", result.stderr)

            history.unlink(missing_ok=True)
            with self.subTest(seat=seat, case="no local readings"):
                check(ready, 10)
            for raw in ("", "invalid", '{"at":"invalid","account":"example"}'):
                history.write_text(raw + "\n")
                with self.subTest(seat=seat, reading=raw):
                    check(ready, 10)
            history.write_text('{"at":"2026-12-25T06:58:00Z","account":"example"}\n')
            with self.subTest(seat=seat, case="picker outside PATH"):
                check(path, 10)
            check(ready, 2)

    def test_compiled_launch_hook_and_starts(self):
        import datetime
        import hashlib

        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        now -= datetime.timedelta(minutes=20)
        def at(minutes):
            return (now + datetime.timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        share = self.dir / ".local/share"
        (share / "blood/bin").mkdir(parents=True)
        (share / "blood/bin/lead-next").symlink_to(self._binary)
        (share / "steward-checks").symlink_to(REPO / "dot_local/share/steward-checks")
        hooks = share / "agent-harness/hooks"
        hooks.mkdir(parents=True)
        for name in ("t3_text_gate.py", "antigravity_payload.py", "executable_vouch_adapter.py"):
            shutil.copy(REPO / "dot_local/share/agent-harness/hooks" / name, hooks / name.removeprefix("executable_"))
        import hooks_render
        shutil.copy(hooks_render.hooks_dir("personal")/"guard_deadline.py", hooks)
        shutil.copy(REPO / "tests/seat-models/fixtures/seat-models.json", self.seat_models)
        self.plane_file.write_text(json.dumps([dict(key="JOB-1", title="Work", priority="urgent", labels=[],
                                                   waits_for_owner=False, created_at=at(-160))]))
        brief = self.dir / "brief"
        brief.write_text("Seat: Lead\nBoard item: JOB-1\nDo the work")
        meters = self.dir / "steward-checks/allowances"
        meters.mkdir(parents=True)
        readings, accounts = [], []
        for driver, used in [("codex", 10), ("claudeAgent", 60), ("antigravity", 10)]:
            key = hashlib.sha256(f"{driver}\nexample\nweekly\n".encode()).hexdigest()[:16]
            for offset, value in [(-240, 5), (-120, 10)]:
                readings.append(dict(at=at(offset), account=key, usedPercent=value, resetsAt=at(48*60)))
            accounts.append(dict(driver=driver, id="example", limits=dict(checkedAt=at(0), windows=[
                dict(kind="weekly", label="Weekly", usedPercent=used, resetsAt=at(48*60))])))
            self._add_thread(driver, driver, at(-240), at(-120))
        (meters / "history.jsonl").write_text("".join(json.dumps(r)+"\n" for r in sorted(readings, key=lambda r:r["at"])))
        (self.dir / "limits").write_text(json.dumps(dict(accounts=accounts)))
        def add_turn(driver):
            t3_store.add(self.t3_home, "orchestration_v2_projection_runs", run_id=driver, thread_id=driver, provider_instance_id=driver,
                         requested_at=at(-240), completed_at=at(-120), status="completed", payload_json=json.dumps(dict(startedAt=at(-240))))
        add_turn("codex")
        add_turn("claudeAgent")
        (self.dir / ".local/bin").mkdir()
        # A committed launch can still lose its reply. Simulate that in the fixture store.
        (self.dir / "accept.py").write_text(f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(REPO / 'tests/support')!r})
import t3_store
home = Path.home()
t3_store.add(home / '.t3', 'orchestration_v2_projection_messages',
             thread_id='accepted', role='user', payload_json=json.dumps(dict(text=(home / 'received').read_text())))
""")
        t3 = _write_fake_bin(self.dir / ".local/bin/t3", """
case "$1 $2" in
  "usage limits") cat "$HOME/limits" ;;
  "thread show") echo '{"thread":{"projectId":"example","providerInstanceId":"claudeAgent","model":"example"}}' ;;
  "thread send") cat >> "$HOME/resumed"; exit 0 ;;
  "thread start")
    test "$3" = example && test "$4" = - && test "$6/$8" = "${EXPECTED_MODEL:-codex/gpt-6.3-astra}" || exit 7
    test -n "$SCAN" || grep -q "estimated .* weekly points" "$HOME/caller-output" || exit 12
    tail -1 "$HOME/agent-ops/workflows.jsonl" | grep -q '"outcome":"estimate"' || exit 8
    cat > "$HOME/received"
    if test -n "$SCAN"; then
      item=$(grep "^Board item: " "$HOME/received") || item="missing board item"
      echo "$item" >> "$HOME/starts"
    fi
    if test -f "$HOME/accepted"; then python3 "$HOME/accept.py" || exit 13; exit 130; fi
    if test -f "$HOME/interrupted"; then exit 130; fi
    if test -f "$HOME/refuse"; then echo "Model example is not advertised by provider sample." >&2; exit 1; fi
    echo '{"threadId":"new"}' ;;
  *) exit 11 ;;
esac""")
        env = dict(HOME=str(self.dir), XDG_STATE_HOME=str(self.dir), ASK_OWNER_T3_BIN=str(t3),
                   T3CODE_THREAD_ID="parent", SEAT_MODELS_PATH=str(self.seat_models),
                   SEATS_POLICY_PATH=str(REPO / "dot_local/share/agent-harness/seats/seats.json"))
        t3_store.add(self.t3_home, "workflow_runs", run_id="review", workflow="review",
                     started_at=at(-1), status="running", input_json=json.dumps({"repo": "test", "pr": 1, "notifyThreadId": "new"}))
        t3_store.add(self.t3_home, "workflow_steps", run_id="other", kind="agent", name="review-test", thread_id="codex", turn_id="codex")
        policy = self.dir / "seats.json"
        policy.write_text(json.dumps(dict(json.loads(Path(env["SEATS_POLICY_PATH"]).read_text()), review_rule=None)))
        env["SEATS_POLICY_PATH"] = str(policy)
        env["PATH"] = str(share / "blood/bin") + os.pathsep + os.environ["PATH"]
        for name, field, seat, flag in [("t3_code__t3_thread_launch","message","Lead","--start"),
                                        ("t3_code_direct__delegate_task","task","Test Player","--player")]:
            payload = dict(tool_name="mcp__"+name,tool_input={field:"Seat: "+seat+"\nJOB-1"})
            hook = subprocess.run([sys.executable,"-I",str(hooks/"t3_text_gate.py"),"--harness","codex"],
                                  env={**os.environ,**env},input=json.dumps(payload),text=True,capture_output=True)
            self.assertEqual(hook.returncode, 2, hook.stderr)
            self.assertIn("lead-next "+flag+" JOB-1 BRIEF_FILE",hook.stderr)
        def start(flag="--start", *extra):
            if "--rank" not in extra:
                extra = (*extra, "--rank", "5")
            return self.run_cli(flag,"JOB-1",str(brief),*extra,now=at(0),extra_env=env)
        # Missing --rank is rejected on --start and --player.
        env["XDG_CONFIG_HOME"] = str(self.dir / ".config")
        marks_log = self.dir / "pace-marks.jsonl"
        fake_pace = _write_fake_bin(self.dir / "fake-pace-check", f'python3 -c \'import json,sys; open({json.dumps(str(marks_log))},"a").write(json.dumps(sys.argv[1:])+"\\n")\' "$@"')
        env["PACE_CHECK_BIN"] = str(fake_pace)
        self.assertNotEqual(self.run_cli("--start", "JOB-1", str(brief), now=at(0), extra_env=env).returncode, 0)
        self.assertNotEqual(self.run_cli("--player", "JOB-1", str(brief), now=at(0), extra_env=env).returncode, 0)
        # Over-pace usable accounts now launch (pace-check governs turns) and record --rank/--top via pace-check mark.
        over_codex = json.loads(json.dumps(accounts[0]))
        over_codex["limits"]["windows"][0]["usedPercent"] = 70
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[1], over_codex])))
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        started_over = start("--start", "--rank", "4", "--top")
        self.assertIn("Started new", started_over.stdout, started_over.stderr)
        marks = [json.loads(line) for line in marks_log.read_text().splitlines()]
        self.assertEqual(marks[-2], ["mark", "item:JOB-1", "--rank", "4", "--top"])
        self.assertEqual(marks[-1], ["mark", "new", "--rank", "4", "--top", "--clear-item", "JOB-1"])
        (meters / "dispatch.json").unlink()
        (self.dir / "received").unlink()
        def automatic(jobs, minutes=0):
            payload = dict(now=int(now.timestamp()*1000) + minutes*60000,marks={},balance=True,automatic=jobs)
            result = subprocess.run(["node","--experimental-strip-types",str(share/"steward-checks/allowance-check.ts"),"--t3",str(t3)],
                input=json.dumps(payload), env={**os.environ, **env, "SCAN":"1", "AGENT_COORDINATOR_THREAD_ID":"parent",
                "LEAD_NEXT_PLANE_BIN":str(self.plane_bin), "LEAD_NEXT_OPEN_ITEMS_BIN":str(self.open_items_bin),
                "PACE_CHECK_BIN":str(scan_pace),"RESET_BEACON_URL":"","CODEX_RESETS_URL":""}, text=True,capture_output=True,check=True)
            return json.loads(result.stdout)["balance"]
        scan_pace = _write_fake_bin(self.dir/"scan-pace", """if test "$1" = mark; then echo "$*" >> "$HOME/scan-marks"; exit 0; fi
echo '{"off":false,"paces":[{"plan":"claudeAgent","over_pace":false},{"plan":"codex","over_pace":false}]}'""")
        saved_plane = self.plane_file.read_text()
        saved_history = (meters/"history.jsonl").read_text()
        saved_limits = (self.dir/"limits").read_text()
        (self.dir/"limits").write_text(json.dumps(dict(accounts=[accounts[0],dict(accounts[1],limits=dict(checkedAt=at(0),windows=[dict(kind="weekly",label="Weekly",usedPercent=10,resetsAt=at(48*60))]))])))
        jobs = {f"AGENT-{n}": dict(updated_at=at(-10), lead="", wake="turn", rank=n, sort_order=3-n, created_at=at(-100)) for n in [2,1]}
        original_plane = self.plane_bin.read_text()
        self.plane_bin.write_text(original_plane + f'\nif test "$1" = show; then echo "{at(-10)}"; fi\n')
        self.assertEqual(automatic({"AGENT-1":dict(jobs["AGENT-1"],updated_at=at(-20))}),"Board changed")
        self.assertFalse((self.dir/"starts").exists())
        # Exercise the actual scheduled workflow through the compiled picker. Only the board
        # and external commands are stand-ins. Its own transition changes the next scan.
        sys.path.insert(0, str(REPO / "tests/t3-workflows"))
        from harness_lib import WATCHDOG_SETUP, WATCHDOG_END, run_harness
        import shlex
        rows = [dict(job, key=key, threads=[], prepared=True, paused=False, later=False,
                     blocked=False, handoff="", request=False) for key, job in jobs.items()]
        rows.append(dict(rows[0], key="AGENT-3", sort_order=0, paused=True, blocked=True))
        self.plane_file.write_text(json.dumps(rows))
        self.plane_bin.write_text(f'''#!/usr/bin/env python3
import json,sys,pathlib
board = pathlib.Path({str(self.plane_file)!r})
rows = json.loads(board.read_text())
cmd,key = sys.argv[1:3]
if cmd == "list":
    assert sys.argv[3:] == ["--automatic"]
    print(json.dumps(rows))
    # Busy board: an unrelated row changes after every scan.
    rows[-1]["updated_at"] += "x"
    board.write_text(json.dumps(rows))
elif cmd == "show":
    print(next(r["updated_at"] for r in rows if r["key"] == key))
elif cmd == "transition":
    for row in rows:
        if row["key"] == key:
            row.update(blocked=True,group="started")
    board.write_text(json.dumps(rows))
''')
        settings = dict(env, SCAN="1", AGENT_COORDINATOR_THREAD_ID="parent", LEAD_NEXT_PLANE_BIN=str(self.plane_bin),
                        LEAD_NEXT_OPEN_ITEMS_BIN=str(self.open_items_bin), PACE_CHECK_BIN=str(scan_pace),
                        RESET_BEACON_URL="", CODEX_RESETS_URL="")
        settings.pop("EXPECTED_MODEL")
        bridge = _write_fake_bin(self.dir/"node-for-scan", "exec env -i " +
            shlex.join([k+"="+v for k,v in settings.items()]) + ' EXPECTED_MODEL="$EXPECTED_MODEL" node "$@"')
        config = dict(STEWARD_HOSTNAME="omarchy", WATCHDOG_T3_BIN=str(t3), WATCHDOG_PLANE_ITEM_BIN=str(self.plane_bin),
                      STEWARD_CHECKS_DIR=str(share/"steward-checks"), STEWARD_NODE_BIN=str(bridge))
        run_harness("ready-start", WATCHDOG_SETUP + """
reset();
setSendMode("ok");
Object.assign(process.env, """ + json.dumps(config) + """);
const start = """ + str(int(now.timestamp()*1000)) + """;
for (const round of [0,1,2]) {
  process.env.WATCHDOG_NOW = String(start + round*600000);
  process.env.EXPECTED_MODEL = round ? "codex/gpt-6.3-astra" : "claudeAgent/claude-opus-5-6";
  await runAsync(WD, {});
  same(calls(""" + json.dumps(str(self.dir/"starts")) + """), ["Board item: AGENT-1","Board item: AGENT-2"].slice(0,round+1),
       "scheduled starts " + JSON.stringify(wdRows().filter(r=>r.action==="allowances").map(r=>[r.detail,r.balance])));
}
""" + WATCHDOG_END)
        self.assertEqual((self.dir/"scan-marks").read_text().splitlines(), [
            "mark item:AGENT-1 --rank 1", "mark new --rank 1 --clear-item AGENT-1",
            "mark item:AGENT-2 --rank 2", "mark new --rank 2 --clear-item AGENT-2"])
        self.plane_bin.write_text(original_plane + f'\nif test "$1" = show; then echo "{at(-10)}"; fi\n')
        (meters/"dispatch.json").unlink()
        (self.dir/"starts").unlink()
        (self.dir/"received").unlink()
        (meters/"history.jsonl").write_text(saved_history)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(2) as scans:
            self.assertEqual(list(scans.map(automatic, [jobs, jobs])).count("Started new"), 1)
        self.assertEqual((self.dir/"starts").read_text().splitlines(), ["Board item: AGENT-1"])
        env["EXPECTED_MODEL"] = "codex/gpt-6.3-astra"
        self.assertEqual(automatic({"AGENT-2":jobs["AGENT-2"]}, 10), "Started new")
        self.assertEqual((self.dir/"starts").read_text().splitlines(), ["Board item: AGENT-1", "Board item: AGENT-2"])
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        (self.dir/"received").unlink()
        (meters/"dispatch.json").unlink()
        self._add_thread("resting", "claudeAgent", at(-120))
        t3_store.add_column(self.t3_home, "orchestration_v2_projection_runs", "ordinal")
        t3_store.add_column(self.t3_home, "orchestration_v2_projection_messages", "run_id")
        t3_store.add_column(self.t3_home, "workflow_runs", "ended_at")
        t3_store.add(self.t3_home, "orchestration_v2_projection_runtime_requests", thread_id="question", status="pending")
        # Replay the night's intervals against a fresh meter, ending at 06:07.
        # Keep the first launch on record while cleanup acts on its answer.
        self.plane_file.write_text(json.dumps([dict(key="AGENT-1", group="unstarted", created_at=at(-150))]))
        def offset(hhmm):
            hh, mm = map(int, hhmm.split(":"))
            return hh*60 + mm - (6*60 + 7)
        for clock in ("04:49", "04:59", "05:09", "05:19", "05:29"):
            minute = offset(clock)
            self._write_allowances(at(minute), [dict(driver="claudeAgent", key="kc", kind="weekly",
                scope="", state="ok", left=80, headroomPerHour=0.5, sessionLeft=80,
                resetsAt=at(60), jobReady=clock == "05:29")])
            pick = json.loads(self.run_cli("--json", now=at(minute), extra_env=env).stdout)["pick"]
            if clock < "05:29":
                self.assertIsNone(pick)
            else:
                self.assertEqual(pick["model"]["instanceId"], "claudeAgent")
        self.assertEqual(automatic({"AGENT-1":jobs["AGENT-1"]}, offset("05:29")), "Started new")
        self.assertIn("AGENT-1", (self.dir/"received").read_text())
        (self.dir/"received").unlink()
        sys.path.insert(0, str(REPO/"tests/plane-page"))
        from test_plane_item import PlaneItemTests, items, SCRIPT
        board = PlaneItemTests()
        board.setUp()
        self.addCleanup(board.doCleanups)
        board.state["items"] = items(2)
        board.state["items"][0]["state"] = "s-prog"
        card = "a"*32
        board.state["comments"]["item-1"] = [
            dict(id="a",created_at=at(-110),comment_html="Given to: cleanup"),
            dict(id="b",created_at=at(-90),comment_html="Waits for: answer, until card "+card)]
        t3_store.add_column(self.t3_home, "orchestration_v2_projection_threads", "title")
        self._add_thread("cleanup", "claudeAgent", at(-120))
        t3_store.add(self.t3_home, "orchestration_v2_projection_messages", thread_id="cleanup", role="user",
                     created_at=at(offset("05:39")), payload_json=json.dumps(dict(text=f"Decision {card}: approve. yes\n(answered by Main)")))
        t3_store.add(self.t3_home, "scheduled_tasks", thread_id="cleanup", enabled=1, next_run_at=at(offset("12:00")))
        keyboard = self.dir/"keyboard"
        keyboard.write_text("Seat: Lead\nBoard item: WORK-2\nKeyboard")
        reader = _write_fake_bin(self.dir/"night-board", f'if test "$1" = list; then exec python3 "{SCRIPT}" "$@"; fi')
        manual = self.run_cli("--start","WORK-2",str(keyboard),"--rank","4",now=at(offset("06:07")),
            extra_env={**board.env(), **env, "LEAD_NEXT_PLANE_BIN":str(reader),"EXPECTED_MODEL":"codex/gpt-6.3-astra"})
        self.assertIn("Started new", manual.stdout, manual.stderr)
        self.assertIn("Keyboard", (self.dir/"received").read_text())
        self.assertFalse((self.dir/"resumed").exists())
        (self.dir/"received").unlink()
        (meters/"dispatch.json").unlink()
        t3_store.add(self.t3_home, "orchestration_v2_projection_subagents", thread_id="other", status="completed", child_thread_id=None, updated_at=at(-1))
        t3_store.add(self.t3_home, "orchestration_v2_projection_provider_threads", provider_thread_id="other", payload_json="{}")
        for blocked in ("cleanup", "question"):
            if blocked != "cleanup":
                self._add_thread(blocked, "claudeAgent", at(-120))
            jobs["AGENT-1"]["lead"] = blocked
            self.assertEqual(automatic(jobs), "Started new")
            self.assertIn("Board item: AGENT-2", (self.dir/"received").read_text())
            (self.dir/"received").unlink()
            (meters/"dispatch.json").unlink()
        self.assertFalse((self.dir/"resumed").exists())
        jobs["AGENT-2"]["lead"] = "cleanup"
        self.assertEqual(automatic(jobs), "No eligible account for waiting leads")
        self.assertFalse((self.dir/"received").exists())
        self.assertFalse((self.dir/"resumed").exists())
        jobs["AGENT-2"]["lead"] = ""
        self.assertEqual(automatic({}), "No prepared job with room")
        log = [json.loads(line) for line in (self.dir/"agent-ops/workflows.jsonl").read_text().splitlines()]
        self.assertTrue(any(r.get("outcome") == "started" and r.get("item") == "AGENT-2" for r in log))
        self.assertTrue(any(r.get("outcome") == "wait" and r.get("reason") == "No prepared job with room" for r in log))
        jobs["AGENT-1"]["lead"] = "resting"
        self.assertEqual(automatic(jobs), "Resumed AGENT-1")
        jobs["AGENT-2"].update(lead="resting", wake="second-answer", handoff="Waits for: reply, until AGENT-3")
        self.assertNotIn("Resumed", automatic(jobs, 5))
        jobs["AGENT-2"]["dependency_done"] = False
        self.assertNotIn("Resumed", automatic(jobs, 8))
        self.assertTrue(any(r.get("item") == "AGENT-2" and r.get("reason") == "dependency"
                            for r in map(json.loads, self.workflows_log.read_text().splitlines())))
        jobs["AGENT-2"]["dependency_done"] = True
        self.assertEqual(automatic(jobs, 10), "Resumed AGENT-2")
        self.assertEqual(automatic(jobs, 20), "No prepared job with room")
        self.assertTrue(any(r.get("outcome") == "skipped" and r.get("reason") == "already woken"
                            for r in map(json.loads, (self.dir/"agent-ops/workflows.jsonl").read_text().splitlines())))
        self.assertEqual((self.dir/"resumed").read_text().count("AGENT-2"), 1)
        self.assertEqual((self.dir/"resumed").read_text().count("AGENT-1"), 1)
        self.assertFalse((self.dir/"received").exists())
        (meters/"dispatch.json").unlink()
        self.plane_file.write_text(saved_plane)
        (meters/"history.jsonl").write_text(saved_history)
        (self.dir/"limits").write_text(saved_limits)
        # An exhausted (100% used) account or one that cannot cover the job's estimated cost still waits at start.
        exhausted = json.loads(json.dumps(accounts[1]))
        exhausted["limits"]["windows"][0]["usedPercent"] = 100
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[exhausted])))
        for flag in ("--start", "--player"):
            held = start(flag)
            self.assertIn("Wait", held.stdout, held.stderr)
            self.assertIn("neon: weekly reading failed", held.stdout)
        low_balance = json.loads(json.dumps(accounts[1]))
        low_balance["limits"]["windows"][0]["usedPercent"] = 99
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[low_balance])))
        self.assertIn("cannot cover", start("--player").stdout)
        (self.dir / "limits").write_text("invalid")
        self.assertIn("weekly allowance reading failed", start().stdout)
        self.assertFalse((self.dir / "received").exists())
        normal = self.plane_file.read_text()
        hard = dict(json.loads(normal)[0], labels=["hard-build"], created_at=at(-200))
        self.plane_file.write_text(json.dumps([hard, dict(json.loads(normal)[0], key="JOB-2")]))
        # Both Google and Claude can start the hard build. Google has more room.
        google = accounts.pop()
        competing = json.loads(json.dumps(accounts[1]))
        competing["limits"]["windows"][0]["usedPercent"] = 11
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[competing])))
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        held = start()
        self.assertIn("two review families cannot fit", held.stdout, held.stderr)
        self.assertFalse((self.dir / "received").exists())
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[competing, accounts[0]])))
        env["EXPECTED_MODEL"] = "codex/gpt-6.3-astra"
        self.assertIn("Started new", start().stdout)
        saved = json.loads((meters / "dispatch.json").read_text())["starts"][-1]
        self.assertEqual(sorted(saved["reviews"]), ["claudeAgent", "codex"])
        def select(run, *prior):
            result = subprocess.run(["node","--experimental-strip-types",str(share / "steward-checks/allowance-check.ts"),
                                     "--review",run,*prior],env={**os.environ,**env},text=True,capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        import sqlite3
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[0],google])))
        t3_store.add(self.t3_home, "workflow_runs", run_id="page", workflow="vouch",
                     started_at=at(-1), status="running", input_json=json.dumps({"file":"report.md","notifyThreadId":"new"}))
        self.assertEqual(select("page")["accounts"], ["codex","antigravity"])
        page_state = json.loads((meters / "dispatch.json").read_text())
        self.assertEqual(page_state["starts"][-1]["reviews"], saved["reviews"])
        self.assertEqual(page_state["panels"]["page"], ["codex","antigravity"])
        # --exclude drops a failed reviewer family and lets the remaining funded pair step in.
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[0], google, competing])))
        self.assertEqual(sorted(select("page", "--exclude", "antigravity")["accounts"]), ["claudeAgent", "codex"])
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[0], google])))
        t3_store.finish_workflow(self.t3_home, "page")
        import threading
        with sqlite3.connect(meters / "dispatch.lock", check_same_thread=False) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            # real-clock: SQLite waits in the Node process, which cannot see a Python fake clock or signal a blocked BEGIN.
            release = threading.Timer(1, lock.rollback)
            release.start()
            try:
                self.assertEqual(select("review")["accounts"], ["codex","antigravity"])
            finally:
                release.join()
        self.assertEqual(select("review", "codex", "antigravity", "claudeAgent")["accounts"], ["codex","antigravity"])
        self.assertIn("reading", select("review", *saved["reviews"])["reason"])
        empty = json.loads(json.dumps(competing))
        empty["limits"]["windows"][0]["usedPercent"] = 100
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[0], google, empty])))
        self.assertEqual(select("review", *saved["reviews"])["accounts"], ["codex","antigravity"])
        state = json.loads((meters / "dispatch.json").read_text())
        self.assertFalse(state["starts"][-1].get("reviews"))
        self.assertEqual(state["panels"]["review"], ["codex","antigravity"])
        t3_store.add(self.t3_home, "workflow_runs", run_id="another", workflow="review",
                     started_at=at(-1), status="running", input_json=json.dumps({"repo":"test","pr":2}))
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[accounts[0],google,competing])))
        choice = select("another")
        self.assertEqual(len(choice["accounts"]), 3)
        self.assertEqual(len(json.loads((meters / "dispatch.json").read_text())["panels"]), 2)
        t3_store.finish_workflow(self.t3_home, "review")
        again = select("another")
        self.assertAlmostEqual(again["budgets"][0]["spare"]-choice["budgets"][0]["spare"], 0.18, places=3)
        self.assertEqual(list(json.loads((meters / "dispatch.json").read_text())["panels"]), ["another"])
        add_turn("antigravity")
        (meters / "dispatch.json").unlink()
        (self.dir / "received").unlink()
        reviewer_only = json.loads(json.dumps(google))
        reviewer_only["limits"]["windows"][0]["usedPercent"] = 98
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[competing, reviewer_only])))
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        for n in range(3, 9):
            self._add_thread(f"active-{n}", "codex", at(-200))
        queue = self.plane_file.read_text()
        jobs = [dict(key=f"JOB-{n}", group="started", handoff=f"Given to: active-{n}", sort_order=n)
                for n in range(3, 9)]
        jobs.append(dict(key="JOB-9", group="started", sort_order=1, handoff="Waits for: renewal: room, until " + at(-1)))
        jobs.append(dict(key="JOB-10", group="started", sort_order=0, handoff="Waits for: delivery: laptop, until tomorrow"))
        waiting = json.loads(queue)
        waiting[0].update(sort_order=2, group="unstarted", handoff="Waits for: a free place, until JOB-3")
        self.plane_file.write_text(json.dumps(waiting + jobs))
        self._write_allowances(at(-1), [dict(driver="claudeAgent", key="kc", kind="weekly", scope="", state="ok",
            left=80, headroomPerHour=0.5, sessionLeft=80, resetsAt=at(60), jobReady=True)])
        self.plane_bin.write_text(f'''#!/bin/sh
printf "%s\\n" "$*" >> "{self.plane_calls}"
if [ "${{1:-}}" = "list" ]; then
  case "$LEAD_NEXT_JOB_KIND" in
  player) ;;
  *) test "$6" = "--leads" || exit 4 ;;
  esac
  cat "{self.plane_file}"
fi
''')
        report = json.loads(self.run_cli("--json", now=at(0), extra_env=env).stdout)
        self.assertEqual(len(report["running"]), 6)
        self.assertEqual(report["paused"], ["JOB-9"])
        self.assertEqual(report["wake"], "JOB-9")
        self.assertEqual(self._log_rows()[-1]["running_count"], 6)
        held = start()
        self.assertIn("Resume JOB-9", held.stdout, held.stderr)
        self.assertNotIn("JOB-10", held.stdout)
        self.assertFalse((self.dir / "received").exists())
        env["EXPECTED_MODEL"] = "claudeAgent/claude-sonnet-5-5"
        self.assertIn("Started new", start("--player").stdout)
        report = json.loads(self.run_cli("--json", now=at(0), extra_env=env).stdout)
        self.assertIsNone(report["wake"])
        self.assertIn("Wait", start().stdout)
        (meters / "dispatch.json").unlink()
        (self.dir / "received").unlink()
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        self._add_thread("retired", "claudeAgent", at(-220), at(-180), title="JOB-9")
        (meters / "dispatch.json").write_text(json.dumps(dict(since=at(-240), starts=[
            dict(key="claudeAgent", at=at(-220), cost=0.01, id="retired", kind="lead", item="JOB-9")
        ])))
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[google, competing])))
        env["EXPECTED_MODEL"] = "antigravity/gemini-4-neon"
        jobs[-2]["handoff"] = "Waits for: Google and Cursor gaps, until 2020-01-01"
        self.plane_file.write_text(json.dumps(waiting + jobs))
        for options in (env, dict(env, LEAD_NEXT_MOVE="JOB-9:neon")):
            replacement = self.run_cli("--start", "JOB-9", str(brief), "--rank", "5", now=at(0), extra_env=options)
            self.assertFalse((self.dir / "received").exists(), replacement.stdout)
            self.assertIn("Resume JOB-9", replacement.stdout)
        (meters / "dispatch.json").unlink()
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[competing, reviewer_only])))
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        jobs[-2]["sort_order"] = 12
        self.plane_file.write_text(json.dumps(waiting + jobs))
        alone = start()
        self.plane_file.write_text(queue)
        self.assertIn("Started new", alone.stdout, alone.stderr)
        (meters / "dispatch.json").unlink()
        (self.dir / "limits").write_text(json.dumps(dict(accounts=[google, competing])))
        env["EXPECTED_MODEL"] = "antigravity/gemini-4-neon"
        neon = start()
        self.assertIn("Started new", neon.stdout, neon.stderr)
        self.assertIn("JOB-1 (hard-build)", (self.dir / "received").read_text())
        del env["EXPECTED_MODEL"]
        (meters / "dispatch.json").unlink()
        (self.dir / "received").unlink()

        # A reserved Claude account must not block the first job on Codex.
        limits = json.dumps(dict(accounts=accounts))
        available = json.loads(limits)
        available["accounts"][1]["limits"]["windows"][0]["usedPercent"] = 10
        (self.dir / "limits").write_text(json.dumps(available))
        (meters / "dispatch.json").write_text(json.dumps(dict(since=at(-120), starts=[
            dict(key="claudeAgent", at=at(-1), cost=5, id="earlier", kind="lead", item="JOB-3")
        ])))
        blocked = self.run_cli("--start", "JOB-2", str(brief), "--rank", "5", now=at(0), extra_env=env)
        self.assertIn("JOB-1", blocked.stdout)
        self.assertFalse((self.dir / "received").exists())
        launched = start()
        self.assertIn("Started new", launched.stdout, launched.stderr)
        self.assertIn("JOB-1 (hard-build)", (self.dir / "received").read_text())
        (meters / "dispatch.json").unlink()
        self.plane_file.write_text(normal)
        # With the explicit Sonnet-first table, the Claude account still starts Opus.
        available["accounts"][0]["limits"]["windows"][0]["usedPercent"] = 60
        (self.dir / "limits").write_text(json.dumps(available))
        env["EXPECTED_MODEL"] = "claudeAgent/claude-opus-5-6"
        claude = start()
        self.assertIn("Started new", claude.stdout, claude.stderr)
        (meters / "dispatch.json").unlink()
        # The lead rule must not change the first configured model for players.
        env["EXPECTED_MODEL"] = "claudeAgent/claude-sonnet-5-5"
        player = start("--player")
        self.assertIn("Started new", player.stdout, player.stderr)
        self.assertIn("Seat: Test Player — Sonnet", (self.dir / "received").read_text())
        del env["EXPECTED_MODEL"]
        (meters / "dispatch.json").unlink()
        (self.dir / "limits").write_text(limits)
        interrupted = self.dir / "interrupted"
        interrupted.touch()
        self.assertNotEqual(start().returncode, 0)
        interrupted.unlink()
        self.assertIn("Unconfirmed start", start().stdout)
        (meters / "dispatch.json").unlink()
        (self.dir / "accepted").touch()
        self.assertIn("Started accepted", start().stdout)
        (self.dir / "accepted").unlink()
        self.assertIn("Already started", start().stdout)
        (meters / "dispatch.json").unlink()
        (self.dir / "refuse").touch()
        self.assertNotEqual(start().returncode,0)
        (self.dir / "refuse").unlink()
        first=start()
        self.assertEqual(first.returncode,0,first.stderr)
        self.assertRegex(first.stdout,r"estimated .* weekly points.*\nStarted new")
        plane_log = self.plane_calls.read_text()
        self.assertIn("transition JOB-1 --state In Progress --group started", plane_log)
        self.assertIn("comment JOB-1 --text Given to: new", plane_log)
        saved = json.loads((meters / "dispatch.json").read_text())["starts"][0]
        self.assertGreaterEqual(datetime.datetime.fromisoformat(saved["at"].replace("Z", "+00:00")).timestamp(),
                                (self.dir / "received").stat().st_mtime_ns // 1_000_000 / 1000)
        self.assertIn("Do the work",(self.dir/"received").read_text())
        self.assertIn("Already started", start().stdout)
        (meters/"dispatch.json").unlink()
        (self.dir/"received").unlink()
        over_pace_bin = self.dir / "pace-check-over"
        over_pace_bin.write_text('#!/bin/sh\nif [ "$1" = "list" ]; then echo \'{"off":false,"paces":[{"plan":"codex","over_pace":true},{"plan":"antigravity","over_pace":true},{"plan":"claudeAgent","over_pace":true}]}\'; exit 0; fi\nexit 0\n')
        over_pace_bin.chmod(0o755)
        over_res = self.run_cli("--start", "JOB-1", str(brief), "--rank", "2", now=at(0), extra_env={**env, "PACE_CHECK_BIN": str(over_pace_bin)})
        self.assertEqual(over_res.returncode, 0, over_res.stderr)
        self.assertIn("over pace per pace-check", over_res.stdout)
        self.assertFalse((self.dir/"received").exists())
        # --top still starts even while pace-check reports over_pace, and pace-check off also allows normal starts.
        top_over_res = self.run_cli("--start", "JOB-1", str(brief), "--rank", "1", "--top", now=at(0), extra_env={**env, "PACE_CHECK_BIN": str(over_pace_bin)})
        self.assertIn("Started new", top_over_res.stdout, top_over_res.stderr)
        (meters/"dispatch.json").unlink()
        (self.dir/"received").unlink()
        off_pace_bin = self.dir / "pace-check-off"
        off_pace_bin.write_text('#!/bin/sh\nif [ "$1" = "list" ]; then echo \'{"off":true,"paces":[{"plan":"codex","over_pace":true},{"plan":"antigravity","over_pace":true},{"plan":"claudeAgent","over_pace":true}]}\'; exit 0; fi\nexit 0\n')
        off_pace_bin.chmod(0o755)
        off_res = self.run_cli("--start", "JOB-1", str(brief), "--rank", "2", now=at(0), extra_env={**env, "PACE_CHECK_BIN": str(off_pace_bin)})
        self.assertIn("Started new", off_res.stdout, off_res.stderr)
        (meters/"dispatch.json").unlink()
        (self.dir/"received").unlink()
        # A test player must not start when the item waits for an owner answer (open card or description wait).
        self.open_items_file.write_text(json.dumps([{"kind": "card", "item": "JOB-1", "runId": "card-1"}]))
        waiting_player = start("--player")
        self.assertEqual(waiting_player.returncode, 0, waiting_player.stderr)
        self.assertIn("waiting for an owner answer", waiting_player.stdout)
        self.assertFalse((self.dir/"received").exists())
        self.open_items_file.write_text("[]")
        self.plane_file.write_text(json.dumps([dict(key="JOB-1", title="One", priority="high", created_at="2026-12-20T00:00:00Z", waits_for_owner=True)]))
        waiting_desc = start("--player")
        self.assertEqual(waiting_desc.returncode, 0, waiting_desc.stderr)
        self.assertIn("waiting for an owner answer", waiting_desc.stdout)
        self.assertFalse((self.dir/"received").exists())
        self.plane_file.write_text(normal)
        # Independently replay the same readings without the new start.
        self.plane_calls.write_text("")
        original = brief.read_text()
        brief.write_text("Seat: Fresh Player — Try the retry button and report the result here.\nBoard item: JOB-1")
        player=start("--player")
        brief.write_text(original)
        self.assertIn("Started new",player.stdout,player.stderr)
        self.assertNotIn("transition JOB-1", self.plane_calls.read_text())
        self.assertNotIn("comment JOB-1", self.plane_calls.read_text())
        self.assertTrue((self.dir/"received").read_text().startswith("Seat: Test Player"))
        self.assertIn("Try the retry button and report the result here.", (self.dir/"received").read_text())
        (meters/"dispatch.json").unlink()
        def scan(minutes=0):
            r=subprocess.run(["node","--experimental-strip-types",str(share/"steward-checks/allowance-check.ts"),"--t3",str(t3)],
                             input=json.dumps(dict(now=int(now.timestamp()*1000)+minutes*60000,marks={},balance=True)),
                             env={**os.environ,**env,"RESET_BEACON_URL":"data:application/json,{}","CODEX_RESETS_URL":""},text=True,capture_output=True,check=True)
            return json.loads(r.stdout)["balance"]
        self.assertEqual(scan(), "Recorded job costs")
        # A settled lead has a paid source turn and a flat destination.
        state = json.loads((meters / "dispatch.json").read_text())
        state["starts"] = [dict(key="claudeAgent", kind="lead", at=at(-15*24*60), cost=5, id="claudeAgent", run="early", item="JOB-2")]
        (meters / "dispatch.json").write_text(json.dumps(state))
        t3_store.add(self.t3_home, "orchestration_v2_projection_runs", thread_id="claudeAgent",
                     provider_instance_id="codex", requested_at=at(3), completed_at=at(4),
                     status="completed", payload_json=json.dumps(dict(startedAt=at(3))))
        scan(10)
        reports = lambda: [r for r in map(json.loads, self.workflows_log.read_text().splitlines()) if r.get("startRun") == "early"]
        self.assertEqual([r["outcome"] for r in reports()], ["awaiting-meter"])
        # A start consults a temporary reading. Only the scheduled check
        # persists a reading and therefore owns settlement.
        accounts[0]["limits"]["checkedAt"] = at(15)
        accounts[0]["limits"]["windows"][0]["usedPercent"] += 1
        (self.dir / "limits").write_text(json.dumps(dict(accounts=accounts)))
        interrupted.touch()
        start()
        interrupted.unlink()
        self.assertEqual([r["outcome"] for r in reports()], ["awaiting-meter"])
        accounts[0]["limits"]["checkedAt"] = at(20)
        accounts[0]["limits"]["windows"][0]["usedPercent"] += 1
        (self.dir / "limits").write_text(json.dumps(dict(accounts=accounts)))
        scan(20)
        self.assertEqual([r["outcome"] for r in reports()], ["awaiting-meter", "partial"])
        costs = {part["key"]: part["points"] for part in reports()[-1]["parts"]}
        self.assertEqual(costs, {"codex": 2, "claudeAgent": 5})
        outcomes=[json.loads(line)["outcome"] for line in self.workflows_log.read_text().splitlines()]
        self.assertEqual(outcomes.count("started"),11)
        self.assertEqual(outcomes.count("refused"),1)

    def test_shared_titles_previous_lead_and_utc(self):
        self._add_thread("first", "claudeAgent", "2026-12-22T01:00:00Z", "2026-12-23T01:00:00Z", title="JOB-3")
        self._add_thread("second", "codex", "2026-12-23T02:00:00Z", "2026-12-24T02:00:00Z", title="JOB-3")
        self._add_thread("active", "codex", "2026-12-24T03:00:00Z", title="Lead JOB-4, 5 and JOB-6")
        self._write_allowances("2026-12-25T06:58:00Z", [
            dict(driver="claudeAgent", key="kc", kind="weekly", state="ok", left=80, headroomPerHour=0.5),
            dict(driver="codex", key="kx", kind="weekly", state="ok", left=50, headroomPerHour=-0.5)])
        self.plane_file.write_text(json.dumps([
            dict(key="JOB-3", group="started", sort_order=1, lead="first", handoff="Waits for: a place, until JOB-4"),
            dict(key="JOB-5", group="started", handoff="Given to: retired"),
            dict(key="JOB-6", group="started", handoff="Given to: retired"),
            dict(key="JOB-7", handoff="Waits for: delivery: drive, until 2026-12-25"),
            dict(key="JOB-8", handoff="Waits for: build, until OTH-12", dependency_done=True),
        ]))
        r = json.loads(self.run_cli("--json", extra_env={"TZ":"America/Los_Angeles"}).stdout)
        with self.subTest("titles"):
            self.assertEqual(r["running"], ["JOB-5","JOB-6"])
        with self.subTest("previous"):
            self.assertIsNone(r["wake_model"])
            self.assertIsNone(r["move_first"])
        with self.subTest("expiry"):
            self.assertEqual([w["key"] for w in r["waiting"]], ["JOB-7","JOB-8"])

    def test_numbered_order_precedes_position(self):
        self.plane_file.write_text(json.dumps([dict(key=f"JOB-{i}", sort_order=i, rank=3-i) for i in (1,2)]))
        self._write_allowances("2026-12-25T06:58:00Z", [])
        self.assertEqual([j["key"] for j in json.loads(self.run_cli("--json").stdout)["waiting"]], ["JOB-2","JOB-1"])

    def test_wait_end_and_lead_replacement(self):
        self._add_thread("old", "codex", "2026-12-23T02:00:00Z", "2026-12-24T02:00:00Z", title="JOB-3")
        self._add_thread("new", "codex", "2026-12-24T01:00:00Z", title="JOB-4")
        self._write_allowances("2026-12-25T06:58:00Z", [
            dict(driver="claudeAgent", key="kc", kind="weekly", state="ok", left=80, headroomPerHour=0.5),
            dict(driver="codex", key="kx", kind="weekly", state="ok", left=50, headroomPerHour=-0.5)])
        queue = [dict(key="JOB-1", group="completed"),
                 dict(key="JOB-3", group="started", sort_order=1, handoff="Waits for: a place, until JOB-4"),
                 dict(key="JOB-4", group="started", handoff="Given to: stale")]
        waits = ["work, until JOB-1", "count: use, until 2026-12-24", "answer, until card " + "a"*32,
                 "count: use, until 2026-12-25T07:06:00Z", "work, until JOB-4", "answer, until card " + "b"*32]
        self.open_items_file.write_text(json.dumps([dict(kind="card", runId="b"*32)]))
        queue.extend(dict(key=f"JOB-{n}", group="unstarted", sort_order=n, handoff="Waits for: "+note)
                     for n,note in enumerate(waits,5))
        def read():
            self.plane_file.write_text(json.dumps(queue))
            return json.loads(self.run_cli("--json").stdout)
        r = read()
        with self.subTest("stale assignment"):
            self.assertEqual(r["running"], ["JOB-4"])
            self.assertEqual(r["pause"], "JOB-4")
        with self.subTest("ended waits"):
            self.assertEqual([j["key"] for j in r["waiting"]], ["JOB-5","JOB-6","JOB-7"])
        with self.subTest("settled account"):
            self.assertIsNone(r["wake_model"])
            self.assertIsNone(r["move_first"])
        queue[1].update(key="JOB-11", handoff="Waits for: room on Codex, until JOB-4")
        with self.subTest("board account"):
            self.assertIsNone(read()["wake_model"])
        queue[1].update(lead="new", wake_id="second")
        r = read()
        self.assertIsNone(r["pick"])
        self.assertEqual(r["wake"], "JOB-11")
        self.assertEqual(r["wake_id"], "second")
        for end in ("2026-12-25", "2026-12-25T07:05Z", "2026-12-25T07:05:00Z",
                    "2026-12-25T07:04:59.999Z", "JOB-1", "card " + "a"*32):
            with self.subTest(end=end):
                queue[1].update(group="unstarted", lead="", handoff="Waits for: check, until "+end)
                self.assertEqual(read()["pick"]["item"]["key"], "JOB-11")
                queue[1]["group"] = "started"
                returned = read()
                self.assertEqual(returned["wake"], "JOB-11")
                self.assertIsNone(returned["wake_model"])
                queue[1]["lead"] = "new"
                returned = read()
                self.assertEqual(returned["wake"], "JOB-11")
                self.assertIsNotNone(returned["wake_model"])
                self.assertNotIn("JOB-11", returned["running"])
        queue[1].update(handoff="Waits for: renewal: allowance, until 2026-12-26")
        self.assertNotIn("JOB-11", read()["paused"])
        queue[1].update(handoff="Waits for: count: use, until 2026-12-25T07:05:00.001Z")
        self.assertNotIn("JOB-11", read()["paused"])

    def test_end_to_end_ranking_owner_waits_tail_read_and_action_log_privacy(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-650", "title": "Secret owner-wait title", "priority": "urgent", "target_date": "2026-12-25", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-23T01:00:00Z"},
            {"key": "AGENT-652", "title": "Secret folded-card title", "priority": "urgent", "target_date": "2026-12-25", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-23T01:30:00Z"},
            {"key": "AGENT-478", "title": "Secret waits-for-michael title", "priority": "urgent", "target_date": "2026-12-26", "start_date": None, "labels": [], "waits_for_owner": True, "created_at": "2026-12-23T02:00:00Z"},
            {"key": "AGENT-623", "title": "Secret deadline title", "priority": "medium", "target_date": "2026-12-28", "start_date": None, "labels": [], "waits_for_owner": False, "created_at": "2026-12-24T23:50:00Z"},
            {"key": "AGENT-699", "title": "Future item", "priority": "urgent", "target_date": "2026-12-26", "start_date": "2026-12-30", "labels": [], "waits_for_owner": False, "created_at": "2026-12-20T01:00:00Z"},
        ]), encoding="utf-8")
        self.open_items_file.write_text(json.dumps([
            {"kind": "card", "item": "Plane: agent-650-alerts", "mover": "card"},
            {"kind": "gate", "item": "run-g:approve-plan", "mover": "gate", "folded_cards": [{"runId": "run-c", "rule": "link", "question": "Ship?", "item": "https://plane.example/browse/AGENT-652"}]},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 16.0, "headroomPerHour": 0.23, "mayUsePerHour": 0.84, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
            {"driver": "codex", "key": "kx", "kind": "weekly", "scope": "", "state": "low", "left": 13.0, "headroomPerHour": -3.94, "mayUsePerHour": 0.33, "sessionLeft": 90.0, "resetsAt": "2026-12-26T22:21:07Z", "ageMinutes": 2},
        ], pad_bytes=2_300_000)

        r_json = self.run_cli("--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        data = json.loads(r_json.stdout)
        self.assertTrue(data["actionId"])
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-623")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual(data["ownerWaitCount"], 3)
        self.assertEqual(data["ownerWaits"], ["AGENT-478 (description)", "AGENT-650 (card)", "AGENT-652 (card)"])
        self.assertEqual([w["key"] for w in data["waiting"]], ["AGENT-623"])

        r_text = self.run_cli()
        self.assertEqual(r_text.returncode, 0, r_text.stderr)
        self.assertIn("Pick AGENT-623 on neon (+0.74 pts/h)", r_text.stdout)
        self.assertIn("AGENT-478 (description)", r_text.stdout)

        rows = self._log_rows()
        self.assertEqual([r["format"] for r in rows], ["json", "text"])
        self.assertEqual(rows[0]["owner_waits"], ["AGENT-478 (description)", "AGENT-650 (card)", "AGENT-652 (card)"])
        self.assertEqual(len({r["action_id"] for r in rows}), 2)
        self.assertNotIn("Secret", self.log_path.read_text(encoding="utf-8"))

    def test_anti_stampede_ignores_builders_and_reviewers_and_tracks_cached_reading_age(self) -> None:
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-701", "title": "Work 1", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        # At 07:58Z Google still reports its 06:58Z cached reading (ageMinutes: 60).
        self._write_allowances("2026-12-25T07:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.40, "mayUsePerHour": 0.90, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 60.0, "headroomPerHour": 1.10, "mayUsePerHour": 1.50, "sessionLeft": 80.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 60},
        ])
        # A builder on claudeAgent must NOT block claudeAgent; a Lead on antigravity started at 07:01Z STILL blocks antigravity despite the 07:58Z scan timestamp.
        self._add_thread("mcp:launch:builder-claude", "claudeAgent", "2026-12-25T07:59:00Z", seat="Builder")
        self._add_thread("mcp:launch:lead-agy", "antigravity", "2026-12-25T07:01:00Z", seat="Lead")
        # A settled reviewer on antigravity must NOT cancel out the net-new Lead!
        self._add_thread("mcp:launch:rev-agy", "antigravity", "2026-12-25T05:00:00Z", settled_at="2026-12-25T07:10:00Z", seat="Reviewer")
        r1 = self.run_cli("--json", now="2026-12-25T08:00:00Z")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1["pick"]["model"]["name"], "opus")

        # Once a real older Lead on antigravity settles after 06:58Z, 1-for-1 replacement unlocks antigravity.
        self._add_thread("mcp:launch:old-lead-agy", "antigravity", "2026-12-25T05:00:00Z", settled_at="2026-12-25T07:15:00Z", seat="Lead")
        r2 = self.run_cli("--json", now="2026-12-25T08:00:00Z")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["pick"]["model"]["name"], "neon")

    def test_hard_build_stale_reset_and_unnamed_sonnet_lead_fallback(self) -> None:
        # Without a rotation, prefer the lead over a reviewer on the same account.
        raw = json.loads(self.seat_models.read_text(encoding="utf-8"))
        del raw["lead_rotation"]
        defaults = self.dir / ".local/share/agent-harness/seats/lead-defaults.json"
        defaults.parent.mkdir(parents=True, exist_ok=True)
        defaults.write_text(json.dumps(json.loads((REPO / "tests/seat-models/fixtures/seat-models.json").read_text())["lead_rotation"]))
        raw["reviewers"][0]["label"] = "Opus 5.6 high"
        raw["lead"] = {"label": "Opus 5.6 low", "instanceId": "claudeAgent", "model": "claude-opus-5-6", "options": []}
        self.seat_models.write_text(json.dumps(raw), encoding="utf-8")

        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-800", "title": "Hard task", "priority": "urgent", "target_date": None, "start_date": None, "labels": ["hard-build"], "created_at": "2026-12-24T01:00:00Z"},
            {"key": "AGENT-801", "title": "Normal task", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T02:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.90, "mayUsePerHour": 1.00, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "readingAt": "2026-12-25T06:56:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "readingAt": "2026-12-25T06:56:00Z", "ageMinutes": 2},
        ])
        r_lead_opus = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(r_lead_opus.returncode, 0, r_lead_opus.stderr)
        self.assertIn("google-opus", [m["name"] for m in json.loads(r_lead_opus.stdout)["models"]])
        p_lo = json.loads(r_lead_opus.stdout)["pick"]
        self.assertEqual((p_lo["item"]["key"], p_lo["model"]["label"]), ("AGENT-800", "Opus 5.6 low"))

        explicit = dict(raw, lead_rotation=json.loads(defaults.read_text()))
        self.seat_models.write_text(json.dumps(explicit))
        recommended = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(json.loads(recommended.stdout)["pick"]["model"]["model"], "claude-opus-5-6")

        # A Google Opus lead has no reading here. The other Opus can still take hard builds.
        raw["lead"] = {"label": "Google Opus", "instanceId": "antigravity", "model": "claude-opus-5-5", "options": []}
        self.seat_models.write_text(json.dumps(raw), encoding="utf-8")
        other = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(other.returncode, 0, other.stderr)
        pick = json.loads(other.stdout)["pick"]
        self.assertEqual((pick["item"]["key"], pick["model"]["instanceId"]), ("AGENT-800", "claudeAgent"))

        # A legacy Sonnet lead cannot displace Opus on the Claude account.
        raw["lead"] = {"label": "Sonnet 5.5", "instanceId": "claudeAgent", "model": "claude-sonnet-5-5", "options": []}
        self.seat_models.write_text(json.dumps(raw), encoding="utf-8")
        r_opus = self.run_cli("--json", now="2026-12-25T07:05:00Z")
        self.assertEqual(r_opus.returncode, 0, r_opus.stderr)
        p_opus = json.loads(r_opus.stdout)["pick"]
        self.assertEqual((p_opus["item"]["key"], p_opus["model"]["model"]), ("AGENT-800", "claude-opus-5-6"))

        # Stale Claude (ageMinutes=110 at 06:58Z -> 127m old at 07:15Z) + reset Codex (07:00Z) -> Neon takes the hard job.
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "ok", "left": 40.0, "headroomPerHour": 0.90, "mayUsePerHour": 1.00, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 110},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 5},
            {"driver": "codex", "key": "kx", "kind": "weekly", "scope": "", "state": "ok", "left": 50.0, "headroomPerHour": 1.50, "mayUsePerHour": 1.50, "sessionLeft": 90.0, "resetsAt": "2026-12-25T07:00:00Z", "ageMinutes": 0},
        ])
        r_stale = self.run_cli("--json", now="2026-12-25T07:15:00Z")
        self.assertEqual(r_stale.returncode, 0, r_stale.stderr)
        d_stale = json.loads(r_stale.stdout)
        self.assertEqual(d_stale["pick"]["item"]["key"], "AGENT-800")
        self.assertEqual(d_stale["pick"]["model"]["name"], "neon")
        self.assertEqual([s["key"] for s in d_stale["skipped"]], [])

        # Both accounts are blocked. The watchdog still receives their readings.
        self._write_allowances("2026-12-25T07:00:00Z", [
            {"driver": "claudeAgent", "key": "kc", "kind": "weekly", "scope": "", "state": "low", "left": 10.0, "headroomPerHour": -0.50, "mayUsePerHour": 0.84, "sessionLeft": 80.0, "resetsAt": "2026-12-26T02:00:00Z", "ageMinutes": 2},
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "ok", "left": 54.4, "headroomPerHour": 0.74, "mayUsePerHour": 1.39, "sessionLeft": 8.0, "sessionResetsAt": "2026-12-25T07:20:00Z", "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        r_5h = self.run_cli("--json", now="2026-12-25T07:15:00Z")
        self.assertEqual(r_5h.returncode, 0, r_5h.stderr)
        d_5h = json.loads(r_5h.stdout)
        self.assertIsNone(d_5h["pick"])
        by_name = {m["name"]: m for m in d_5h["models"]}
        self.assertFalse(by_name["neon"]["eligible"])
        self.assertAlmostEqual(by_name["neon"]["headroomPerHour"], 0.74)
        self.assertAlmostEqual(by_name["opus"]["headroomPerHour"], -0.50)

        # After 5h reset at 07:20Z, Google becomes eligible and takes the first job.
        r = self.run_cli("--json", now="2026-12-25T07:25:00Z")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["pick"]["item"]["key"], "AGENT-800")
        self.assertEqual(data["pick"]["model"]["name"], "neon")
        self.assertEqual([s["key"] for s in data["skipped"]], [])

        # Expired full scan (>2h elapsed) holds every model.
        r_exp = self.run_cli("--json", now="2026-12-25T09:30:00Z")
        self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
        self.assertIsNone(json.loads(r_exp.stdout)["pick"])

    def test_fails_closed_when_sqlite_or_args_fail_and_logs_wait_reasons(self) -> None:
        self._add_thread("mcp:launch:existing", "antigravity", "2026-12-25T05:00:00Z")
        self.plane_file.write_text(json.dumps([
            {"key": "AGENT-900", "title": "Waiting", "priority": "medium", "target_date": None, "start_date": None, "labels": [], "created_at": "2026-12-24T01:00:00Z"},
        ]), encoding="utf-8")
        self._write_allowances("2026-12-25T06:58:00Z", [
            {"driver": "antigravity", "key": "kg", "kind": "weekly", "scope": "", "state": "low", "left": 54.4, "headroomPerHour": -0.74, "mayUsePerHour": 1.39, "sessionLeft": 50.0, "resetsAt": "2026-12-26T22:04:19Z", "ageMinutes": 2},
        ])
        r_wait = self.run_cli("--json")
        self.assertEqual(r_wait.returncode, 0, r_wait.stderr)
        self.assertIsNone(json.loads(r_wait.stdout)["pick"])

        bad_sqlite = _write_fake_bin(self.dir / "bad-sqlite", "echo 'database locked' >&2; exit 5")
        r_err = self.run_cli("--json", extra_env={"LEAD_NEXT_SQLITE_BIN": str(bad_sqlite), "LEAD_NEXT_ACTION_ID": "caller-corr-123"})
        self.assertEqual(r_err.returncode, 1)
        self.assertIn("database locked", r_err.stderr)

        r_usage = self.run_cli("--json", "--unknown-flag")
        self.assertEqual(r_usage.returncode, 2)

        rows = self._log_rows()
        self.assertEqual([r["outcome"] for r in rows], ["wait", "error", "usage-error"])
        self.assertTrue(rows[0]["wait_reasons"])
        self.assertEqual(rows[1]["action_id"], "caller-corr-123")
        self.assertEqual(len({r["action_id"] for r in rows}), 3)

    def test_check_launch_gate(self) -> None:
        assert self._binary is not None
        state = self.dir / "xdg-state"
        env = {**os.environ, "HOME": str(self.dir), "XDG_STATE_HOME": str(state)}

        def check(tool: str, args: dict) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(self._binary), "--check-launch", tool],
                input=json.dumps(args),
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )

        # Lead launch via t3_thread_launch is redirected to lead-next --start
        r = check("t3_thread_launch", {"message": "Seat: Lead — model\nBoard item: JOB-3"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lead-next --start JOB-3 BRIEF_FILE --rank N", r.stdout)

        # delegate_task with Seat: Lead is exempt
        r = check("delegate_task", {"task": "Seat: Lead — model\nBoard item: JOB-3"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

        # Player launches via delegate_task and create_threads are redirected to --player
        r = check("delegate_task", {"task": "Seat: Fresh player — model\nJOB-9"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lead-next --player JOB-9 BRIEF_FILE --rank N", r.stdout)

        r = check("create_threads", {"threads": [{"prompt": "Seat: Test player\nNo item key"}]})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("lead-next --player ITEM BRIEF_FILE --rank N", r.stdout)

        # Non-matching seats or seat lines not on line 1 pass
        for text in ("Seat: Reviewer\nJOB-1", "Help me now\nSeat: Lead\nJOB-1", "Seat: Leader\nJOB-1"):
            r = check("t3_thread_launch", {"message": text})
            self.assertEqual((r.returncode, r.stdout), (0, ""), text)

        # Manual allowance file bypasses the launch gate
        manual = state / "steward-checks/allowances/manual"
        manual.parent.mkdir(parents=True, exist_ok=True)
        manual.write_text("", encoding="utf-8")
        r = check("t3_thread_launch", {"message": "Seat: Lead — model\nJOB-3"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

        # Bad arg count exits 2
        bad = subprocess.run([str(self._binary), "--check-launch"], capture_output=True, text=True, timeout=15, env=env)
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
