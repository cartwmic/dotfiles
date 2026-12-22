"""One scratch home per journey. Only a completed manual run supplies evidence."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

import handoffs
from workflow_reads import workflow_reads

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
REQUIRED = set("""planRepeatFlagged planRepeatNew sourceErrors livenessSources livenessItems
    sourceStatus livenessFlagged waiverRefused waiverNew readbackFailures cardReadbackFailures
    cardNoticeFailures noticeCut""".split())


def now_ms():
    return time.time_ns() // 1_000_000


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    Path(path).write_text(json.dumps(value) + "\n")


def read_rows(path):
    with Path(path).open() as f:
        return [json.loads(line) for line in f if line.strip()]


def append_rows(path, rows):
    with Path(path).open("a") as f:
        for row in rows:
            print(json.dumps(row), file=f)


class Tick:
    def __init__(self, s, key, result):
        self.prefix = s.work / key
        self.rows = read_rows(self.file("rows"))
        scans = [r for r in self.rows if r.get("action") == "watchdog-scan"]
        assert len(scans) == 1, f"{key}: expected one scan, got {len(scans)}"
        self.scan = scans[0]
        assert self.scan["workflow"] == "watchdog-hourly"
        self.result = result
        self.saved = read_json(s.alerted) if s.alerted.exists() else {}
        self.texts = [Path(line.split()[0]).read_text() for line in self.file("sends").read_text().splitlines()]
        if s.strict:
            for fields in (self.scan, result):
                assert REQUIRED <= fields.keys(), f"{key}: missing {REQUIRED - fields.keys()}"
            for k, value in result.items():
                field = "agentCheckErrors" if k == "errorsLastHour" else k
                if field in self.scan and k not in {"details", "quietItems", "gates", "enabled"}:
                    assert self.scan[field] == value, f"{key}: scan disagrees on {field}"

    def file(self, suffix):
        return Path(f"{self.prefix}.{suffix}")

    def sent(self, kind, attempt=None):
        return [row for row in self.rows if row.get("action") == "watchdog-delivery"
                and row.get("kind") == kind and row.get("outcome") == "sent"
                and (attempt is None or row.get("attempt") == attempt)]

    def acked(self):
        assert self.file("ack.json").is_file(), "missing real acknowledgement"
        outcomes = [r.get("outcome") for r in self.rows if r.get("workflow") == "watchdog-hourly"]
        assert outcomes.count("alerted:ack") == 1 and "info-logged" not in outcomes, "wrong alert outcome"

    def no_card(self):
        """Stuck work goes to the Coordinator. Only a fault on main is a card for the owner."""
        outcomes = [r.get("outcome") for r in self.rows if r.get("workflow") == "watchdog-hourly"]
        assert not self.file("ack.json").exists() and outcomes.count("info-logged") == 1, "expected a log line, not a card"


class Scratch:
    def __init__(self, root, work, port, main, strict):
        self.work, self.port, self.main, self.strict = work, port, main, strict
        self.home = work / "home"
        self.base = self.home / ".t3"
        self.ops = self.home / ".local/state/agent-ops"
        self.stubs = work / "stubs"
        self.log = self.ops / "workflows.jsonl"
        self.alerted = self.ops / "watchdog-alerted.json"
        self.env_file = self.home / ".config/agent-harness/watchdog.env"
        self.triage_file = self.stubs / "triage-summary.json"
        self.triage_input = work / "triage-input.json"
        self.events = work / "events.log"
        self.send_log = work / "sends.log"
        self.read_log = work / "reads.log"
        self.fault = self.ops / "fault"
        self.binary = root / "runtime/t3"
        self.runs = []
        shutil.copytree(root / "template", self.home)
        scanner = self.base.parent / ".local/share/agent-harness/workflow_clients/watchdog-scan.ts"
        self.seam = "WATCHDOG_NOW" in (scanner if scanner.exists() else self.base / "workflows/stewards.ts").read_text()
        self.ops.mkdir(parents=True)
        self.stubs.mkdir()
        (work / "sends").mkdir()
        for path in (self.log, self.events, self.send_log, self.read_log):
            path.touch()
        for check in ("QUIET", "THREADS", "K8S", "CHURN"):
            self.switch(check, 0)
        self.stub("triage", '''#!/bin/sh
cat > "$SCRATCH_TRIAGE_INPUT" || exit 1
if [ -f "$SCRATCH_TRIAGE_FILE" ]; then exec cat "$SCRATCH_TRIAGE_FILE"; fi
echo '{"severity":"info","summary":"scratch stub triage","recommended_action":"ack"}'
''')
        self.stub("t3-shim", (HERE / "shim.py").read_text())
        env = dict(HOME=self.home, T3CODE_HOME=self.base, XDG_STATE_HOME=self.ops.parent,
                   XDG_CONFIG_HOME=self.home / ".config", TMPDIR=work,
                   PATH=str(self.binary.parent) + os.pathsep + os.environ["PATH"],
                   SCRATCH_EVENT_LOG=self.events, SCRATCH_REAL_T3=self.binary,
                   SCRATCH_MAIN_PUBLIC=main, SCRATCH_MAIN_FILE=self.ops / "main-thread-id",
                   SCRATCH_FAULT_FILE=self.fault, SCRATCH_CANNED_FILE=self.ops / "canned-threads.json",
                   SCRATCH_TRIAGE_INPUT=self.triage_input, SCRATCH_SEND_DIR=work / "sends",
                   SCRATCH_SEND_LOG=self.send_log, SCRATCH_READ_LOG=self.read_log,
                   SCRATCH_TRIAGE_FILE=self.triage_file, WATCHDOG_T3_BIN=self.stubs / "t3-shim",
                   ASK_OWNER_T3_BIN=self.stubs / "t3-shim", WATCHDOG_TRIAGE_BIN=self.stubs / "triage",
                   WATCHDOG_AGENT_CHECK_BIN="/nonexistent/agent-check", WATCHDOG_LEDGER_BIN=self.stubs / "ledger",
                   # The stand-in threads answer `thread show` only, so the watchdog must not find a database to read.
                   WATCHDOG_T3_DB="/nonexistent/statev2.sqlite",
                   WATCHDOG_T3_LIST_FILE=work / "workflows.json",
                   WATCHDOG_T3_PAUSED_LIST_FILE=work / "paused.json",
                   WATCHDOG_T3_ENV_LIST_FILE=work / "links.json",
                   WATCHDOG_OPEN_ITEMS_BIN="/nonexistent/open-items")
        if work.name == "ledger-exit":
            handoffs.install(self, env)
        os.environ.clear()
        os.environ.update({k: str(v) for k, v in env.items()})
        os.chdir(self.home)

    def stub(self, name, text):
        path = self.stubs / name
        path.write_text(text)
        path.chmod(0o700)

    def source(self, name, data):
        path = self.stubs / (name + ".json")
        write_json(path, data)
        self.stub(name, "#!/bin/sh\nexec cat " + shlex.quote(str(path)) + "\n")

    def switch(self, name, value):
        self.setting("STEWARD_WATCHDOG_" + name, value)

    def setting(self, name, value):
        lines = self.env_file.read_text().splitlines() if self.env_file.exists() else []
        lines = [line for line in lines if not line.startswith(name + "=")]
        if value is not None:
            lines.append(f"{name}={value}")
        self.env_file.write_text("\n".join(lines) + "\n")

    def cli(self, *args, raw=False):
        out = subprocess.run([self.binary, "workflow", args[0], "--base-dir", self.base, *args[1:],
                              *([] if raw else ["--json"])], capture_output=True, text=True, timeout=90)
        assert out.returncode == 0, f"workflow {args[0]} failed ({out.returncode})"
        return out.stdout.strip() if raw else json.loads(out.stdout)

    def seed_message(self, destination):
        # A real earlier message gives a fresh thread a known receipt boundary.
        marker = "scratch-prior-message"
        subprocess.run([self.stubs / "t3-shim", "thread", "send", destination, "-"],
                       input=marker, text=True, capture_output=True, timeout=60, check=True)
        return marker

    def cli_read(self, thread_id, n, *markers):
        if not markers:
            shown = subprocess.check_output([self.binary, "thread", "show", thread_id, "--messages", str(n),
                                             "--base-dir", self.base, "--json"], timeout=60)
            assert json.loads(shown)["messages"] == [], "recipient is not empty"
            return
        result = subprocess.check_output([sys.executable, "-I", HERE / "thread_read.py", self.binary,
                                          self.base, thread_id, str(n), "--expect", self.send_log, *markers],
                                         text=True, timeout=180)
        assert result.strip() == "ok", result.strip()

    @contextlib.contextmanager
    def server(self):
        log = self.work / "server.log"
        with log.open("wb") as output:
            srv = subprocess.Popen([self.binary, "serve", "--base-dir", self.base, "--no-browser",
                                    "--host", "127.0.0.1", "--port", str(self.port)],
                                   stdout=output, stderr=output, start_new_session=True)
        try:
            deadline = time.monotonic() + 90
            # safety-deadline: a CLI launched before readiness can take ownership of the server.
            while time.monotonic() < deadline:
                assert srv.poll() is None, "server exited before readiness"
                text = log.read_text(errors="replace").lower()
                if "listening" in text or f"127.0.0.1:{self.port}" in text:
                    break
                time.sleep(0.25)
            else:
                raise TimeoutError("scratch server failed to report readiness")
            # safety-deadline: the listener can precede project and workflow registration.
            while time.monotonic() < deadline:
                try:
                    self.cli("list")
                    break
                except (AssertionError, ValueError):
                    assert srv.poll() is None, "server exited before registration"
                    time.sleep(0.5)
            else:
                raise TimeoutError("workflow list unavailable")
            subprocess.run([sys.executable, "-I", HERE / "threads.py", self.binary, self.base,
                            str(self.port), self.ops], check=True, timeout=240)
            self.coord = (self.ops / "coordinator-thread-id").read_text().strip()
            self.main_real = (self.ops / "main-thread-id").read_text().strip()
            assert self.coord and self.main_real and self.coord != self.main_real
            # No links can change in this disposable home. Read the actual list once.
            links = subprocess.check_output([self.binary, "environment", "list", "--json"], timeout=60)
            assert json.loads(links) == [], "unexpected environment link"
            (self.work / "links.json").write_bytes(links)
            with workflow_reads(self.binary, self.base, self.port) as self.read:
                yield
            assert srv.poll() is None, "scratch server stopped early"
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(srv.pid, signal.SIGTERM)
            try:
                srv.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(srv.pid, signal.SIGKILL)
                srv.wait(timeout=10)
                raise

    def complete(self, key):
        # Capture the same workflow lists the CLI reads. Each home runs one
        # manual scan at a time, so there is no concurrent writer.
        runs = self.read("list")["runs"]
        write_json(self.work / "workflows.json", [r for r in runs if r["status"] != "skipped" or r["parentRunId"]])
        paused = self.read("list", status="paused")["runs"]
        if self.work.name == "ledger-exit":
            assert not paused
            paused.append(dict(runId="scratch-paused", workflow="constructed", status="paused", pauses=1))
            write_json(self.work / "questions.json", self.read("questions", kind="decision")["questions"])
        write_json(self.work / "paused.json", paused)
        started = self.cli("start", "--key", "driver-" + key, "--input", "{}", "watchdog-hourly")
        write_json(self.work / (key + ".start.out"), started)
        rid = started["run"]["runId"]
        assert isinstance(rid, str) and rid and rid not in self.runs, "invalid run identity"
        self.runs.append(rid)
        ack = None
        deadline = time.monotonic() + 150
        # safety-deadline: only this run completing can satisfy the wait.
        while time.monotonic() < deadline:
            shown = self.read("read", runId=rid)
            run = shown["run"]
            assert run["runId"] == rid, "different run returned"
            status = run["status"]
            if status == "completed":
                break
            assert status not in {"failed", "crashed", "cancelled", "stopped", "skipped"}, f"{key}: {status}"
            if not ack and status in {"waiting", "paused"}:
                qs = [q for q in self.read("questions")["questions"] if q["runId"] == rid]
                if qs:
                    question, = qs
                    assert question["name"] == "watchdog-alert", "unexpected question"
                    age = time.time() - dt.datetime.fromisoformat(question["askedAt"].replace("Z", "+00:00")).timestamp()
                    assert age <= 300, "late acknowledgement"
                    sig = "watchdog-alert-" + key
                    reply = self.cli("signal", "--run", rid, "--wait", "watchdog-alert", "--id", sig,
                                     '{"choice":"ack"}', raw=True).splitlines()[0]
                    assert reply in {"Delivered.", "Already delivered."}, "acknowledgement failed"
                    ack = dict(run=rid, signal_id=sig, reply=reply, seconds_from_ask=round(age, 1))
                    write_json(self.work / (key + ".question.json"), question)
                    write_json(self.work / (key + ".ack.json"), ack)
                    deadline = time.monotonic() + 300
                    continue
            time.sleep(0.5)
        else:
            raise TimeoutError(f"{key}: workflow did not settle")
        write_json(self.work / (key + ".run.json"), shown)
        def step(name):
            row, = [r for r in shown["steps"] if r.get("name") == name]
            assert row["status"] == "completed", f"{name} incomplete"
            return row
        if ack:
            step("handle-watchdog-choice")
            if self.strict:
                assert run["result"]["outcome"] == "alerted:ack", "wrong acknowledgement outcome"
        return step("scan-recent-logs")["result"]

    def tick(self, key, ms=None, *, fault="", deny=False):
        assert not self.fault.exists() and not (self.work / (key + ".rows")).exists(), "stale tick state"
        self.events.write_text("")
        if fault:
            self.fault.write_text(fault + "\n")
        self.setting("WATCHDOG_NOW", ms)
        paths = {"rows": self.log, "reads": self.read_log, "sends": self.send_log}
        offsets = {k: p.stat().st_size for k, p in paths.items()}
        write_json(self.work / (key + ".offsets.json"), offsets)
        try:
            with self.deny_read(key) if deny else contextlib.nullcontext():
                result = self.complete(key)
        finally:
            self.setting("WATCHDOG_NOW", None)
            self.fault.unlink(missing_ok=True)
        for suffix, path in paths.items():
            with path.open("rb") as f:
                f.seek(offsets[suffix])
                (self.work / f"{key}.{suffix}").write_bytes(f.read())
        shutil.copyfile(self.events, self.work / (key + ".events"))
        if self.alerted.exists():
            shutil.copyfile(self.alerted, self.work / (key + ".alerted.json"))
        write_json(self.work / (key + ".result.json"), result)
        tick = Tick(self, key, result)
        if tick.file("ack.json").exists():
            tick.acked()
        tick.file("status").write_text("completed\n")
        return tick

    @contextlib.contextmanager
    def deny_read(self, key):
        mode = self.log.stat().st_mode & 0o777
        record = dict(uid=os.geteuid(), mode_before="%o" % mode)
        try:
            self.log.chmod(0o200)
            record["mode_during"] = "%o" % (self.log.stat().st_mode & 0o777)
            try:
                with self.log.open("rb") as f:
                    f.read(1)
                raise AssertionError("log remained readable")
            except PermissionError as err:
                record["read_during"] = "refused: " + type(err).__name__
            yield
        finally:
            self.log.chmod(mode)
            record["mode_after"] = "%o" % (self.log.stat().st_mode & 0o777)
            record["restored"] = record["mode_after"] == record["mode_before"]
            write_json(self.work / (key + ".deny.json"), record)
            assert record["restored"], "log permissions changed"
