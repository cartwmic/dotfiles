"""Tests for board-page: pure core unit tests + real JS execution + real-caller HTTP journeys."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "dot_local/bin/executable_board-page"
PLANE_SYNC_LIB = ROOT / "dot_local/share/plane-sync"
MAIN_SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/main-inbox/SKILL.md"
CHEZMOIIGNORE = ROOT / ".chezmoiignore"


def load_board_page():
    loader = importlib.machinery.SourceFileLoader("board_page_mod", str(BIN))
    spec = importlib.util.spec_from_loader("board_page_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


BP = load_board_page()


def run_page_js(html_doc, actions_js, initial_storage=None):
    """Execute the rendered page's actual inline <script> inside Node with a minimal DOM and window.storage."""
    data_m = re.search(r'<script id="d" type="application/json">(.*?)</script>', html_doc, re.S)
    code_m = re.search(r'<script>\s*(.*?)\s*</script>\s*</body>', html_doc, re.S)
    assert data_m and code_m, "missing embedded JSON or inline script"
    harness = r"""
const vm = require("node:vm");
const dataText = process.env.PAGE_DATA;
const scriptCode = process.env.PAGE_CODE;
const actionsCode = process.env.PAGE_ACTIONS;
const store = JSON.parse(process.env.PAGE_STORE || "{}");

class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), attrs: {}, dataset: {}, children: [], className: "", id: "", type: "", value: "", href: "", target: "", rel: "", _text: "", onclick: null, onchange: null });
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this.children.length ? this.children.map(c => typeof c === "string" ? c : c.textContent).join("") : this._text; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  append(...kids) { this.children.push(...kids); }
  replaceChildren(...kids) { this.children = []; this._text = ""; this.append(...kids); }
  querySelectorAll(sel) {
    const out = [], want = sel.toUpperCase();
    const walk = (n) => { for (const c of n.children || []) if (typeof c === "object") { if (c.tagName === want) out.push(c); walk(c); } };
    walk(this);
    return out;
  }
}

const byId = {};
for (const id of ["d", "warnings", "tabs", "list", "count", "state", "send", "groupBy", "sortBy"]) {
  byId[id] = new El(id === "groupBy" || id === "sortBy" ? "select" : id === "send" ? "button" : "div");
  byId[id].id = id;
}
byId.d.textContent = dataText;
const storageCalls = [];
const sandbox = {
  document: {
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => new El(tag),
  },
  window: {
    storage: {
      async get(key, shared) { return key in store ? { key, value: store[key], shared } : null; },
      async set(key, value, shared) { store[key] = value; storageCalls.push({ key, value: JSON.parse(value), shared }); },
    },
  },
  Date, JSON, Map, Object, Array, String, Number, Boolean, RegExp, Promise, setImmediate, console,
};
(async () => {
  vm.runInNewContext(scriptCode, sandbox);
  await new Promise(r => setImmediate(r));
  const result = await vm.runInNewContext("(async () => { " + actionsCode + " })()", { ...sandbox, byId, store, storageCalls });
  process.stdout.write(JSON.stringify({ result, store, storageCalls }));
})().catch(err => { console.error(err.stack || String(err)); process.exit(1); });
"""
    env = {
        **os.environ,
        "PAGE_DATA": data_m.group(1),
        "PAGE_CODE": code_m.group(1),
        "PAGE_ACTIONS": actions_js,
        "PAGE_STORE": json.dumps(initial_storage or {}),
    }
    done = subprocess.run(["node", "-e", harness], env=env, capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        raise AssertionError("page JS failed: " + (done.stderr or done.stdout))
    return json.loads(done.stdout)


class PureCoreTests(unittest.TestCase):
    def test_pure_summarize_extracts_finished_when_and_new_for_you(self):
        agent_item = {
            "tracker": "plane",
            "body": "Context paragraph.\n\nFinished when (widened): The owner has one fresh phone page across every tracker.\n",
        }
        self.assertEqual(
            BP.summarize_item(agent_item, private=False),
            "The owner has one fresh phone page across every tracker.",
        )
        pr_item = {
            "tracker": "github-pr",
            "is_pr": True,
            "repo": "owner/repo",
            "body": "Plane: AGENT-426\nNew for you: Asking Main to show the board returns a fresh phone page.\nBuilder: model",
        }
        self.assertEqual(
            BP.summarize_item(pr_item, private=False),
            "Asking Main to show the board returns a fresh phone page.",
        )
        tt_item = {
            "tracker": "plane-tt",
            "project": "TT",
            "list": "Personal",
            "due": "2026-10-14T00:00:00Z",
            "repeat": True,
            "has_reminder": True,
            "filed": False,
            "body": "secret private notes that must not appear",
        }
        summary = BP.summarize_item(tt_item, private=True)
        self.assertEqual(summary, "TickTick \u00b7 Personal \u00b7 due 2026-10-14 \u00b7 repeats \u00b7 reminder")
        self.assertNotIn("secret private notes", summary)

    def test_pure_dedupe_merges_live_titles_and_hides_closed_mirrors(self):
        plane = [
            {"project": "AGENT", "uuid": "u1", "sequence_id": 10, "title": "Fix backups", "body": "Finished when: Backups restore cleanly.", "state": "Backlog", "group": "backlog", "priority": "high", "updated": "2026-12-24T10:00Z", "external_source": "", "external_id": "", "labels": [], "url": "https://plane.example/u1"},
            {"project": "GH", "uuid": "u2", "sequence_id": 20, "title": "Old GH title", "body": "", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T09:00Z", "external_source": "github", "external_id": "owner/app#5", "labels": ["src:github"], "url": "https://plane.example/u2"},
            {"project": "TT", "uuid": "u3", "sequence_id": 3, "title": "Old TT title", "body": "private note", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-20T09:00Z", "external_source": "ticktick", "external_id": "tt-abc", "labels": ["src:ticktick", "list:Personal"], "url": "https://plane.example/u3"},
        ]
        closed_mirrors = {("github", "owner/app#88"), ("ticktick", "tt-dropped")}
        ticktick = [
            {"id": "tt-abc", "title": "Renamed live TT title", "list": "Personal", "due": "2026-09-05T00:00Z", "repeat": True, "has_reminder": False, "labels": [], "updated": "2026-12-20T09:00Z", "url": "https://ticktick.com/webapp/#p/p1/tasks/tt-abc"},
            {"id": "tt-dropped", "title": "Already dropped in Plane", "list": "Personal", "due": None, "repeat": False, "has_reminder": False, "labels": [], "updated": "2026-12-20T09:00Z", "url": ""},
            {"id": "tt-new", "title": "Buy batteries", "list": "Inbox", "due": None, "repeat": False, "has_reminder": False, "labels": [], "updated": "2026-12-24T12:00Z", "url": "https://ticktick.com/webapp/#p/inbox/tasks/tt-new"},
        ]
        gh_issues = [
            {"external_id": "owner/app#5", "repo": "owner/app", "title": "Renamed live GH title", "body": "Makes startup twice as fast.", "url": "https://github.com/owner/app/issues/5", "labels": [], "updated": "2026-12-24T11:00Z"},
            {"external_id": "owner/app#88", "repo": "owner/app", "title": "Dropped GH issue", "body": "Already cancelled in Plane.", "url": "https://github.com/owner/app/issues/88", "labels": [], "updated": "2026-12-24T11:00Z"},
            {"external_id": "owner/app#6", "repo": "owner/app", "title": "Fresh issue", "body": "Not yet mirrored into Plane.", "url": "https://github.com/owner/app/issues/6", "labels": [], "updated": "2026-12-24T12:00Z"},
        ]
        gh_prs = [
            {"external_id": "owner/app#7", "repo": "owner/app", "title": "Speed up tests", "body": "New for you: Test runs finish faster.", "url": "https://github.com/owner/app/pull/7", "draft": True, "updated": "2026-12-24T13:00Z"},
        ]
        gitea = [
            {"external_id": "owner/local-app#1", "repo": "owner/local-app", "title": "Bridge update", "body": "Adds mouse support.", "url": "https://gitea.example/owner/local-app/pulls/1", "is_pr": True, "draft": False, "updated": "2026-12-24T14:00Z"},
        ]
        merged = BP.dedupe_and_merge(plane, ticktick, gh_issues, gh_prs, gitea, closed_external=closed_mirrors)
        by_id = {x["id"]: x for x in merged}
        self.assertEqual(set(by_id), {"AGENT-10", "GH-20", "TT-3", "tt:tt-new", "gh:owner/app#6", "gh-pr:owner/app#7", "gitea-pr:owner/local-app#1"})
        self.assertEqual(by_id["GH-20"]["title"], "Renamed live GH title")
        self.assertEqual(by_id["TT-3"]["title"], "Renamed live TT title")
        self.assertEqual(by_id["GH-20"]["why"], "Makes startup twice as fast.")
        self.assertTrue(by_id["TT-3"]["private"])
        self.assertEqual(by_id["TT-3"]["body"], "")
        self.assertIn("due 2026-09-05", by_id["TT-3"]["why"])
        self.assertEqual(by_id["gh-pr:owner/app#7"]["why"], "Test runs finish faster.")
        self.assertTrue(by_id["gh-pr:owner/app#7"]["draft"])
        self.assertFalse(by_id["gitea-pr:owner/local-app#1"]["writable"])

    def test_pure_xss_html_comment_and_unsafe_url_escaping(self):
        items = BP.dedupe_and_merge(
            [{"project": "AGENT", "uuid": "u1", "sequence_id": 1, "title": "Template <!-- opener --> and </script><img src=x onerror=alert(1)>", "body": "Plain text.", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T00:00Z", "external_source": "", "external_id": "", "labels": [], "url": "javascript:alert(1)"}],
            [], [], [], [],
        )
        self.assertEqual(items[0]["url"], "")
        page = BP.render_html(items, BP.DEFAULT_CATS, ["TickTick down"], "key-1", "25 December 2026")
        self.assertNotIn("</script><img", page)
        self.assertNotIn("<!--", page)
        self.assertNotIn("javascript:alert(1)", page)
        # Prove the inline script actually parses the JSON and draws both the card and warning banner.
        out = run_page_js(
            page,
            "return { warnings: byId.warnings.textContent, titles: byId.list.querySelectorAll('h3').map(h => h.textContent) };",
        )
        self.assertIn("TickTick down", out["result"]["warnings"])
        self.assertEqual(len(out["result"]["titles"]), 1)
        self.assertIn("Template <!-- opener -->", out["result"]["titles"][0])

    def test_html_renders_sortable_groups_and_persists_choices(self):
        items = BP.dedupe_and_merge(
            [
                {"project": "AGENT", "uuid": "u1", "sequence_id": 1, "title": "Zebra backlog", "body": "Finished when: First works.", "state": "Backlog", "group": "backlog", "priority": "low", "updated": "2026-12-24T01:00Z", "external_source": "", "external_id": "", "labels": [], "url": "https://plane.example/1"},
                {"project": "AGENT", "uuid": "u3", "sequence_id": 3, "title": "Alpha moving", "body": "Finished when: Moving works.", "state": "In Progress", "group": "started", "priority": "high", "updated": "2026-12-24T03:00Z", "external_source": "", "external_id": "", "labels": [], "url": "https://plane.example/3"},
                {"project": "TT", "uuid": "u2", "sequence_id": 2, "title": "Personal errand", "body": "private", "state": "Backlog", "group": "backlog", "priority": "none", "updated": "2026-12-24T02:00Z", "external_source": "ticktick", "external_id": "t2", "labels": ["list:Personal"], "url": ""},
            ],
            [], [], [], [],
        )
        notes = {
            "cats": {"home": "Home"},
            "items": {
                "AGENT-1": {"cat": "home", "title": "Zebra plain", "why": "Plain benefit", "pick": "now"},
                "AGENT-3": {"cat": "home", "pick": "drop"},  # suggestion on hidden Moving item must NEVER auto-submit!
                "TT-2": {"cat": "home", "title": "Rewritten private", "why": "Rewritten why", "pick": "later"},
            },
        }
        overlaid, cats = BP.apply_notes(items, notes)
        by_id = {x["id"]: x for x in overlaid}
        self.assertEqual(by_id["AGENT-1"]["title"], "Zebra plain")
        self.assertEqual(by_id["AGENT-1"]["why"], "Plain benefit")
        self.assertEqual(by_id["TT-2"]["title"], "Personal errand")
        self.assertNotIn("Rewritten", by_id["TT-2"]["why"])

        page = BP.render_html(overlaid, cats, [], "board-key-test", "25 December 2026")
        # Execute real JS: switch group (Category -> Tracker), sort (Title), tap Now on AGENT-1, press Send,
        # then tap Drop on TT-2 WITHOUT pressing Send again, and prove KEY only holds submitted choices while
        # draft autosave lives under KEY-draft (so another tab's autosave can never overwrite KEY).
        js = """
        const initialGroups = byId.list.querySelectorAll('h2').map(h => h.textContent);
        byId.groupBy.onchange({ target: { value: 'tr' } });
        const trackerGroups = byId.list.querySelectorAll('h2').map(h => h.textContent);
        byId.sortBy.onchange({ target: { value: 'title' } });
        const sortedTitles = byId.list.querySelectorAll('h3').map(h => h.textContent);

        // Tap Now on AGENT-1 (first visible item in Plane group) -> writes ONLY draft key, never KEY!
        const btns = byId.list.querySelectorAll('button');
        const agent1Now = btns.find(b => b.dataset.v === 'now');
        agent1Now.onclick();
        await new Promise(r => setImmediate(r));
        const afterTapState = byId.state.textContent;
        const afterTapKey = store['board-key-test'] ? JSON.parse(store['board-key-test']) : null;
        const afterTapDraft = store['board-key-test-draft'] ? JSON.parse(store['board-key-test-draft']) : null;

        // Press Send -> writes schema:2 payload to KEY
        await byId.send.onclick();
        const afterSendState = byId.state.textContent;
        const afterSendKey = JSON.parse(store['board-key-test']);

        // Tap Drop on TT-2 AFTER Send without pressing Send again -> touches ONLY draft key!
        const allDropBtns = byId.list.querySelectorAll('button').filter(b => b.dataset.v === 'drop');
        allDropBtns[allDropBtns.length - 1].onclick();
        await new Promise(r => setImmediate(r));
        const afterUnsentTapState = byId.state.textContent;
        const afterUnsentTapKey = JSON.parse(store['board-key-test']);
        const afterUnsentTapDraft = JSON.parse(store['board-key-test-draft']);

        return {
          initialGroups, trackerGroups, sortedTitles,
          afterTapState, afterTapKey, afterTapDraft,
          afterSendState, afterSendKey,
          afterUnsentTapState, afterUnsentTapKey, afterUnsentTapDraft,
        };
        """
        run1 = run_page_js(page, js)
        out = run1["result"]
        self.assertEqual(out["initialGroups"], ["Home (2)"])
        self.assertEqual(out["trackerGroups"], ["Plane (1)", "TickTick (1)"])
        self.assertEqual(len(out["sortedTitles"]), 2)
        # Before Send: KEY is untouched; draft has AGENT-1 and never hidden suggested AGENT-3!
        self.assertIsNone(out["afterTapKey"])
        self.assertEqual(out["afterTapDraft"]["picks"], {"AGENT-1": "now"})
        self.assertNotIn("AGENT-3", out["afterTapDraft"]["picks"])
        # After Send: KEY has schema 2, sentAt, and ONLY AGENT-1!
        self.assertEqual(out["afterSendKey"]["schema"], 2)
        self.assertIsNotNone(out["afterSendKey"]["sentAt"])
        self.assertEqual(out["afterSendKey"]["picks"], {"AGENT-1": "now"})
        self.assertIn("Tell Main", out["afterSendState"])
        # After unsent Drop tap on TT-2: draft has TT-2, but KEY is UNCHANGED!
        self.assertEqual(out["afterUnsentTapDraft"]["picks"]["TT-2"], "drop")
        self.assertEqual(out["afterUnsentTapKey"], out["afterSendKey"])
        self.assertIn("Press Send again", out["afterUnsentTapState"])

        # Reload with unsent draft differing from KEY -> must still remind "Press Send again" (2-opus-2).
        reload_out = run_page_js(page, "return { state: byId.state.textContent };", initial_storage=run1["store"])["result"]
        self.assertIn("Press Send again", reload_out["state"])

        # Simulate stale second tab: Tab 2 loaded an earlier Drop submission, Tab 1 later sent Later,
        # then Tab 2 taps an unrelated item without pressing Send -> KEY must still hold Tab 1's Later (2-astra-3)!
        tab2_store = {
            "board-key-test": json.dumps({"schema": 2, "picks": {"AGENT-1": "drop"}, "sentAt": "2026-12-25T01:00:00.000Z"}),
            "board-key-test-draft": json.dumps({"picks": {"AGENT-1": "drop"}, "updatedAt": "2026-12-25T01:00:00.000Z"}),
        }
        tab2_js = """
        // Meanwhile Tab 1 submitted a newer choice (Later) to shared KEY:
        store['board-key-test'] = JSON.stringify({schema: 2, picks: {'AGENT-1': 'later'}, sentAt: '2026-12-25T02:00:00.000Z'});
        // Now stale Tab 2 taps TT-2 without pressing Send:
        const drops = byId.list.querySelectorAll('button').filter(b => b.dataset.v === 'drop');
        drops[drops.length - 1].onclick();
        await new Promise(r => setImmediate(r));
        return JSON.parse(store['board-key-test']);
        """
        tab2_key = run_page_js(page, tab2_js, initial_storage=tab2_store)["result"]
        self.assertEqual(tab2_key["picks"], {"AGENT-1": "later"})
        self.assertEqual(tab2_key["sentAt"], "2026-12-25T02:00:00.000Z")

        # Slow Send race (3-astra-2): tap Drop, press Send, tap Later while Send is in flight ->
        # Send finishes with Drop in KEY, leaves Later in DRAFT_KEY, and shows "Press Send again".
        slow_js = """
        const btns = byId.list.querySelectorAll('button');
        btns.find(b => b.dataset.v === 'drop').onclick();
        await new Promise(r => setImmediate(r));
        let releaseSend;
        const origSet = window.storage.set;
        window.storage.set = async (k, v, s) => {
          if (k === 'board-key-test') await new Promise(r => { releaseSend = r; });
          return origSet(k, v, s);
        };
        const sendPromise = byId.send.onclick();
        await new Promise(r => setImmediate(r));
        btns.find(b => b.dataset.v === 'later').onclick();
        await new Promise(r => setImmediate(r));
        releaseSend();
        await sendPromise;
        return { state: byId.state.textContent, key: JSON.parse(store['board-key-test']), draft: JSON.parse(store['board-key-test-draft']) };
        """
        slow_out = run_page_js(page, slow_js)["result"]
        self.assertEqual(slow_out["key"]["picks"], {"AGENT-1": "drop"})
        self.assertEqual(slow_out["draft"]["picks"], {"AGENT-1": "later"})
        self.assertIn("Press Send again", slow_out["state"])

    def test_pure_plan_apply_requires_v2_and_handles_idempotency(self):
        baseline = {
            "AGENT-1": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u1", "state": "Backlog", "group": "backlog", "priority": "low", "content_sha": "aaa1111111111111"},
            "AGENT-2": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u2", "state": "In Progress", "group": "started", "priority": "medium", "content_sha": "bbb2222222222222"},
            "gh-pr:o/r#1": {"tracker": "github-pr", "writable": False, "project": "", "uuid": "", "state": "Open PR", "group": "started", "priority": "none", "content_sha": ""},
        }
        with self.assertRaises(BP.NotSent):
            BP.plan_apply(baseline, {"schema": 2, "picks": {"AGENT-1": "now"}, "sentAt": None}, [], "25 December 2026")
        # Legacy v1 choices without schema=2 must be refused (2-astra-2).
        with self.assertRaises(BP.Failure):
            BP.plan_apply(baseline, {"picks": {"AGENT-1": "drop"}, "sentAt": "2026-12-25T01:00:00Z"}, [], "25 December 2026")
        # Legacy baseline without content_sha must be refused (2-astra-2).
        legacy_base = {"AGENT-1": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u1", "state": "Backlog", "group": "backlog", "priority": "low"}}
        with self.assertRaises(BP.Failure):
            BP.plan_apply(legacy_base, {"schema": 2, "picks": {"AGENT-1": "drop"}, "sentAt": "2026-12-25T01:00:00Z"}, [], "25 December 2026")

        plan1 = BP.plan_apply(
            baseline,
            {"schema": 2, "picks": {"AGENT-1": "now", "AGENT-2": "now", "gh-pr:o/r#1": "drop"}, "sentAt": "2026-12-25T01:00:00Z"},
            [],
            "25 December 2026",
        )
        self.assertEqual([a["key"] for a in plan1["actions"]], ["AGENT-1", "AGENT-2"])
        self.assertEqual(plan1["actions"][0]["choice"], "now")
        self.assertEqual(plan1["actions"][0]["patch"], {"priority": "medium"})
        self.assertEqual(plan1["actions"][0]["expected_content_sha"], "aaa1111111111111")
        # A started job keeps its state, and the note still says that this priority is the owner's.
        self.assertEqual((plan1["actions"][1]["patch"], plan1["actions"][1]["new_group"]), ({}, "started"))
        self.assertIn("Priority for the owner: medium.", plan1["actions"][1]["comment"])
        low = {"AGENT-2": {**baseline["AGENT-2"], "priority": "low"}}
        raised = BP.plan_apply(low, {"schema": 2, "picks": {"AGENT-2": "now"}, "sentAt": "2026-12-25T01:00:00Z"}, [], "25 December 2026")
        self.assertEqual((raised["actions"][0]["patch"], raised["skipped"]), ({"priority": "medium"}, []))
        self.assertEqual(plan1["readonly"][0]["key"], "gh-pr:o/r#1")

        # Re-running with same sentAt skips AGENT-1; re-sending with changed choice applies delta.
        applied = [{"key": "AGENT-1", "sent_at": "2026-12-25T01:00:00Z", "choice": "now", "new_state": "Backlog", "new_group": "backlog", "new_priority": "medium", "content_sha": "aaa1111111111111", "commented": True}]
        plan2 = BP.plan_apply(baseline, {"schema": 2, "picks": {"AGENT-1": "now"}, "sentAt": "2026-12-25T01:00:00Z"}, applied, "25 December 2026")
        self.assertEqual(plan2["actions"], [])
        self.assertEqual(plan2["skipped"][0]["reason"], "already-applied")

        # Partial write recovery: even if owner changed Drop to Later on a later day, retry finishes the
        # original 25 December Drop comment AND reopens the item back to Backlog for Later!
        half_applied = [{
            "key": "AGENT-1", "sent_at": "2026-12-25T01:00:00Z", "choice": "drop",
            "new_state": "Cancelled", "new_group": "cancelled", "new_priority": "low",
            "content_sha": "aaa1111111111111", "comment": "Dropped by the owner, 25 December 2026, on the board page.",
            "commented": False,
        }]
        plan_recover = BP.plan_apply(baseline, {"schema": 2, "picks": {"AGENT-1": "later"}, "sentAt": "2026-12-26T02:00:00Z"}, half_applied, "26 December 2026")
        self.assertEqual(len(plan_recover["actions"]), 2)
        self.assertTrue(plan_recover["actions"][0]["comment_only"])
        self.assertEqual(plan_recover["actions"][0]["comment"], "Dropped by the owner, 25 December 2026, on the board page.")
        self.assertEqual(plan_recover["actions"][0]["expected_content_sha"], "aaa1111111111111")
        self.assertFalse(plan_recover["actions"][1]["comment_only"])
        self.assertEqual(plan_recover["actions"][1]["patch"], {"state_name": "Backlog"})
        self.assertEqual(plan_recover["actions"][1]["new_group"], "backlog")

        # An item already closed in the baseline (never dropped by this board) is still skipped as not-open.
        closed_base = {"AGENT-9": {"tracker": "plane", "writable": True, "project": "AGENT", "uuid": "u9", "state": "Done", "group": "completed", "priority": "none", "content_sha": "ccc3333333333333"}}
        plan_closed = BP.plan_apply(closed_base, {"schema": 2, "picks": {"AGENT-9": "later"}, "sentAt": "2026-12-25T02:00:00Z"}, [], "25 December 2026")
        self.assertEqual(plan_closed["actions"], [])
        self.assertEqual(plan_closed["skipped"][0]["reason"], "not-open")

        plan3 = BP.plan_apply(baseline, {"schema": 2, "picks": {"AGENT-1": "drop"}, "sentAt": "2026-12-25T02:00:00Z"}, applied, "25 December 2026")
        self.assertEqual(len(plan3["actions"]), 1)
        self.assertEqual(plan3["actions"][0]["expected_priority"], "medium")
        self.assertEqual(plan3["actions"][0]["patch"], {"state_group": "cancelled"})

    def test_pure_graphql_is_read_rejects_mutations(self):
        self.assertTrue(BP.graphql_is_read("query { viewer { login } }"))
        self.assertFalse(BP.graphql_is_read("mutation { closeIssue(input: {}) { clientMutationId } }"))
        self.assertFalse(BP.graphql_is_read("subscription { events { id } }"))

    def test_public_repo_hygiene_and_personal_only_chezmoiignore(self):
        src = BIN.read_text(encoding="utf-8")
        self.assertNotRegex(src, r"\.internal\.")
        self.assertNotIn("op://", src)
        self.assertIn(".local/bin/board-page", CHEZMOIIGNORE.read_text(encoding="utf-8"))
        skill_text = MAIN_SKILL.read_text(encoding="utf-8")
        self.assertIn("board-page", skill_text)
        self.assertIn("show me the board", skill_text)


class ScriptedTrackers:
    """Real local HTTP server implementing Plane, TickTick, Gitea, and Shartifacts endpoints for journey tests."""

    def __init__(self):
        self.plane_issues = {
            "p-agent": [
                {"id": "uuid-a1", "sequence_id": 1, "name": "Build board page", "description_html": "<p>Finished when: One command builds the page.</p>", "state": "st-a-backlog", "priority": "low", "updated_at": "2026-12-24T10:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a2", "sequence_id": 2, "name": "Old cleanup", "description_html": "<p>Drop me.</p>", "state": "st-a-backlog", "priority": "none", "updated_at": "2026-12-23T10:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a3", "sequence_id": 3, "name": "Concurrent edit item", "description_html": '<p><a href="https://example.com/v1">spec</a></p>', "state": "st-a-backlog", "priority": "low", "updated_at": "2026-12-24T09:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a4", "sequence_id": 4, "name": "Private family item SECRETTERM", "description_html": "<p>Sensitive details SECRETTERM</p>", "state": "st-a-backlog", "priority": "none", "updated_at": "2026-12-24T08:00:00Z", "external_source": None, "external_id": None, "labels": []},
                {"id": "uuid-a5", "sequence_id": 5, "name": "Archived later item", "description_html": "<p>Will 404 on apply.</p>", "state": "st-a-backlog", "priority": "none", "updated_at": "2026-12-24T07:00:00Z", "external_source": None, "external_id": None, "labels": []},
            ],
            "p-gh": [
                {"id": "uuid-g1", "sequence_id": 10, "name": "Mirrored issue", "description_html": '<p><a href="https://github.com/owner/repo/issues/5">upstream</a></p>', "state": "st-g-backlog", "priority": "none", "updated_at": "2026-12-24T11:00:00Z", "external_source": "github", "external_id": "owner/repo#5", "labels": []},
                {"id": "uuid-g2", "sequence_id": 11, "name": "Already cancelled mirror", "description_html": "<p>dropped</p>", "state": "st-g-cancel", "priority": "none", "updated_at": "2026-12-24T11:00:00Z", "external_source": "github", "external_id": "owner/repo#11", "labels": []},
            ],
            "p-tt": [
                {"id": "uuid-t1", "sequence_id": 4, "name": "Check smoke detectors", "description_html": "<p>private tt body</p>", "state": "st-t-backlog", "priority": "none", "updated_at": "2026-12-20T10:00:00Z", "external_source": "ticktick", "external_id": "tt-1", "labels": []},
            ],
        }
        self.plane_states = {
            "p-agent": [{"id": "st-a-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-a-prog", "name": "In Progress", "group": "started"}, {"id": "st-a-cancel", "name": "Cancelled", "group": "cancelled"}],
            "p-gh": [{"id": "st-g-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-g-cancel", "name": "Cancelled", "group": "cancelled"}],
            "p-tt": [{"id": "st-t-backlog", "name": "Backlog", "group": "backlog"}, {"id": "st-t-cancel", "name": "Cancelled", "group": "cancelled"}],
        }
        self.plane_comments = []
        self.plane_patches = []
        self.upstream_writes = []
        self.artifacts = {}
        self.storage = {}
        self.archived_uuids = set()
        self.fail_comment_once = False
        self.patch_429_uids = set()
        self.patch_429_edit_uid = None
        self.patch_429_calls = 0
        self.lose_answer_once = False
        self.fail_ticktick = False
        self.gitea_issues_403 = False
        self.fail_all = False

    def start(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def send_json(self, code, obj, extra_headers=None):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def read_json(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

            def do_GET(self):
                if state.fail_all:
                    return self.send_json(503, {"error": "down"})
                path = self.path.split("?", 1)[0]
                if path == "/api/v1/workspaces/personal/projects/":
                    return self.send_json(200, {"results": [
                        {"id": "p-agent", "identifier": "AGENT"},
                        {"id": "p-gh", "identifier": "GH"},
                        {"id": "p-tt", "identifier": "TT"},
                    ]})
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/(states|labels|issues)/", path)
                if m:
                    pid, kind = m.groups()
                    if kind == "states":
                        return self.send_json(200, {"results": state.plane_states[pid]})
                    if kind == "labels":
                        return self.send_json(200, {"results": []})
                    return self.send_json(200, {"results": state.plane_issues[pid], "next_page_results": False})
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/", path)
                if m:
                    pid, uid = m.groups()
                    if uid in state.archived_uuids:
                        return self.send_json(404, {"detail": "Not found."})
                    for it in state.plane_issues[pid]:
                        if it["id"] == uid:
                            return self.send_json(200, it)
                    return self.send_json(404, {"error": "not found"})
                if path == "/open/v1/project":
                    if state.fail_ticktick:
                        return self.send_json(500, {"error": "boom"})
                    return self.send_json(200, [{"id": "tt-p1", "name": "Personal", "closed": False}])
                if path == "/open/v1/project/tt-p1/data":
                    return self.send_json(200, {"tasks": [{"id": "tt-1", "projectId": "tt-p1", "title": "Check smoke detectors", "status": 0, "dueDate": "2026-10-14T00:00Z", "repeatFlag": "RRULE:FREQ=MONTHLY"}]})
                if path == "/open/v1/project/inbox/data":
                    return self.send_json(200, {"tasks": [{"id": "tt-2", "projectId": "inbox", "title": "Unsynced private errand", "status": 0}]})
                if path == "/api/v1/repos/search":
                    return self.send_json(200, {"data": [
                        {"full_name": "owner/mirror-repo", "mirror": True, "archived": False, "open_pr_counter": 5, "open_issues_count": 5},
                        {"full_name": "owner/local-app", "mirror": False, "archived": False, "open_pr_counter": 1, "open_issues_count": 1},
                    ]})
                if path == "/api/v1/repos/owner/local-app/pulls":
                    return self.send_json(200, [{"number": 14, "title": "Gitea PR title", "body": "Improves budget sync.", "html_url": "https://gitea.example/owner/local-app/pulls/14", "draft": False, "updated_at": "2026-12-24T12:00:00Z"}])
                if path == "/api/v1/repos/owner/local-app/issues":
                    if state.gitea_issues_403:
                        return self.send_json(403, {"message": "token lacks read:issue"})
                    return self.send_json(200, [{"number": 2, "title": "Gitea issue", "body": "Fix local config.", "html_url": "https://gitea.example/owner/local-app/issues/2", "updated_at": "2026-12-24T11:00:00Z"}])
                return self.send_json(404, {"path": path})

            def do_PATCH(self):
                path = self.path.split("?", 1)[0]
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/", path)
                if m:
                    pid, uid = m.groups()
                    if uid in state.patch_429_uids:
                        state.patch_429_calls += 1
                        state.patch_429_uids.remove(uid)
                        if uid == state.patch_429_edit_uid:
                            for it in state.plane_issues[pid]:
                                if it["id"] == uid:
                                    it["description_html"] = "<p>Edited during rate-limit wait.</p>"
                        return self.send_json(429, {"detail": "rate limited"}, {"Retry-After": "0"})
                    body = self.read_json()
                    state.plane_patches.append((pid, uid, body))
                    for it in state.plane_issues[pid]:
                        if it["id"] == uid:
                            it.update(body)
                            it["updated_at"] = "2026-12-25T04:10:00Z"
                            if state.lose_answer_once:
                                state.lose_answer_once = False
                                return self.send_json(502, {"error": "bad gateway"})
                            return self.send_json(200, it)
                state.upstream_writes.append(("PATCH", path))
                return self.send_json(404, {})

            def do_POST(self):
                path = self.path.split("?", 1)[0]
                body = self.read_json()
                m = re.fullmatch(r"/api/v1/workspaces/personal/projects/([^/]+)/issues/([^/]+)/comments/", path)
                if m:
                    if state.fail_comment_once:
                        state.fail_comment_once = False
                        return self.send_json(500, {"error": "transient comment error"})
                    pid, uid = m.groups()
                    state.plane_comments.append((pid, uid, body.get("comment_html", "")))
                    # Real Plane bumps updated_at when a comment is added (2-opus-1).
                    for it in state.plane_issues[pid]:
                        if it["id"] == uid:
                            it["updated_at"] = "2026-12-25T04:10:05Z"
                    return self.send_json(201, {"id": "c-1"})
                if path == "/api/artifacts":
                    aid = "art%04d" % (len(state.artifacts) + 1)
                    state.artifacts[aid] = body
                    return self.send_json(201, {"id": aid})
                m = re.fullmatch(r"/api/artifacts/([^/]+)/storage", path)
                if m:
                    aid = m.group(1)
                    op = body.get("op")
                    key = body.get("key")
                    if op == "set":
                        state.storage[(aid, key)] = body.get("value")
                        return self.send_json(200, {"ok": True})
                    if op == "get":
                        return self.send_json(200, {"key": key, "value": state.storage.get((aid, key))})
                state.upstream_writes.append(("POST", path))
                return self.send_json(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class JourneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="board-page-test-"))
        self.srv = ScriptedTrackers().start()
        self.gh_log = self.tmp / "gh-calls.log"
        self.gh_bin = self.tmp / "fake-gh"
        gh_repos_payload = {"data": {"viewer": {"repositories": {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "nameWithOwner": "owner/repo", "isPrivate": False,
            "issues": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"number": 5, "title": "Mirrored issue", "body": "Speeds up deploy.", "url": "https://github.com/owner/repo/issues/5", "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T11:00Z", "labels": {"nodes": []}},
                {"number": 11, "title": "Already cancelled mirror", "body": "Cancelled in Plane.", "url": "https://github.com/owner/repo/issues/11", "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T11:00Z", "labels": {"nodes": []}},
                {"number": 9, "title": "Unmirrored GH issue", "body": "Fresh GitHub issue.", "url": "https://github.com/owner/repo/issues/9", "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T12:00Z", "labels": {"nodes": []}},
            ]},
            "pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"number": 42, "title": "Add board page", "body": "New for you: Phone board page across every tracker.", "url": "https://github.com/owner/repo/pull/42", "isDraft": False, "createdAt": "2026-12-24T00:00Z", "updatedAt": "2026-12-24T13:00Z"},
            ]},
        }]}}}}
        gh_projects_payload = {"data": {"viewer": {"projectsV2": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}
        self.gh_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(%r, 'a') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if os.environ.get('FAKE_GH_FAIL') == '1': sys.exit(1)\n"
            "q = sys.argv[-1]\n"
            "print(%r if 'projectsV2' in q else %r)\n"
            % (str(self.gh_log), json.dumps(gh_projects_payload), json.dumps(gh_repos_payload)),
            encoding="utf-8",
        )
        self.gh_bin.chmod(stat.S_IRWXU)

        self.pub_bin = self.tmp / "fake-publish"
        self.pub_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, urllib.request\n"
            "args = sys.argv[1:]\n"
            "title = args[args.index('--title') + 1]\n"
            "html = open(args[-1], encoding='utf-8').read()\n"
            "req = urllib.request.Request(%r + '/api/artifacts', data=json.dumps({'title': '[UNVOUCHED] ' + title, 'kind': 'html', 'content': html}).encode(), headers={'Content-Type': 'application/json'}, method='POST')\n"
            "aid = json.loads(urllib.request.urlopen(req).read())['id']\n"
            "print(aid)\n"
            "print(%r + '/view/' + aid)\n" % (self.srv.url, self.srv.url),
            encoding="utf-8",
        )
        self.pub_bin.chmod(stat.S_IRWXU)

        self.terms_file = self.tmp / "terms"
        self.terms_file.write_text("# local private terms\nSECRETTERM\n", encoding="utf-8")
        self.state_dir = self.tmp / "state"
        self.log_file = self.tmp / "board-page.jsonl"

    def tearDown(self):
        self.srv.stop()

    def env(self, **extra):
        out = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.tmp),
            "PLANE_BASE_URL": self.srv.url,
            "PLANE_WORKSPACE_SLUG": "personal",
            "PLANE_API_KEY": "test-plane-secret-token",
            "PLANE_SYNC_LIB": str(PLANE_SYNC_LIB),
            "PLANE_SYNC_TICKTICK_BASE": self.srv.url,
            "PLANE_SYNC_TICKTICK_TOKEN": "test-ticktick-secret-token",
            "BOARD_PAGE_GH_BIN": str(self.gh_bin),
            "BOARD_PAGE_GITEA_URL": self.srv.url,
            "BOARD_PAGE_GITEA_TOKEN": "test-gitea-secret-token",
            "SHARTIFACT_API_URL": self.srv.url + "/api/artifacts",
            "SHARTIFACT_PUBLISH_BIN": str(self.pub_bin),
            "PUBLIC_TEXT_TERMS_FILE": str(self.terms_file),
            "BOARD_PAGE_STATE_DIR": str(self.state_dir),
            "BOARD_PAGE_LOG": str(self.log_file),
            "BOARD_PAGE_NOW": "2026-12-25T04:00:00Z",
        }
        out.update(extra)
        return out

    def run_cmd(self, *args, **extra_env):
        return subprocess.run([sys.executable, str(BIN), *args], env=self.env(**extra_env), capture_output=True, text=True, timeout=30)

    def test_publish_all_trackers_deduped_and_main_hook(self):
        res = self.run_cmd()
        self.assertEqual(res.returncode, 0, res.stderr)
        aid, view_url, storage_key = res.stdout.strip().splitlines()
        self.assertTrue(view_url.endswith("/view/" + aid))
        self.assertIn(aid, self.srv.artifacts)

        html_doc = self.srv.artifacts[aid]["content"]
        m = re.search(r'<script id="d" type="application/json">(.*?)</script>', html_doc, re.S)
        data = json.loads(m.group(1))
        ids = {r["id"] for r in data["rows"]}
        # owner/repo#11 is cancelled in Plane GH and must NOT reappear as gh:owner/repo#11.
        self.assertEqual(
            ids,
            {"AGENT-1", "AGENT-2", "AGENT-3", "AGENT-4", "AGENT-5", "GH-10", "gh:owner/repo#9", "gh-pr:owner/repo#42", "TT-4", "tt:tt-2", "gitea-pr:owner/local-app#14", "gitea:owner/local-app#2"},
        )
        by_id = {r["id"]: r for r in data["rows"]}
        self.assertEqual(by_id["GH-10"]["w"], "Speeds up deploy.")
        self.assertEqual(by_id["gh-pr:owner/repo#42"]["w"], "Phone board page across every tracker.")
        self.assertIn("due 2026-10-14", by_id["TT-4"]["w"])
        self.assertIn("repeats", by_id["TT-4"]["w"])
        self.assertEqual(storage_key, data["key"])
        skill_text = MAIN_SKILL.read_text(encoding="utf-8")
        self.assertIn("show me the board", skill_text)
        self.assertIn("board-page apply", skill_text)

    def test_apply_writes_plane_skips_changed_archived_and_preserves_upstream(self):
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()

        # Before Send (no sentAt): exits 3, writes nothing.
        self.srv.storage[(aid, storage_key)] = json.dumps({"schema": 2, "picks": {"AGENT-1": "now"}, "sentAt": None})
        not_sent = self.run_cmd("apply", aid, "--go")
        self.assertEqual(not_sent.returncode, 3, not_sent.stderr)
        self.assertEqual(self.srv.plane_patches, [])

        # Simulate: (a) link-destination edit on AGENT-3 (same visible text, different href — 3-astra-1!),
        # (b) AGENT-5 archived/deleted (404 on get_issue).
        self.srv.plane_issues["p-agent"][2]["description_html"] = '<p><a href="https://example.com/v2">spec</a></p>'
        self.srv.plane_issues["p-agent"][2]["updated_at"] = "2026-12-25T04:01:00Z"
        self.srv.archived_uuids.add("uuid-a5")

        # Save submitted choices in KEY (schema 2) and an unsent Drop on AGENT-4 in KEY-draft only (must NOT apply!).
        self.srv.storage[(aid, storage_key + "-draft")] = json.dumps({"picks": {"AGENT-1": "now", "AGENT-4": "drop"}, "updatedAt": "2026-12-25T04:06:00Z"})
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {
                "AGENT-1": "now",
                "AGENT-2": "drop",
                "AGENT-3": "later",
                "AGENT-5": "drop",
                "TT-4": "drop",
                "gh-pr:owner/repo#42": "now",
                "gitea-pr:owner/local-app#14": "drop",
                "tt:tt-2": "later",
            },
            "sentAt": "2026-12-25T04:05:00Z",
        })

        # Dry run writes nothing.
        dry = self.run_cmd("apply", aid)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("DRY AGENT-1 now", dry.stdout)
        self.assertIn("SKIP AGENT-3 (later): changed meanwhile", dry.stdout)
        self.assertIn("SKIP AGENT-5 (drop): changed meanwhile (deleted or archived)", dry.stdout)
        self.assertEqual(self.srv.plane_patches, [])

        # Live apply writes valid Plane items, skips changed AGENT-3 & archived AGENT-5, never drops unsent AGENT-4.
        go = self.run_cmd("apply", aid, "--go")
        self.assertEqual(go.returncode, 0, go.stderr)
        self.assertIn("APPLY AGENT-1 now", go.stdout)
        self.assertIn("APPLY AGENT-2 drop {'state': 'Cancelled'}", go.stdout)
        self.assertIn("APPLY TT-4 drop {'state': 'Cancelled'}", go.stdout)
        self.assertIn("SKIP AGENT-3 (later): changed meanwhile", go.stdout)
        self.assertIn("SKIP AGENT-5 (drop): changed meanwhile (deleted or archived)", go.stdout)
        self.assertIn("Outside Plane (not changed upstream):", go.stdout)
        self.assertIn("gh-pr:owner/repo#42 now", go.stdout)
        self.assertIn("gitea-pr:owner/local-app#14 drop", go.stdout)
        self.assertIn("Plane mirrors cancelled (upstream GitHub/TickTick untouched): TT-4", go.stdout)

        patched_uids = {uid: body for _, uid, body in self.srv.plane_patches}
        self.assertEqual(patched_uids["uuid-a1"], {"priority": "medium"})
        self.assertEqual(patched_uids["uuid-a2"], {"state": "st-a-cancel"})
        self.assertEqual(patched_uids["uuid-t1"], {"state": "st-t-cancel"})
        self.assertNotIn("uuid-a3", patched_uids)
        self.assertNotIn("uuid-a4", patched_uids)
        self.assertNotIn("uuid-a5", patched_uids)
        self.assertEqual(len(self.srv.plane_comments), 3)
        self.assertEqual(self.srv.upstream_writes, [])

        # Re-running apply --go with same sentAt is a clean idempotent no-op and names skipped items.
        again = self.run_cmd("apply", aid, "--go")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.srv.plane_comments), 3)
        self.assertIn("SKIP AGENT-1 (now): already-applied", again.stdout)

        # Changing mind on AGENT-1 (Now -> Drop) and pressing Send again MUST apply cleanly even though
        # Plane bumped updated_at when the first comment was added (2-opus-1)!
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "drop"},
            "sentAt": "2026-12-25T04:15:00Z",
        })
        resend = self.run_cmd("apply", aid, "--go")
        self.assertEqual(resend.returncode, 0, resend.stderr)
        self.assertIn("APPLY AGENT-1 drop {'state': 'Cancelled'}", resend.stdout)
        self.assertEqual(self.srv.plane_issues["p-agent"][0]["state"], "st-a-cancel")
        self.assertEqual(len(self.srv.plane_comments), 4)

        # Changing a mistaken Drop back to Later (or Now) and pressing Send again reopens the item!
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "later"},
            "sentAt": "2026-12-25T04:20:00Z",
        })
        reopen = self.run_cmd("apply", aid, "--go")
        self.assertEqual(reopen.returncode, 0, reopen.stderr)
        self.assertIn("APPLY AGENT-1 later {'state': 'Backlog', 'priority': 'low'}", reopen.stdout)
        self.assertEqual(self.srv.plane_issues["p-agent"][0]["state"], "st-a-backlog")
        self.assertEqual(self.srv.plane_issues["p-agent"][0]["priority"], "low")
        self.assertEqual(len(self.srv.plane_comments), 5)

    def test_apply_retries_429_after_recheck(self):
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "drop", "AGENT-2": "drop", "gh-pr:owner/repo#42": "now"},
            "sentAt": "2026-12-25T04:05:00Z",
        })
        # AGENT-1 hits 429 and stays unchanged -> re-checks and writes cleanly (3-opus-1 / 3-astra-3);
        # AGENT-2 hits 429 and is edited during the wait -> re-checks and skips as changed meanwhile (2-astra-4)!
        self.srv.patch_429_uids = {"uuid-a1", "uuid-a2"}
        self.srv.patch_429_edit_uid = "uuid-a2"
        res = self.run_cmd("apply", aid, "--go")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.srv.patch_429_calls, 2)
        self.assertIn("APPLY AGENT-1 drop {'state': 'Cancelled'}", res.stdout)
        self.assertIn("SKIP AGENT-2 (drop): changed meanwhile", res.stdout)
        self.assertIn("Outside Plane (not changed upstream):", res.stdout)
        self.assertIn("gh-pr:owner/repo#42 now", res.stdout)
        self.assertEqual([uid for _, uid, _ in self.srv.plane_patches], ["uuid-a1"])

    def test_now_corrects_later_without_restarting_work(self):
        issue = self.srv.plane_issues["p-agent"][0]
        issue.update(state="st-a-prog", priority="medium")
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        for minute, choice, priority in [(5, "later", "low"), (6, "now", "medium")]:
            self.srv.storage[(aid, storage_key)] = json.dumps({
                "schema": 2, "picks": {"AGENT-1": choice},
                "sentAt": f"2026-12-25T04:{minute:02d}:00Z",
            })
            result = self.run_cmd("apply", aid, "--go")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(issue["state"], "st-a-prog")
            self.assertEqual(issue["priority"], priority, result.stdout)
        self.assertEqual(len(self.srv.plane_comments), 2)
        self.assertIn("Now:", self.srv.plane_comments[-1][2])
        self.assertIn("25 December 2026", self.srv.plane_comments[-1][2])

    def test_a_priority_is_never_changed_before_its_note_is_on_the_item(self):
        # Without the note `plane-order` would take the change for an agent's and put the owner's earlier priority back.
        issue = self.srv.plane_issues["p-agent"][0]
        issue.update(priority="urgent")
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        self.srv.storage[(aid, storage_key)] = json.dumps({"schema": 2, "picks": {"AGENT-1": "later"}, "sentAt": "2026-12-25T04:05:00Z"})
        self.srv.fail_comment_once = True
        self.assertEqual(self.run_cmd("apply", aid, "--go").returncode, 1)
        self.assertEqual((issue["priority"], self.srv.plane_patches), ("urgent", []))
        again = self.run_cmd("apply", aid, "--go")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(issue["priority"], "low")
        self.assertEqual([body.count("Priority for the owner: low.") for _, _, body in self.srv.plane_comments], [1])

    def test_a_lost_answer_keeps_the_note_of_a_saved_priority(self):
        issue = self.srv.plane_issues["p-agent"][0]
        issue.update(priority="urgent")
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        self.srv.storage[(aid, storage_key)] = json.dumps({"schema": 2, "picks": {"AGENT-1": "later"}, "sentAt": "2026-12-25T04:05:00Z"})
        self.srv.lose_answer_once = True
        done = self.run_cmd("apply", aid, "--go")
        self.assertEqual((done.returncode, issue["priority"]), (0, "low"), done.stderr)
        self.assertEqual([body.count("Priority for the owner: low.") for _, _, body in self.srv.plane_comments], [1])

    def test_apply_recovers_missing_comment_after_partial_failure(self):
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "drop", "AGENT-2": "drop", "gh-pr:owner/repo#42": "now"},
            "sentAt": "2026-12-25T04:05:00Z",
        })
        self.srv.fail_comment_once = True
        first = self.run_cmd("apply", aid, "--go")
        self.assertEqual(first.returncode, 1)
        self.assertIn("gh-pr:owner/repo#42 now", first.stdout)
        self.assertEqual(self.srv.upstream_writes, [])
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "failed")
        self.assertEqual(rows[-1]["applied"], 1)
        self.assertEqual(rows[-1]["pending_comments"], 1)

        # If retry STILL fails on comment, log must keep pending_comments=1 (3-astra-5).
        self.srv.fail_comment_once = True
        still_failing = self.run_cmd("apply", aid, "--go")
        self.assertEqual(still_failing.returncode, 1)
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["pending_comments"], 1)

        # Even if owner changes AGENT-1 from Drop to Later on the next day, retry finishes the original
        # 25 December Drop comment, reopens AGENT-1 for Later, AND applies AGENT-2 cleanly.
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "later", "AGENT-2": "drop"},
            "sentAt": "2026-12-26T04:05:00Z",
        })
        retry = self.run_cmd("apply", aid, "--go", BOARD_PAGE_NOW="2026-12-26T05:00:00Z")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        a1_comments = [html_body for _, uid, html_body in self.srv.plane_comments if uid == "uuid-a1"]
        a2_comments = [html_body for _, uid, html_body in self.srv.plane_comments if uid == "uuid-a2"]
        self.assertEqual(len(a1_comments), 2)
        self.assertEqual(len(a2_comments), 1)
        self.assertIn("Dropped by the owner, 25 December 2026", a1_comments[0])
        self.assertIn("Later: owner's choice, 26 December 2026", a1_comments[1])
        self.assertEqual(self.srv.plane_issues["p-agent"][0]["state"], "st-a-backlog")
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["pending_comments"], 0)

    def test_apply_skips_comment_recovery_if_item_changed_meanwhile(self):
        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid, _, storage_key = pub.stdout.strip().splitlines()
        self.srv.storage[(aid, storage_key)] = json.dumps({
            "schema": 2,
            "picks": {"AGENT-1": "drop"},
            "sentAt": "2026-12-25T04:05:00Z",
        })
        self.srv.fail_comment_once = True
        self.assertEqual(self.run_cmd("apply", aid, "--go").returncode, 1)
        # Someone rewrites AGENT-1 before retry -> stale Drop note must NOT be attached (2-astra-5).
        self.srv.plane_issues["p-agent"][0]["name"] = "Rewritten issue title"
        retry = self.run_cmd("apply", aid, "--go")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertIn("SKIP AGENT-1 (drop): changed meanwhile", retry.stdout)
        self.assertEqual(self.srv.plane_comments, [])

    def test_private_tasks_keep_verbatim_title_and_logs_stay_clean(self):
        snap = self.run_cmd("collect")
        self.assertEqual(snap.returncode, 0, snap.stderr)
        collected = json.loads(snap.stdout)
        by_id = {x["id"]: x for x in collected["items"]}
        self.assertTrue(by_id["TT-4"]["private"])
        self.assertEqual(by_id["TT-4"]["body"], "")
        self.assertTrue(by_id["AGENT-4"]["private"])
        self.assertEqual(by_id["AGENT-4"]["body"], "")
        self.assertEqual(by_id["AGENT-4"]["why"], "")

        pub = self.run_cmd("publish")
        self.assertEqual(pub.returncode, 0, pub.stderr)
        aid = pub.stdout.strip().splitlines()[0]

        # Bad positional arg OR regex-valid unknown artifact_id carrying private text must NOT leak into board-page.jsonl (2-astra-6).
        bad = self.run_cmd("SECRETTERM-bad-positional-title")
        self.assertEqual(bad.returncode, 2)
        bad_id = self.run_cmd("apply", "SECRETTERM/bad")
        self.assertEqual(bad_id.returncode, 1)
        unknown_valid_id = self.run_cmd("apply", "SECRETTERM-unknown-id")
        self.assertEqual(unknown_valid_id.returncode, 1)

        log_text = self.log_file.read_text(encoding="utf-8")
        baseline_text = (self.state_dir / ("%s.json" % aid)).read_text(encoding="utf-8")
        for blob in (log_text, baseline_text):
            for forbidden in ("SECRETTERM", "Check smoke detectors", "Unsynced private errand", "test-plane-secret-token", "test-ticktick-secret-token", "test-gitea-secret-token", "Build board page"):
                self.assertNotIn(forbidden, blob)

        rows = [json.loads(line) for line in log_text.splitlines() if line.strip()]
        self.assertEqual([r["command"] for r in rows], ["collect", "publish", "unknown", "apply", "apply"])
        self.assertIsNone(rows[-1]["artifact_id"])
        self.assertTrue(all(isinstance(r["duration_ms"], int) for r in rows))

    def test_partial_tracker_failure_publishes_with_top_banner_and_logs_missed_tracker(self):
        self.srv.fail_ticktick = True
        self.srv.gitea_issues_403 = True
        res = self.run_cmd("publish", FAKE_GH_FAIL="1")
        self.assertEqual(res.returncode, 0, res.stderr)
        aid = res.stdout.strip().splitlines()[0]
        html_doc = self.srv.artifacts[aid]["content"]
        # When GitHub is down, mirrored GH-10 must fall back to "Issue in owner/repo", not "upstream" (3-opus-3).
        data = json.loads(re.search(r'<script id="d" type="application/json">(.*?)</script>', html_doc, re.S).group(1))
        gh10 = next(r for r in data["rows"] if r["id"] == "GH-10")
        self.assertEqual(gh10["w"], "Issue in owner/repo")
        out = run_page_js(html_doc, "return byId.warnings.textContent;")
        self.assertIn("TickTick", out["result"])
        self.assertIn("Gitea issues in owner/local-app", out["result"])
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "partial")
        self.assertGreaterEqual(rows[-1]["warnings"], 2)
        self.assertIn("TickTick", rows[-1]["missed_trackers"])
        self.assertIn("Gitea", rows[-1]["missed_trackers"])

        # When every tracker fails, command exits 1 AND logs all missed trackers (2-astra-9).
        self.srv.fail_all = True
        fail = self.run_cmd("publish", FAKE_GH_FAIL="1")
        self.assertEqual(fail.returncode, 1)
        rows = [json.loads(line) for line in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["outcome"], "failed")
        self.assertEqual(set(rows[-1]["missed_trackers"]), {"Plane", "TickTick", "GitHub", "Gitea"})
        self.assertGreaterEqual(rows[-1]["warnings"], 4)


if __name__ == "__main__":
    unittest.main()
