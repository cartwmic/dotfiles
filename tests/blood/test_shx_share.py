#!/usr/bin/env python3
"""blood/shx-share: end-to-end CLI tests against the compiled Blood `shx-share` binary."""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PKG_DIR = REPO / "blood/shx-share"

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


class _StubShartifacts:
    def __init__(self, artifacts: dict[str, dict], media: dict[str, tuple[str, bytes]] | None = None) -> None:
        self.artifacts = artifacts
        self.media = media or {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/api/artifacts":
                    summary = [
                        {
                            "id": aid,
                            "title": doc["revisions"][-1]["title"],
                            "kind": doc["revisions"][-1]["kind"],
                        }
                        for aid, doc in outer.artifacts.items()
                    ]
                    raw = json.dumps(summary).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path.startswith("/api/artifacts/"):
                    aid = path[len("/api/artifacts/"):]
                    doc = outer.artifacts.get(aid)
                    if doc is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    raw = json.dumps(doc).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path in outer.media:
                    ctype, data = outer.media[path]
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class ShxShareCli(unittest.TestCase):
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
        cls._build_dir = tempfile.TemporaryDirectory(prefix="shx-share-blood-test-")
        out = Path(cls._build_dir.name) / "shx-share"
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
        self.td = tempfile.TemporaryDirectory(prefix="shx-share-case-")
        self.dir = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        self.log_path = self.dir / "share.log"
        self.t3_record = self.dir / "t3-calls.jsonl"
        self.seat_models = self.dir / "seat-models.json"
        self.seat_models.write_text(json.dumps({
            "version": 1,
            "planner": {
                "instanceId": "test-provider",
                "model": "test-model",
                "options": [{"id": "effort", "value": "medium"}],
            },
        }), encoding="utf-8")
        self.fake_t3 = self.dir / "fake-t3"
        self.fake_t3.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "rec = {'argv': sys.argv[1:], 'stdin': sys.stdin.read()}\n"
            "with open(os.environ['FAKE_T3_LOG'], 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(rec) + '\\n')\n"
            "if os.environ.get('FAKE_T3_FAIL'):\n"
            "    sys.stderr.write('simulated t3 failure\\n')\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'threadId': 'thread-shared-001'}))\n",
            encoding="utf-8",
        )
        self.fake_t3.chmod(self.fake_t3.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        long_para = "Long document body sentence with real content for verification. " * 20
        long_html = (
            "<html><head><style>.x{display:block}</style></head><body>"
            "<h1>Long Council Report (ITEM-42)</h1>"
            + "".join(f"<h2>Section {i}</h2><p>{long_para}</p>" for i in range(1, 60))
            + "<details><summary>Appendix</summary><p>Tail folded note.</p></details>"
            + "</body></html>"
        )
        self.server = _StubShartifacts(
            artifacts={
                "111111111111111111111111": {
                    "id": "111111111111111111111111",
                    "source": {"origin": "personal", "thread": "writer-thread-99"},
                    "revisions": [{
                        "version": 2,
                        "title": "Easy Swap Plan",
                        "kind": "html",
                        "content": (
                            "<html><head><style>p{color:blue}</style></head><body>"
                            "<h1>Swap Plan</h1><p>Check <a href='https://example.test/p'>parts</a>.</p>"
                            "<table><tr><th>Item</th><th>Qty</th></tr><tr><td>Cable</td><td>5</td></tr></table>"
                            "<details><summary>Visit 1</summary><ol><li>Label box</li><li>Plug in</li></ol></details>"
                            "<div hidden><p>Hidden detail</p></div>"
                            "<img src='/media/rack.png' alt='Front rack'>"
                            "<svg><title>Power graph</title></svg>"
                            "<script>console.log('hi')</script>"
                            "</body></html>"
                        ),
                    }],
                },
                "222222222222222222222222": {
                    "id": "222222222222222222222222",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Long Council Report",
                        "kind": "html",
                        "content": long_html,
                    }],
                },
                "333333333333333333333333": {
                    "id": "333333333333333333333333",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Easy Swap Checklist",
                        "kind": "markdown",
                        "content": "# Checklist\n\n- Step one\n- ![Photo](/media/p.jpg)\n",
                    }],
                },
                "444444444444444444444444": {
                    "id": "444444444444444444444444",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Notes File",
                        "kind": "file",
                        "content": json.dumps({
                            "url": "/media/notes.md",
                            "name": "notes.md",
                            "size": 24,
                            "mime_type": "text/markdown",
                        }),
                    }],
                },
                "555555555555555555555555": {
                    "id": "555555555555555555555555",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Binary Archive",
                        "kind": "file",
                        "content": json.dumps({
                            "url": "/media/archive.pdf",
                            "name": "archive.pdf",
                            "size": 8192,
                            "mime_type": "application/pdf",
                        }),
                    }],
                },
            },
            media={
                "/media/notes.md": ("text/markdown", b"# Notes\nFull text file.\n"),
            },
        )
        self.addCleanup(self.server.close)

    def _run(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            SHARTIFACTS_URL=self.server.base,
            SHX_SHARE_LOG=str(self.log_path),
            SHX_SHARE_SEAT_MODELS=str(self.seat_models),
            SHX_SHARE_PROJECT="proj-main",
            T3_BIN=str(self.fake_t3),
            FAKE_T3_LOG=str(self.t3_record),
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, env=env, timeout=30)

    def _logs(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _t3_calls(self) -> list[dict]:
        if not self.t3_record.exists():
            return []
        return [json.loads(line) for line in self.t3_record.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_html_share_opens_folded_details_lists_omissions_and_logs(self) -> None:
        r = self._run(f"{self.server.base}/view/111111111111111111111111")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("thread_id: thread-shared-001", r.stdout)
        self.assertIn("messages: 1", r.stdout)

        calls = self._t3_calls()
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertEqual(argv[:2], ["thread", "start"])
        self.assertIn("test-provider", argv)
        self.assertIn("test-model", argv)
        self.assertIn("effort=medium", argv)

        msg = calls[0]["stdin"]
        self.assertIn("Writing chat: writer-thread-99", msg)
        self.assertIn("Do not summarize the page.", msg)
        self.assertIn("### Visit 1", msg)
        self.assertIn("1. Label box", msg)
        self.assertIn("[parts](https://example.test/p)", msg)
        self.assertIn("| Cable | 5 |", msg)
        self.assertIn("[Hidden section]", msg)
        self.assertIn("Hidden detail", msg)
        self.assertIn("[image omitted: Front rack (/media/rack.png)]", msg)
        self.assertIn("[svg omitted: Power graph]", msg)
        self.assertNotIn("color:blue", msg)
        self.assertNotIn("console.log", msg)
        self.assertTrue(msg.endswith("End of page: Easy Swap Plan (111111111111111111111111, version 2)."))

        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["outcome"], "ok")
        self.assertEqual(logs[0]["action"], "share")
        self.assertEqual(logs[0]["page_id"], "111111111111111111111111")
        self.assertEqual(logs[0]["version"], 2)
        self.assertEqual(logs[0]["messages"], 1)
        self.assertEqual(logs[0]["thread_id"], "thread-shared-001")
        self.assertNotIn("Label box", self.log_path.read_text(encoding="utf-8"))

    def test_ambiguous_title_refuses_without_sending(self) -> None:
        r = self._run("Easy Swap")
        self.assertEqual(r.returncode, 2)
        self.assertIn("111111111111111111111111", r.stderr)
        self.assertIn("333333333333333333333333", r.stderr)
        self.assertEqual(self._t3_calls(), [])
        logs = self._logs()
        self.assertEqual(logs[0]["outcome"], "refused")

    def test_long_page_goes_in_one_message_and_splits_only_above_limit(self) -> None:
        r1 = self._run("222222222222222222222222")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("messages: 1", r1.stdout)
        calls = self._t3_calls()
        self.assertEqual(len(calls), 1)
        self.assertGreater(len(calls[0]["stdin"]), 70000)
        self.assertIn("Items: ITEM-42", calls[0]["stdin"])
        self.assertIn("Tail folded note.", calls[0]["stdin"])
        self.assertTrue(calls[0]["stdin"].endswith("End of page: Long Council Report (222222222222222222222222, version 1)."))

        self.t3_record.unlink()
        r2 = self._run("222222222222222222222222", extra_env={"SHX_SHARE_MAX_BYTES": "25000"})
        self.assertEqual(r2.returncode, 0, r2.stderr)
        split_calls = self._t3_calls()
        self.assertGreaterEqual(len(split_calls), 3)
        self.assertEqual(split_calls[0]["argv"][:2], ["thread", "start"])
        self.assertEqual(split_calls[1]["argv"][:2], ["thread", "send"])
        self.assertIn("Part 1 of", split_calls[0]["stdin"])
        self.assertTrue(split_calls[-1]["stdin"].endswith("End of page: Long Council Report (222222222222222222222222, version 1)."))

    def test_markdown_text_file_and_binary_file_print_without_sending(self) -> None:
        r_md = self._run("--print", "Easy Swap Checklist")
        self.assertEqual(r_md.returncode, 0, r_md.stderr)
        self.assertIn("# Checklist", r_md.stdout)
        self.assertIn("Photo (/media/p.jpg)", r_md.stdout)
        self.assertEqual(self._t3_calls(), [])

        r_txt = self._run("--print", "444444444444444444444444")
        self.assertEqual(r_txt.returncode, 0, r_txt.stderr)
        self.assertIn("Full text file.", r_txt.stdout)

        r_bin = self._run("--print", "555555555555555555555555")
        self.assertEqual(r_bin.returncode, 0, r_bin.stderr)
        self.assertIn("[binary file omitted: archive.pdf (application/pdf, 8192 bytes)]", r_bin.stdout)
        self.assertEqual(self._t3_calls(), [])

    def test_seeded_t3_failure_logs_error_and_exits_five(self) -> None:
        r = self._run("333333333333333333333333", extra_env={"FAKE_T3_FAIL": "1"})
        self.assertEqual(r.returncode, 5)
        logs = self._logs()
        self.assertEqual(logs[0]["outcome"], "error")
        self.assertEqual(logs[0]["error"]["code"], "request_failed")


if __name__ == "__main__":
    unittest.main()
