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


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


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
        self.state_home = self.dir / "state"
        self.data_home = self.dir / "data"
        self.log_path = self.state_home / "shx/share.log"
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
            "log = os.environ['FAKE_T3_LOG']\n"
            "prior = 0\n"
            "if os.path.exists(log):\n"
            "    prior = sum(1 for ln in open(log, encoding='utf-8') if ln.strip())\n"
            "with open(log, 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(rec) + '\\n')\n"
            "call_num = prior + 1\n"
            "fail_on = os.environ.get('FAKE_T3_FAIL_ON', '')\n"
            "if os.environ.get('FAKE_T3_FAIL') or (fail_on and str(call_num) == fail_on):\n"
            "    sys.stderr.write('simulated t3 failure secret-token-xyz\\n')\n"
            "    sys.exit(1)\n"
            "print(json.dumps({'threadId': 'thread-shared-001'}))\n",
            encoding="utf-8",
        )
        self.fake_t3.chmod(self.fake_t3.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        long_para = "Long document body sentence with real content for verification. " * 20
        long_html = (
            "<html><head><style>.x{display:block}</style></head><body>"
            "<h1>Long Council Report (UTF-8 / ISO-9001)</h1>"
            + "".join(f"<h2>Section {i}</h2><p>{long_para}</p>" for i in range(1, 60))
            + "<details><summary>Appendix</summary><p>Tail folded note.</p></details>"
            + "</body></html>"
        )
        big_b64 = "A" * 135000
        big_text_bytes = ("Large transcript line 0123456789abcdef\n" * 60000).encode("utf-8")
        self.big_text_str = big_text_bytes.decode("utf-8")
        self.indented_md = "    def indented_first_line():\n        return 42\n\nBody paragraph.\n"
        self.indented_txt = "  leading two spaces\n\tindented tab\n"
        self.server = _StubShartifacts(
            artifacts={
                "111111111111111111111111": {
                    "id": "111111111111111111111111",
                    "source": {"origin": "personal", "thread": "writer-thread-99"},
                    "revisions": [
                        {
                            "version": 1,
                            "title": "Easy Swap Plan",
                            "kind": "html",
                            "content": "<html><body><h1>Swap Plan V1</h1><p>Clean draft v1 only.</p></body></html>",
                            "files": {
                                "appendix.html": "<!doctype html><html><head><title>App</title><h1>Appendix Only</h1><p>Specific appendix words.</p></html>",
                                "config.json": "{\"url\": \"http://127.0.0.1:1/should-never-fetch\", \"setting\": 42}",
                                "exports/333333333333333333333333": "Exported subfile with ID-shaped name",
                            },
                        },
                        {
                            "version": 2,
                            "title": "Easy Swap Plan",
                            "kind": "html",
                            "content": (
                                "<!doctype html><html><head><style>p{color:blue}</style><script>initHead()</script>"
                                "<h1>Swap Plan</h1><p>Cost < 5 today — check <a href='https://example.test/p'>parts</a> and <a href='#costs'>See costs</a>.</p>"
                                "<table><tr><th>Item<th>Qty<tr><td>Cable<td><table><tr><td>InnerA<td>InnerB</table></table>"
                                "<details><summary>Visit 1</summary><ol><li>Label box</li><li>Plug in</li></ol></details>"
                                "<div hidden><p>Hidden detail</p></div>"
                                "<img src='/media/rack.png' alt='Front rack'>"
                                "<svg><title>Power graph</title></svg>"
                                "<script>console.log('hi')</script>"
                                "</html>"
                            ),
                        },
                    ],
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
                        "content": self.indented_md,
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
                            "url": "/media/notes.txt",
                            "name": "notes.txt",
                            "size": len(self.indented_txt.encode("utf-8")),
                            "mime_type": "text/plain",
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
                "666666666666666666666666": {
                    "id": "666666666666666666666666",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Inline PNG Report",
                        "kind": "html",
                        "content": (
                            f"<html><body><h1>Charts</h1>"
                            f"<a href='data:image/png;base64,{big_b64}'><img alt='Big chart' src='data:image/png;base64,{big_b64}'></a>"
                            + "".join(f"<img alt='Thumb {i}' src='/media/t{i}.png'>" for i in range(21))
                            + "<script>draw()</script><p>After image.</p></body></html>"
                        ),
                    }],
                },
                "777777777777777777777777": {
                    "id": "777777777777777777777777",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Big Transcript",
                        "kind": "file",
                        "content": json.dumps({
                            "url": "/media/example.db",
                            "name": "example.db",
                            "size": len(big_text_bytes),
                            "mime_type": "application/octet-stream",
                        }),
                    }],
                },
                "999999999999999999999999": {
                    "id": "999999999999999999999999",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Raw Binary Blob",
                        "kind": "file",
                        "content": json.dumps({
                            "url": "/media/blob.dat",
                            "name": "blob.dat",
                            "size": 16,
                            "mime_type": "application/octet-stream",
                        }),
                    }],
                },
                "aaaaaaaaaaaaaaaaaaaaaaaa": {
                    "id": "aaaaaaaaaaaaaaaaaaaaaaaa",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Invalid UTF8 Blob",
                        "kind": "file",
                        "content": json.dumps({
                            "url": "/media/badutf8.dat",
                            "name": "badutf8.dat",
                            "size": 4,
                            "mime_type": "application/octet-stream",
                        }),
                    }],
                },
                "bbbbbbbbbbbbbbbbbbbbbbbb": {
                    "id": "bbbbbbbbbbbbbbbbbbbbbbbb",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Markdown Ref Image Report",
                        "kind": "markdown",
                        "content": (
                            "    ![Indented](data:image/png;base64,KEEPIND)\n\n"
                            "``![Double](data:image/png;base64,KEEPDBL)``\n\n"
                            "See ![Plot][chart].\n\n"
                            f"[chart]: data:image/png;base64,{big_b64} \"Big Chart\"\n"
                        ),
                    }],
                },
                "888888888888888888888888": {
                    "id": "888888888888888888888888",
                    "source": None,
                    "revisions": [{
                        "version": 1,
                        "title": "Wide Unicode Doc",
                        "kind": "markdown",
                        "content": "漢" * 40000,
                    }],
                },
            },
            media={
                "/media/notes.txt": ("text/plain", self.indented_txt.encode("utf-8")),
                "/media/example.db": ("application/octet-stream", big_text_bytes),
                "/media/blob.dat": ("application/octet-stream", b"\x00\x01\x02binary-blob\x00"),
                "/media/badutf8.dat": ("application/octet-stream", b"\xff\xfe\xfd\xfc"),
            },
        )
        self.addCleanup(self.server.close)
        mcp_servers = self.data_home / "agent-harness/canonical/mcp/servers.json"
        mcp_servers.parent.mkdir(parents=True, exist_ok=True)
        mcp_servers.write_text(json.dumps({
            "mcpServers": {
                "shartifacts": {"type": "http", "url": f"{self.server.base}/mcp"},
            },
        }), encoding="utf-8")

    def _run(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
        unset_base: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(
            os.environ,
            XDG_STATE_HOME=str(self.state_home),
            XDG_DATA_HOME=str(self.data_home),
            SHX_SHARE_SEAT_MODELS=str(self.seat_models),
            SHX_SHARE_PROJECT="proj-main",
            T3_BIN=str(self.fake_t3),
            FAKE_T3_LOG=str(self.t3_record),
        )
        if unset_base:
            env.pop("SHARTIFACTS_URL", None)
        else:
            env["SHARTIFACTS_URL"] = self.server.base
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(self._binary), *args], capture_output=True, text=True, env=env, timeout=60)

    def _logs(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _t3_calls(self) -> list[dict]:
        if not self.t3_record.exists():
            return []
        return [json.loads(line) for line in self.t3_record.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_default_base_url_works_without_env_var(self) -> None:
        r = self._run("--print", "Easy Swap Checklist", unset_base=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.indented_md, r.stdout)
        self.assertIn(f"URL: {self.server.base}/view/333333333333333333333333?version=1", r.stdout)
        self.assertEqual(self._t3_calls(), [])

    def test_html_share_opens_folded_details_handles_html_edge_cases_and_keeps_log_private(self) -> None:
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
        self.assertIn("Cost < 5 today", msg)
        self.assertIn("[parts](https://example.test/p)", msg)
        self.assertIn("[See costs](#costs)", msg)
        self.assertIn("| Item | Qty |", msg)
        self.assertIn("Cable", msg)
        self.assertIn("InnerA", msg)
        self.assertIn("InnerB", msg)
        self.assertIn("### Visit 1", msg)
        self.assertIn("1. Label box", msg)
        self.assertIn("[Hidden section]", msg)
        self.assertIn("Hidden detail", msg)
        self.assertIn("[image omitted: Front rack (/media/rack.png)]", msg)
        self.assertIn("[svg omitted: Power graph]", msg)
        self.assertIn("2 script blocks omitted", msg)
        self.assertNotIn("color:blue", msg)
        self.assertNotIn("console.log", msg)
        self.assertNotIn("initHead", msg)
        self.assertTrue(msg.endswith("End of page: Easy Swap Plan (111111111111111111111111, version 2)."))

        raw_log = self.log_path.read_text(encoding="utf-8")
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["outcome"], "ok")
        self.assertEqual(logs[0]["action"], "share")
        self.assertEqual(logs[0]["page_id"], "111111111111111111111111")
        self.assertEqual(logs[0]["version"], 2)
        self.assertEqual(logs[0]["messages"], 1)
        self.assertEqual(logs[0]["thread_id"], "thread-shared-001")
        self.assertEqual(logs[0]["omissions_count"], 4)
        self.assertIn("image", logs[0]["omission_kinds"])
        self.assertIn("svg", logs[0]["omission_kinds"])
        self.assertIn("script", logs[0]["omission_kinds"])
        for leaked in ("Label box", "Front rack", "Power graph", "/media/rack.png", "Easy Swap Plan"):
            self.assertNotIn(leaked, raw_log)

    def test_versioned_urls_and_print_to_share_pin_inspected_version(self) -> None:
        r_v1 = self._run("--print", f"{self.server.base}/view/111111111111111111111111?version=1")
        self.assertEqual(r_v1.returncode, 0, r_v1.stderr)
        self.assertIn("Clean draft v1 only.", r_v1.stdout)
        self.assertNotIn("Label box", r_v1.stdout)
        url_line = next(ln for ln in r_v1.stdout.splitlines() if ln.startswith("URL: "))
        pinned_url = url_line.split("URL: ", 1)[1].strip()
        self.assertEqual(pinned_url, f"{self.server.base}/view/111111111111111111111111?version=1")

        self.server.artifacts["111111111111111111111111"]["revisions"].append({
            "version": 3,
            "title": "Easy Swap Plan",
            "kind": "html",
            "content": "<html><body><p>PRIVATE WORK SECRET ADDED LATER</p></body></html>",
        })
        r_send = self._run(pinned_url)
        self.assertEqual(r_send.returncode, 0, r_send.stderr)
        sent = self._t3_calls()[0]["stdin"]
        self.assertIn("Clean draft v1 only.", sent)
        self.assertNotIn("PRIVATE WORK SECRET", sent)

        r_prev = self._run("--print", f"{self.server.base}/preview/111111111111111111111111/1/")
        self.assertEqual(r_prev.returncode, 0, r_prev.stderr)
        self.assertIn("Clean draft v1 only.", r_prev.stdout)

        r_sub = self._run("--print", f"{self.server.base}/preview/111111111111111111111111/1/appendix.html")
        self.assertEqual(r_sub.returncode, 0, r_sub.stderr)
        self.assertIn("Specific appendix words.", r_sub.stdout)
        self.assertNotIn("Clean draft v1 only.", r_sub.stdout)
        self.assertIn(f"URL: {self.server.base}/preview/111111111111111111111111/1/appendix.html", r_sub.stdout)

        r_cfg = self._run("--print", f"{self.server.base}/preview/111111111111111111111111/1/config.json")
        self.assertEqual(r_cfg.returncode, 0, r_cfg.stderr)
        self.assertIn("should-never-fetch", r_cfg.stdout)

        r_idsub = self._run("--print", f"{self.server.base}/preview/111111111111111111111111/1/exports/333333333333333333333333")
        self.assertEqual(r_idsub.returncode, 0, r_idsub.stderr)
        self.assertIn("Exported subfile with ID-shaped name", r_idsub.stdout)
        self.assertNotIn("indented_first_line", r_idsub.stdout)
        self.assertIn(f"URL: {self.server.base}/preview/111111111111111111111111/1/exports/333333333333333333333333", r_idsub.stdout)

        r_dl = self._run("--print", f"{self.server.base}/preview/444444444444444444444444/1/download")
        self.assertEqual(r_dl.returncode, 0, r_dl.stderr)
        self.assertIn(self.indented_txt, r_dl.stdout)

        r_bad_sub = self._run(f"{self.server.base}/preview/111111111111111111111111/1/does-not-exist.html")
        self.assertEqual(r_bad_sub.returncode, 2)

        r_conflict = self._run(f"{self.server.base}/view/111111111111111111111111?version=1&version=2")
        self.assertEqual(r_conflict.returncode, 2)

        r_missing = self._run(f"{self.server.base}/view/111111111111111111111111?version=99")
        self.assertEqual(r_missing.returncode, 2)
        self.assertEqual(len(self._t3_calls()), 1)

    def test_ambiguous_title_refuses_without_sending_or_leaking_titles_to_log(self) -> None:
        r = self._run("Easy Swap")
        self.assertEqual(r.returncode, 2)
        self.assertIn("111111111111111111111111", r.stderr)
        self.assertIn("333333333333333333333333", r.stderr)
        self.assertEqual(self._t3_calls(), [])
        raw_log = self.log_path.read_text(encoding="utf-8")
        logs = self._logs()
        self.assertEqual(logs[0]["outcome"], "refused")
        for leaked in ("Easy Swap", "111111111111111111111111", "Checklist"):
            self.assertNotIn(leaked, raw_log)

    def test_inline_data_url_image_is_redacted_and_fits_one_message(self) -> None:
        r = self._run("666666666666666666666666")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("messages: 1", r.stdout)
        calls = self._t3_calls()
        self.assertEqual(len(calls), 1)
        msg = calls[0]["stdin"]
        self.assertLess(_utf16_len(msg), 5000)
        self.assertIn("[image omitted: Big chart (data:image/png)]", msg)
        self.assertIn("1 script block omitted", msg)
        self.assertIn("After image.", msg)
        self.assertNotIn("A" * 100, msg)

        self.t3_record.unlink()
        r_mdref = self._run("bbbbbbbbbbbbbbbbbbbbbbbb")
        self.assertEqual(r_mdref.returncode, 0, r_mdref.stderr)
        self.assertIn("messages: 1", r_mdref.stdout)
        md_msg = self._t3_calls()[0]["stdin"]
        self.assertLess(_utf16_len(md_msg), 2000)
        self.assertIn("    ![Indented](data:image/png;base64,KEEPIND)", md_msg)
        self.assertIn("``![Double](data:image/png;base64,KEEPDBL)``", md_msg)
        self.assertIn('[chart]: data:image/png "Big Chart"', md_msg)
        self.assertNotIn("A" * 100, md_msg)

    def test_long_page_and_unicode_use_utf16_limit_and_partial_split_failure_logs_thread(self) -> None:
        r_cjk = self._run("888888888888888888888888")
        self.assertEqual(r_cjk.returncode, 0, r_cjk.stderr)
        self.assertIn("messages: 1", r_cjk.stdout)
        cjk_msg = self._t3_calls()[0]["stdin"]
        self.assertLessEqual(_utf16_len(cjk_msg), 120000)
        self.assertIn("漢" * 100, cjk_msg)

        self.t3_record.unlink()
        r1 = self._run("222222222222222222222222")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("messages: 1", r1.stdout)
        calls = self._t3_calls()
        self.assertEqual(len(calls), 1)
        self.assertGreater(len(calls[0]["stdin"]), 70000)
        self.assertNotIn("Items:", calls[0]["stdin"])
        self.assertIn("Tail folded note.", calls[0]["stdin"])
        self.assertTrue(calls[0]["stdin"].endswith("End of page: Long Council Report (222222222222222222222222, version 1)."))

        self.t3_record.unlink()
        r2 = self._run("222222222222222222222222", extra_env={"SHX_SHARE_MAX_UNITS": "25000"})
        self.assertEqual(r2.returncode, 0, r2.stderr)
        split_calls = self._t3_calls()
        self.assertGreaterEqual(len(split_calls), 3)
        for c in split_calls:
            self.assertLessEqual(_utf16_len(c["stdin"]), 25000)
        self.assertEqual(split_calls[0]["argv"][:2], ["thread", "start"])
        self.assertEqual(split_calls[1]["argv"][:2], ["thread", "send"])
        self.assertIn("Do not acknowledge or summarize yet", split_calls[0]["stdin"])
        self.assertNotIn("Reply only 'OK'", split_calls[0]["stdin"])
        self.assertTrue(split_calls[-1]["stdin"].endswith("End of page: Long Council Report (222222222222222222222222, version 1)."))

        self.t3_record.unlink()
        r_partial = self._run(
            "222222222222222222222222",
            extra_env={"SHX_SHARE_MAX_UNITS": "25000", "FAKE_T3_FAIL_ON": "2"},
        )
        self.assertEqual(r_partial.returncode, 5)
        self.assertIn("thread-shared-001", r_partial.stderr)
        last_log = self._logs()[-1]
        self.assertEqual(last_log["outcome"], "error")
        self.assertEqual(last_log["thread_id"], "thread-shared-001")
        self.assertEqual(last_log["messages"], 1)
        self.assertNotIn("secret-token-xyz", self.log_path.read_text(encoding="utf-8"))

    def test_markdown_large_text_file_and_binary_file_preserve_whitespace_and_full_text(self) -> None:
        r_md = self._run("Easy Swap Checklist")
        self.assertEqual(r_md.returncode, 0, r_md.stderr)
        self.assertIn(self.indented_md, self._t3_calls()[-1]["stdin"])

        r_txt = self._run("444444444444444444444444")
        self.assertEqual(r_txt.returncode, 0, r_txt.stderr)
        self.assertIn(self.indented_txt, self._t3_calls()[-1]["stdin"])

        self.t3_record.unlink()
        r_big = self._run("777777777777777777777777")
        self.assertEqual(r_big.returncode, 0, r_big.stderr)
        big_calls = self._t3_calls()
        self.assertGreater(len(big_calls), 15)
        body_chunks = []
        for idx, c in enumerate(big_calls):
            self.assertLessEqual(_utf16_len(c["stdin"]), 120000)
            self.assertNotIn("[binary file omitted:", c["stdin"])
            _, part_body = c["stdin"].split("wait for the final part.\n\n", 1) if idx + 1 < len(big_calls) else c["stdin"].split("Do not summarize the page.\n\n", 1)
            if idx + 1 == len(big_calls):
                part_body = part_body.split("\n\nEnd of page:", 1)[0]
            body_chunks.append(part_body)
        self.assertEqual("".join(body_chunks), self.big_text_str)

        self.t3_record.unlink()
        r_bin = self._run("555555555555555555555555")
        self.assertEqual(r_bin.returncode, 0, r_bin.stderr)
        self.assertIn("[binary file omitted: archive.pdf (application/pdf, 8192 bytes)]", self._t3_calls()[0]["stdin"])

        self.t3_record.unlink()
        r_nul = self._run("999999999999999999999999")
        self.assertEqual(r_nul.returncode, 0, r_nul.stderr)
        self.assertIn("[binary file omitted: blob.dat (application/octet-stream, 16 bytes)]", self._t3_calls()[0]["stdin"])

        self.t3_record.unlink()
        r_badutf = self._run("aaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertEqual(r_badutf.returncode, 0, r_badutf.stderr)
        self.assertIn("[binary file omitted: badutf8.dat (application/octet-stream, 4 bytes)]", self._t3_calls()[0]["stdin"])

    def test_seeded_t3_failure_logs_safe_error_and_exits_five(self) -> None:
        r = self._run("333333333333333333333333", extra_env={"FAKE_T3_FAIL": "1"})
        self.assertEqual(r.returncode, 5)
        logs = self._logs()
        self.assertEqual(logs[0]["outcome"], "error")
        self.assertEqual(logs[0]["error"]["code"], "request_failed")
        self.assertNotIn("secret-token-xyz", self.log_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
