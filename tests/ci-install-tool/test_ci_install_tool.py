"""scripts/ci-install-tool.sh: a pinned, retried, checksum-checked download of one tool from a release (a local server stands in for GitHub)."""
import hashlib
import http.server
import io
import os
import platform
import subprocess
import tarfile
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci-install-tool.sh"
REAL_PINS = ROOT / "scripts" / "ci-tool-pins.txt"
FILE = "faketool_1.0_any.tar.gz"
PATH_IN_URL = f"/example/faketool/releases/download/v1.0/{FILE}"


def archive():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        data = b"#!/bin/sh\necho faketool 1.0\n"
        info = tarfile.TarInfo("bin/faketool")
        info.size = len(data)
        info.mode = 0o755
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def zip_archive():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("faketool-1.0/faketool", "#!/bin/sh\necho faketool 1.0\n")
    return buf.getvalue()


def host_platform():
    os_name = {"Linux": "linux", "Darwin": "darwin"}[platform.system()]
    cpu = {"x86_64": "amd64", "AMD64": "amd64", "arm64": "arm64", "aarch64": "arm64"}[platform.machine()]
    return f"{os_name}-{cpu}"


class Server:
    """Answers `failures` times with HTTP 503, then serves the archive. `hits` counts the requests."""

    def __init__(self, body, failures, path=PATH_IN_URL):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                if outer.hits <= failures or self.path != path:
                    self.send_response(503)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class CiInstallToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.body = archive()
        self.sha = hashlib.sha256(self.body).hexdigest()
        self.bin = self.tmp / "bin"

    def pins(self, sha=None):
        path = self.tmp / "pins.txt"
        path.write_text(f"faketool v1.0 {host_platform()} example/faketool {FILE} {sha or self.sha} bin/faketool\n")
        return path

    def run_script(self, base_url, pins, tool="faketool"):
        env = dict(os.environ, CI_TOOL_BASE_URL=base_url, CI_TOOL_PINS=str(pins), CI_TOOL_RETRY_DELAY="1", TMPDIR=str(self.tmp))
        return subprocess.run(["sh", str(SCRIPT), tool, str(self.bin)], env=env, capture_output=True, text=True, timeout=120)

    def test_verified_tool_cannot_be_staged(self):
        server = Server(self.body, failures=0)
        self.addCleanup(server.close)
        self.bin.write_text("occupied")
        result = self.run_script(server.url, self.pins())
        self.assertEqual(result.returncode, os.EX_NOPERM, result.stderr)
        self.assertIn(str(self.bin), result.stderr)
        self.assertEqual(self.bin.read_text(), "occupied")

    def test_backup_rechecks_cached_archive_without_a_release_server(self):
        server = Server(self.body, failures=0)
        cache = self.tmp / "downloads"
        env = dict(os.environ, CI_TOOL_BASE_URL=server.url, CI_TOOL_PINS=str(self.pins()),
                   CI_TOOL_CACHE=str(cache), CI_TOOL_RETRY_DELAY="0", TMPDIR=str(self.tmp))
        def install():
            return subprocess.run(["sh", str(SCRIPT), "faketool", str(self.bin)], env=env,
                                  capture_output=True, text=True, timeout=20)
        try:
            first = install()
            self.assertEqual(first.returncode, 0, first.stderr)
        finally:
            server.close()
        (self.bin / "faketool").unlink()
        env["CI_TOOL_BASE_URL"] = self.tmp.as_uri()
        again = install()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(subprocess.check_output([self.bin / "faketool"], text=True), "faketool 1.0\n")
        (cache / self.sha).write_bytes(b"damaged")
        self.assertNotEqual(install().returncode, 0)

    def test_installs_the_checked_file(self):
        server = Server(self.body, failures=0)
        self.addCleanup(server.close)
        r = self.run_script(server.url, self.pins())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(subprocess.run([str(self.bin / "faketool")], capture_output=True, text=True).stdout, "faketool 1.0\n")

    def test_a_zip_file_is_unpacked_the_same_way(self):
        """bun's release file is a .zip with its program one folder down."""
        body = zip_archive()
        file = "faketool_1.0_any.zip"
        pins = self.tmp / "pins.txt"
        pins.write_text(f"faketool v1.0 {host_platform()} example/faketool {file} {hashlib.sha256(body).hexdigest()} faketool-1.0/faketool\n")

        server = Server(body, failures=0, path=f"/example/faketool/releases/download/v1.0/{file}")
        self.addCleanup(server.close)
        r = self.run_script(server.url, pins)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(subprocess.run([str(self.bin / "faketool")], capture_output=True, text=True).stdout, "faketool 1.0\n")

    def test_a_plus_member_unpacks_the_whole_folder_and_links_the_program(self):
        """PowerShell is a folder: pwsh needs the libraries beside it, so the pin says +pwsh and every file is kept."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            for name, data in (("faketool", b"#!/bin/sh\ncat \"$(dirname \"$(readlink -f \"$0\")\")/lib.txt\"\n"), ("lib.txt", b"library 1.0\n")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                t.addfile(info, io.BytesIO(data))
        body = buf.getvalue()
        pins = self.tmp / "pins.txt"
        pins.write_text(f"faketool v1.0 {host_platform()} example/faketool {FILE} {hashlib.sha256(body).hexdigest()} +faketool\n")
        server = Server(body, failures=0)
        self.addCleanup(server.close)
        r = self.run_script(server.url, pins)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.bin / "faketool").is_symlink())
        self.assertEqual(subprocess.run([str(self.bin / "faketool")], capture_output=True, text=True).stdout, "library 1.0\n")
        # Second run at the same pin skips downloading (idempotent via .pin).
        r_again = self.run_script(server.url, pins)
        self.assertEqual(r_again.returncode, 0, r_again.stderr)
        self.assertEqual(server.hits, 1)
        self.assertIn("already installed", r_again.stdout)

    def test_plus_member_upgrade_drops_stale_files_and_failure_preserves_old_install(self):
        def make_folder(files):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as t:
                for name, data in files:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    info.mode = 0o755
                    t.addfile(info, io.BytesIO(data))
            return buf.getvalue()

        v1 = make_folder((("faketool", b"#!/bin/sh\necho v1\n"), ("stale.txt", b"old\n")))
        v2 = make_folder((("faketool", b"#!/bin/sh\necho v2\n"),))
        s1 = Server(v1, failures=0, path="/example/faketool/releases/download/v1.0/" + FILE)
        self.addCleanup(s1.close)
        p1 = self.tmp / "pins1.txt"
        sha1 = hashlib.sha256(v1).hexdigest()
        p1.write_text(f"faketool v1.0 {host_platform()} example/faketool {FILE} {sha1} +faketool\n")
        self.assertEqual(self.run_script(s1.url, p1).returncode, 0)
        v1_dir = self.bin / f"faketool.d.v1.0-{sha1[:12]}"
        self.assertTrue((v1_dir / "stale.txt").exists())

        # Failed checksum on v2 preserves v1 completely.
        s2 = Server(v2, failures=0, path="/example/faketool/releases/download/v2.0/" + FILE)
        self.addCleanup(s2.close)
        p2_bad = self.tmp / "pins2_bad.txt"
        p2_bad.write_text(f"faketool v2.0 {host_platform()} example/faketool {FILE} {'0' * 64} +faketool\n")
        self.assertEqual(self.run_script(s2.url, p2_bad).returncode, 1)
        self.assertEqual(subprocess.run([str(self.bin / "faketool")], capture_output=True, text=True).stdout, "v1\n")

        # An unrelated folder without .pin is never pruned.
        backup = self.bin / "faketool.d.backup"
        backup.mkdir()
        (backup / "keep.txt").write_text("keep\n")

        # Valid v2 swaps the symlink atomically to a new versioned folder and prunes v1's folder.
        p2 = self.tmp / "pins2.txt"
        sha2 = hashlib.sha256(v2).hexdigest()
        p2.write_text(f"faketool v2.0 {host_platform()} example/faketool {FILE} {sha2} +faketool\n")
        self.assertEqual(self.run_script(s2.url, p2).returncode, 0)
        self.assertEqual(subprocess.run([str(self.bin / "faketool")], capture_output=True, text=True).stdout, "v2\n")
        self.assertFalse(v1_dir.exists())
        self.assertTrue((backup / "keep.txt").exists())
        v2_dir = self.bin / f"faketool.d.v2.0-{sha2[:12]}"
        self.assertTrue(v2_dir.is_dir())
        self.assertFalse((v2_dir / "stale.txt").exists())

    def test_one_error_answer_is_retried_and_the_install_passes(self):
        server = Server(self.body, failures=1)
        self.addCleanup(server.close)
        r = self.run_script(server.url, self.pins())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(server.hits, 2)

    def test_an_error_every_time_fails_with_a_message_that_names_the_download(self):
        server = Server(self.body, failures=1000)
        self.addCleanup(server.close)
        r = self.run_script(server.url, self.pins())
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"ci-install-tool: download failed: {FILE} from {server.url}{PATH_IN_URL}", r.stderr)
        self.assertFalse((self.bin / "faketool").exists())

    def test_a_wrong_checksum_is_refused_and_nothing_is_installed(self):
        server = Server(self.body, failures=0)
        self.addCleanup(server.close)
        r = self.run_script(server.url, self.pins(sha="0" * 64))
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"checksum mismatch for {FILE}", r.stderr)
        self.assertFalse((self.bin / "faketool").exists())

    def test_a_tool_with_no_pin_for_this_platform_fails_plainly(self):
        r = self.run_script("http://127.0.0.1:9", self.pins(), tool="othertool")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no pin for othertool", r.stderr)

    def test_every_pin_in_the_real_file_is_one_line_of_seven_fields_with_a_sha256(self):
        rows = [l.split() for l in REAL_PINS.read_text().splitlines() if l.strip() and not l.startswith("#")]
        self.assertGreaterEqual(len(rows), 4)
        for row in rows:
            with self.subTest(row=row):
                self.assertEqual(len(row), 7)
                self.assertRegex(row[5], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
