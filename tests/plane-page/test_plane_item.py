"""plane-item (dot_local/bin/executable_plane-item): move one Plane work item to another state through Plane's public REST API (v1).

Every test starts the real script as a child process against a local stand-in for Plane that checks the X-API-Key header, lists projects, states and
work items (paged with a cursor, as Plane pages) and takes the state PATCH. No network and no 1Password: the key comes from PLANE_API_KEY, and two tests
point the 1Password helper at a stub.

Run directly: python3 tests/plane-page/test_plane_item.py
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "dot_local/bin/executable_plane-item"
LOG_PROBE = ROOT / "dot_local/share/agent-harness/bin/executable_log-probe"
KEY = "plane_api_NOT_A_REAL_KEY"
PROJECT = "11111111-2222-3333-4444-555555555555"
GH_PROJECT = "99999999-8888-7777-6666-555555555555"
BASE = "/api/v1/workspaces/personal/projects/"
STATES = [{"id": "s-todo", "name": "Todo"}, {"id": "s-prog", "name": "In Progress"}, {"id": "s-done", "name": "Done"}]


def items(count, state="s-todo"):
    return [{"id": "item-%d" % n, "sequence_id": n, "name": "secret item title %d" % n, "state": state} for n in range(1, count + 1)]


class FakePlane(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self, method):
        state = self.server.state
        parsed = urllib.parse.urlparse(self.path)
        state["requests"].append((method, parsed.path))
        if self.headers.get("X-API-Key") != KEY:
            return self.reply(403, {"detail": "Given API token is not valid"})
        if parsed.path == BASE:
            return self.reply(200, {"results": [{"id": PROJECT, "identifier": "WORK", "name": "Work stream"}, {"id": "other", "identifier": "OTH", "name": "Other"},
                                                          {"id": GH_PROJECT, "identifier": "GH", "name": "GitHub"}]})
        if parsed.path == BASE + PROJECT + "/states/":
            return self.reply(200, {"results": STATES})
        for project, key in ((PROJECT, "items"), (GH_PROJECT, "gh_items")):
            if parsed.path == BASE + project + "/issues/" and method == "GET":
                query = urllib.parse.parse_qs(parsed.query)
                everyone, size = state[key], state["page_size"]
                start = int((query.get("cursor") or ["0"])[0])
                more = start + size < len(everyone)
                return self.reply(200, {"results": everyone[start:start + size], "next_cursor": str(start + size), "next_page_results": more})
        if parsed.path.startswith(BASE + PROJECT + "/issues/") and method == "PATCH":
            item_id = parsed.path[len(BASE + PROJECT + "/issues/"):].strip("/")
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            state["patches"].append((item_id, body))
            for item in state["items"]:
                if item["id"] == item_id:
                    item.update(body)
                    return self.reply(200, item)
        return self.reply(404, {"error": "no such route"})

    def do_GET(self):
        self.handle_any("GET")

    def do_PATCH(self):
        self.handle_any("PATCH")


class PlaneBase(unittest.TestCase):
    """The stand-in Plane, the temporary home and the helpers; the classes below hold the tests."""

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePlane)
        self.server.state = {"requests": [], "patches": [], "items": items(5), "gh_items": [], "page_size": 2}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.state = self.server.state

    def env(self, **extra):
        env = {"PATH": os.environ["PATH"], "PLANE_BASE_URL": "http://127.0.0.1:%d" % self.server.server_address[1], "PLANE_API_KEY": KEY,
               "PLANE_ITEM_LOG": str(self.log), "HOME": self.tmp.name}
        env.update(extra)
        return env

    def run_script(self, *args, **env):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=self.env(**env))

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class PlaneItemTests(PlaneBase):
    def test_transition_moves_the_item_found_on_a_later_page(self):
        r = self.run_script("transition", "WORK-5", "--state", "In Progress")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [("item-5", {"state": "s-prog"})])
        self.assertIn("moved", r.stdout)
        self.assertEqual(self.state["items"][4]["state"], "s-prog")
        self.assertEqual(self.state["items"][0]["state"], "s-todo", "no other item is touched")

    def test_project_and_state_names_ignore_case(self):
        r = self.run_script("transition", "work-1", "--state", "done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [("item-1", {"state": "s-done"})])

    def test_an_item_already_in_the_state_is_left_alone(self):
        self.state["items"][1]["state"] = "s-done"
        r = self.run_script("transition", "WORK-2", "--state", "Done")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.state["patches"], [])
        self.assertIn("unchanged", r.stdout)
        self.assertEqual(self.rows()[-1]["outcome"], "unchanged")

    def test_unknown_state_project_and_item_fail_and_say_what_exists(self):
        cases = (("WORK-1", "Blocked", "Todo, In Progress, Done"), ("NOPE-1", "Done", "WORK, OTH"), ("WORK-99", "Done", "no item with sequence number 99"))
        for item, state, expected in cases:
            with self.subTest(item=item, state=state):
                r = self.run_script("transition", item, "--state", state)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(expected, r.stderr)
        self.assertEqual(self.state["patches"], [])

    def test_a_refused_key_fails_and_the_key_and_titles_are_never_logged_or_printed(self):
        r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_API_KEY="wrong-key-value")
        self.assertEqual(r.returncode, 1)
        self.assertIn("403", r.stderr)
        row = self.rows()[-1]
        self.assertEqual((row["outcome"], row["error"]), ("failed", "GET /api/v1/workspaces/personal/projects/ answered 403"), "the log keeps the status, not what Plane sent")
        everything = r.stdout + r.stderr + self.log.read_text()
        self.assertNotIn("wrong-key-value", everything)
        self.assertNotIn("secret item title", everything)

    def test_an_unreachable_plane_fails_once_without_retrying(self):
        r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_BASE_URL="http://127.0.0.1:1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("could not be reached", r.stderr)

    def test_bad_arguments_exit_2_before_anything_is_sent(self):
        for args in (["transition", "WORK", "--state", "Done"], ["transition", "../x-1", "--state", "Done"], ["transition", "WORK-1", "--state", " "], ["transition", "WORK-1"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_script(*args).returncode, 2)
        self.assertEqual(self.state["requests"], [])

    def test_a_dot_or_empty_workspace_segment_is_refused_before_anything_is_sent(self):
        for slug in ("..", ".", ""):
            with self.subTest(slug=slug):
                r = self.run_script("transition", "WORK-1", "--state", "Done", PLANE_WORKSPACE_SLUG=slug)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("refusing", r.stderr)
        self.assertEqual(self.state["requests"], [])

    def test_key_is_read_from_1password_when_not_in_the_environment(self):
        helper = Path(self.tmp.name) / "op-helper"
        helper.write_text('#!/bin/sh\n[ "$1" = "op://developer/Plane API token/credential" ] || exit 9\nprintf "%s\\n" "' + KEY + '"\n')
        helper.chmod(0o755)
        env = {k: v for k, v in self.env().items() if k != "PLANE_API_KEY"}
        ok = subprocess.run([sys.executable, "-I", str(SCRIPT), "transition", "WORK-1", "--state", "Done"], capture_output=True, text=True, timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        helper.write_text("#!/bin/sh\nexit 1\n")
        bad = subprocess.run([sys.executable, "-I", str(SCRIPT), "transition", "WORK-2", "--state", "Done"], capture_output=True, text=True, timeout=60, env=dict(env, PLANE_ITEM_OP_HELPER=str(helper)))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("1Password", bad.stderr)

    def test_log_rows_name_the_action_and_outcome(self):
        self.run_script("transition", "WORK-3", "--state", "Done")
        self.run_script("transition", "WORK-3", "--state", "Nope")
        moved, failed = self.rows()
        self.assertEqual((moved["command"], moved["item"], moved["state"], moved["outcome"]), ("transition", "WORK-3", "Done", "moved"))
        self.assertEqual(failed["outcome"], "failed")
        self.assertTrue(all("duration_ms" in r and r["ts"].endswith("Z") and r["script"] == "plane-item" for r in (moved, failed)))

    def test_exists_is_a_read_that_passes_for_a_real_item_on_a_later_page(self):
        r = self.run_script("exists", "WORK-5")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "WORK-5 exists"), r.stdout + r.stderr)
        self.assertEqual([m for m, _ in self.state["requests"] if m != "GET"], [], "exists writes nothing")
        self.assertEqual(self.state["patches"], [])
        row = self.rows()[-1]
        self.assertEqual((row["command"], row["item"], row["outcome"], row["state"]), ("exists", "WORK-5", "exists", None))

    def test_exists_fails_closed_on_a_missing_item_project_key_and_an_unreachable_plane(self):
        cases = ((("exists", "WORK-99"), {}, "no item with sequence number 99"), (("exists", "NOPE-1"), {}, "WORK, OTH"),
                 (("exists", "WORK-1"), {"PLANE_API_KEY": "wrong-key-value"}, "403"),
                 (("exists", "WORK-1"), {"PLANE_BASE_URL": "http://127.0.0.1:1"}, "could not be reached"))
        for args, env, expected in cases:
            with self.subTest(args=args, env=sorted(env)):
                r = self.run_script(*args, **env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(expected, r.stderr)
                self.assertNotIn("WORK-99 exists", r.stdout)
                self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_exists_refuses_a_malformed_key_before_anything_is_sent(self):
        for key in ("WORK", "../x-1", "WORK-", "-5", "WORK-1x"):
            with self.subTest(key=key):
                self.state["requests"].clear()
                self.assertEqual(self.run_script("exists", key).returncode, 2)
                self.assertEqual(self.state["requests"], [])

    def test_the_record_survives_the_terminal_per_log_probe(self):
        env = {k: v for k, v in self.env().items() if k != "PLANE_ITEM_LOG"}
        done = subprocess.run([sys.executable, str(LOG_PROBE), "--expect", '"script": "plane-item".*"outcome": "moved"', "--env", "PLANE_BASE_URL=" + env["PLANE_BASE_URL"],
                               "--env", "PLANE_API_KEY=" + KEY, "--", sys.executable, "-I", str(SCRIPT), "transition", "WORK-4", "--state", "Done"],
                              capture_output=True, text=True, timeout=120, env=dict(env, XDG_STATE_HOME=str(Path(self.tmp.name) / "probe-state")))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("PASS", done.stdout)


def mirrored(seq, issue, source="github"):
    return {"id": "gh-item-%d" % seq, "sequence_id": seq, "name": "secret issue title %d" % seq, "external_source": source, "external_id": issue, "state": "s-todo"}


class ForIssue(PlaneBase):
    """`plane-item for-issue OWNER/REPO#N`: the key (GH-<number>) of the item plane-sync mirrored the GitHub issue into. A read."""

    def setUp(self):
        super().setUp()
        self.state["gh_items"] = [mirrored(401, "cartwmic/other#1361"), mirrored(402, "cartwmic/dotfiles#12"), mirrored(403, "cartwmic/dotfiles#1360"),
                                  mirrored(404, "cartwmic/dotfiles#13610"), mirrored(420, "cartwmic/dotfiles#1361"), mirrored(421, "cartwmic/dotfiles#1362")]

    def test_it_prints_the_key_of_the_item_that_mirrors_the_issue_found_on_a_later_page(self):
        r = self.run_script("for-issue", "cartwmic/dotfiles#1361")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "GH-420"), r.stdout + r.stderr)
        self.assertGreater(len([1 for m, path in self.state["requests"] if path.endswith(GH_PROJECT + "/issues/")]), 1, "the item sits on page 3: the listing is paged")

    def test_the_repo_and_the_number_both_have_to_match_and_the_repo_ignores_case(self):
        self.assertEqual(self.run_script("for-issue", "cartwmic/other#1361").stdout.strip(), "GH-401")
        self.assertEqual(self.run_script("for-issue", "cartwmic/dotfiles#13610").stdout.strip(), "GH-404")
        self.assertEqual(self.run_script("for-issue", "Cartwmic/Dotfiles#1361").stdout.strip(), "GH-420", "GitHub names are not case sensitive")

    def test_it_reads_only_and_never_prints_a_title(self):
        r = self.run_script("for-issue", "cartwmic/dotfiles#1361")
        self.assertEqual([m for m, _ in self.state["requests"] if m != "GET"], [])
        self.assertEqual(self.state["patches"], [])
        self.assertNotIn("secret issue title", r.stdout + r.stderr + self.log.read_text())

    def test_an_issue_no_item_mirrors_fails_and_says_which_issue_and_project(self):
        r = self.run_script("for-issue", "cartwmic/dotfiles#9")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("cartwmic/dotfiles#9", r.stderr)
        self.assertIn("GH", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_a_plane_that_says_no_or_cannot_be_reached_is_a_failure(self):
        for env, expected in (({"PLANE_API_KEY": "wrong-key-value"}, "403"), ({"PLANE_BASE_URL": "http://127.0.0.1:1"}, "could not be reached")):
            with self.subTest(env=sorted(env)):
                r = self.run_script("for-issue", "cartwmic/dotfiles#1361", **env)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(expected, r.stderr)
                self.assertEqual(r.stdout, "")

    def test_a_malformed_issue_is_exit_2_before_anything_is_sent(self):
        for ref in ("dotfiles#1361", "cartwmic/dotfiles", "cartwmic/dotfiles#x", "cartwmic/dotfiles#", "../x#1", "cartwmic/dotfiles#1361 extra", "#1361"):
            with self.subTest(ref=ref):
                self.assertEqual(self.run_script("for-issue", ref).returncode, 2)
        self.assertEqual(self.state["requests"], [])

    def test_every_run_writes_one_log_line_that_names_the_command_and_the_issue(self):
        self.run_script("for-issue", "cartwmic/dotfiles#1361")
        self.run_script("for-issue", "cartwmic/dotfiles#9")
        found, failed = self.rows()
        self.assertEqual((found["command"], found["item"], found["outcome"]), ("for-issue", "cartwmic/dotfiles#1361", "found"))
        self.assertEqual((failed["command"], failed["item"], failed["outcome"]), ("for-issue", "cartwmic/dotfiles#9", "failed"))
        self.assertTrue(all("duration_ms" in r and r["ts"].endswith("Z") and r["script"] == "plane-item" for r in (found, failed)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
