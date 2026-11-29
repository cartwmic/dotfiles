"""publish.py against a fake page service: the page goes out once and the link is printed; a failure prints no link.

Run: python3 -m unittest discover -s tests/catching-up-the-owner -p 'test_publish.py'
"""
import support  # first: keeps the run out of the real logs
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer


class Service:
    def __init__(self, post_status=201, view_status=200):
        self.posts, self.post_status, self.view_status = [], post_status, view_status
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status, body):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                outer.posts.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.reply(outer.post_status, b'{"id": "page42"}')

            def do_GET(self):
                self.reply(outer.view_status if self.path == "/view/page42" else 404, b"<html></html>")

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PublishTest(unittest.TestCase):
    def publish(self, service, base=None):
        page = support.scratch_dir() / "page.md"
        page.write_text("## Needs you\n- Nothing\n")
        return support.run("publish.py", page, "--title", "Catch-up", "--base", base or service.base)

    def test_the_page_text_goes_out_once_with_only_kind_title_and_text_and_the_link_is_printed(self):
        service = Service()
        try:
            r = self.publish(service)
        finally:
            service.close()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), f"{service.base}/view/page42")
        self.assertEqual(service.posts, [("/api/artifacts", {"kind": "markdown", "title": "Catch-up", "content": "## Needs you\n- Nothing\n"})])

    def test_a_refusal_a_missing_page_or_no_service_is_reported_with_exit_1_and_no_link(self):
        for name, service in (("refused", Service(post_status=500)), ("page not there", Service(view_status=404))):
            with self.subTest(name):
                try:
                    r = self.publish(service)
                finally:
                    service.close()
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertIn("not published", r.stderr)
        gone = Service()
        gone.close()
        with self.subTest("unreachable"):
            r = self.publish(gone)
            self.assertEqual((r.returncode, r.stdout), (1, ""))
            self.assertIn("not published", r.stderr)


if __name__ == "__main__":
    unittest.main()
