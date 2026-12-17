#!/usr/bin/env python3
"""The bar table as data: seats/bars.json, its TypeScript reader, its rendered markdown copy and the lookup the tests use.

  - the markdown table in profile-personal.md is exactly what scripts/render-bar-table.py renders from bars.json (and the check fails when the data changes);
  - the table in the rendered CLAUDE.md and Pi guide (real chezmoi, scratch config, as test_bar_lookup.py does) lists the same rows as the data;
  - one fixture of remotes goes through the TypeScript resolver (loaded with ts_loader.js), the Python twin and test_bar_lookup's lookup, and all three must agree;
  - loadBars() refuses a missing or malformed file, so a workflow ends `config-failed` instead of guessing a bar.

    python3 tests/t3-workflows/test_bars.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BARS = REPO / "dot_local/share/agent-harness/seats/bars.json"
LOAD_BARS = REPO / "dot_local/share/agent-harness/seats/load-bars.ts"
PERSONAL_MD = REPO / "dot_local/share/agent-harness/canonical/instructions/profile-personal.md"
RENDER = REPO / "scripts/render-bar-table.py"
TS_LOADER = Path(__file__).resolve().parent / "ts_loader.js"
sys.path.insert(0, str(REPO / "tests/instructions-profile"))


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_mod = _load(RENDER, "render_bar_table")

# remote -> (bar, slug); None bar = no row matches (the workflow ends bar-unknown)
FIXTURE = [
    ("https://github.com/cartwmic/dotfiles.git", "shared", "cartwmic/dotfiles"),
    ("https://github.com/cartwmic/dotfiles", "shared", "cartwmic/dotfiles"),
    ("https://github.com/cartwmic/dotfiles/", "shared", "cartwmic/dotfiles"),
    ("git@github.com:cartwmic/dotfiles.git", "shared", "cartwmic/dotfiles"),
    ("ssh://git@gitea.internal.cartwmic.com/cartwmic/dotfiles.git", "shared", "cartwmic/dotfiles"),
    ("ssh://git@gitea.internal.cartwmic.com:2222/cartwmic/dotfiles.git", "shared", "cartwmic/dotfiles"),
    ("https://GitHub.com/cartwmic/loop-engine.git", "shared", "cartwmic/loop-engine"),
    ("github.com/cartwmic/pi-response-visibility", "shared", "cartwmic/pi-response-visibility"),
    ("https://gitea.internal.cartwmic.com/cartwmic/dotfiles", "shared", "cartwmic/dotfiles"),
    ("https://github.com/cartwmic/scratch.git", "personal", "cartwmic/scratch"),
    ("git@github.com:cartwmic/coordinator.git", "personal", "cartwmic/coordinator"),
    ("https://github.com/cartwmic/agent-kit", "personal", "cartwmic/agent-kit"),
    ("https://gitlab.com/some/one.git", None, "some/one"),
    ("https://github.com/someone-else/dotfiles", None, "someone-else/dotfiles"),
    ("", None, ""),
]


def node(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    prelude = f"const {{ loadTs }} = require({json.dumps(str(TS_LOADER))}); const lb = loadTs({json.dumps(str(LOAD_BARS))});\n"
    return subprocess.run(["node", "-e", prelude + script], capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=60)


class RenderedTable(unittest.TestCase):
    def test_the_markdown_table_is_what_the_data_renders(self):
        r = subprocess.run([sys.executable, str(RENDER), "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_changed_row_fails_the_check_and_a_rewrite_fixes_it(self):
        with tempfile.TemporaryDirectory() as d:
            bars = json.loads(BARS.read_text())
            bars["rows"][1]["bar"] = "personal"
            mutated = Path(d) / "bars.json"
            mutated.write_text(json.dumps(bars))
            target = Path(d) / "profile-personal.md"
            target.write_text(PERSONAL_MD.read_text())
            check = subprocess.run([sys.executable, str(RENDER), "--check", "--bars", str(mutated), "--target", str(target)], capture_output=True, text=True)
            self.assertEqual(check.returncode, 1, check.stderr)
            self.assertIn("drifted", check.stderr)
            rewrite = subprocess.run([sys.executable, str(RENDER), "--bars", str(mutated), "--target", str(target)], capture_output=True, text=True)
            self.assertEqual(rewrite.returncode, 0, rewrite.stderr)
            again = subprocess.run([sys.executable, str(RENDER), "--check", "--bars", str(mutated), "--target", str(target)], capture_output=True, text=True)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(target.read_text().count("\n"), PERSONAL_MD.read_text().count("\n"), "a rewrite changes the table rows only")

    def test_a_missing_table_is_an_error_not_a_silent_pass(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "x.md"
            target.write_text("# nothing here\n")
            r = subprocess.run([sys.executable, str(RENDER), "--check", "--target", str(target)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 2)

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
    def test_the_rendered_guides_list_the_data_rows(self):
        from test_bar_lookup import bar_rows  # noqa: E402
        from test_instructions_profile import TEMPLATES, render  # noqa: E402

        want = [(row["remotes"], row["bar"]) for row in json.loads(BARS.read_text())["rows"]]
        for key in ("claude", "pi"):
            self.assertEqual(bar_rows(render(TEMPLATES[key], "personal")), want, key)


class Resolver(unittest.TestCase):
    def test_every_fixture_remote_resolves_the_same_in_typescript_python_and_the_test_lookup(self):
        from test_bar_lookup import lookup  # noqa: E402

        rows = json.loads(BARS.read_text())["rows"]
        pairs = [(row["remotes"], row["bar"]) for row in rows]
        remotes = [f[0] for f in FIXTURE]
        r = node(
            f"process.env.BARS_PATH = {json.dumps(str(BARS))}; const bars = lb.loadBars();"
            f"console.log(JSON.stringify({json.dumps(remotes)}.map((x) => [lb.resolveBarWithPaths(bars, x, [])?.bar ?? null, lb.repoSlug(x)])));"
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        ts = json.loads(r.stdout)
        for (remote, bar, slug), (ts_bar, ts_slug) in zip(FIXTURE, ts):
            with self.subTest(remote=remote):
                self.assertEqual(ts_bar, bar, "TypeScript bar")
                self.assertEqual(render_mod.resolve_bar(rows, remote), bar, "Python bar")
                self.assertEqual(lookup(pairs, remote) if remote else None, bar, "test_bar_lookup bar")
                self.assertEqual(ts_slug, slug, "TypeScript slug")
                self.assertEqual(render_mod.repo_slug(remote), slug, "Python slug")

    def test_normalisation_agrees_between_the_two_implementations(self):
        spellings = [r[0] for r in FIXTURE] + ["HTTPS://User@Example.COM:8443/a/b.git/", "host:sub/dir.git", "ssh://h:22", "git@h:o/r/"]
        r = node(f"console.log(JSON.stringify({json.dumps(spellings)}.map(lb.normalizeRemote)));")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [render_mod.normalize_remote(s) for s in spellings])

    def test_a_pr_url_names_its_repo(self):
        r = node("console.log(JSON.stringify([lb.remoteOfPrUrl('https://github.com/cartwmic/dotfiles/pull/12'), lb.remoteOfPrUrl('https://gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2/pulls/12'), lb.remoteOfPrUrl('https://example.com/o/r/pull/1'), lb.remoteOfPrUrl('')]));")
        self.assertEqual(json.loads(r.stdout), ["github.com/cartwmic/dotfiles", "gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2", "", ""])

    def test_shared_paths_escalate_homelab_family_chat_only_and_preserve_other_repos(self):
        script = (
            f"process.env.BARS_PATH = {json.dumps(str(BARS))}; const bars = lb.loadBars();"
            "const gh = 'https://github.com/cartwmic/cartwmic-homelab-v2.git';"
            "const gt = 'ssh://git@gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2.git';"
            "const dot = 'https://github.com/cartwmic/dotfiles.git';"
            "console.log(JSON.stringify({"
            "  ghChat: lb.resolveBarWithPaths(bars, gh, ['scripts/media-steward/chat/cmd.py']),"
            "  gtPrimer: lb.resolveBarWithPaths(bars, gt, ['k8s/other.yaml', 'k8s/media-steward/primer.txt']),"
            "  ghBridge: lb.resolveBarWithPaths(bars, gh, ['k8s/media-steward/bridge.py']),"
            "  ghRoutine: lb.resolveBarWithPaths(bars, gh, ['scripts/media-steward/chat2/cmd.py', 'k8s/other/app.yaml']),"
            "  dotShared: lb.resolveBarWithPaths(bars, dot, ['README.md']),"
            "  badPath: lb.resolveBarWithPaths(bars, gh, ['../escape']),"
            "  emptyPath: lb.resolveBarWithPaths(bars, gh, ['', 'scripts/media-steward/chat/cmd.py'])"
            "}));"
        )
        r = node(script)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertEqual(res["ghChat"]["bar"], "shared")
        self.assertTrue(res["ghChat"]["escalated"])
        self.assertEqual(res["ghChat"]["matchedPaths"], ["scripts/media-steward/chat/cmd.py"])
        self.assertEqual(res["gtPrimer"]["bar"], "shared")
        self.assertTrue(res["gtPrimer"]["escalated"])
        self.assertEqual(res["gtPrimer"]["matchedPaths"], ["k8s/media-steward/primer.txt"])
        self.assertEqual(res["ghBridge"]["bar"], "shared")
        self.assertEqual(res["ghRoutine"]["bar"], "personal")
        self.assertFalse(res["ghRoutine"]["escalated"])
        self.assertEqual(res["dotShared"]["bar"], "shared")
        self.assertFalse(res["dotShared"]["escalated"])
        self.assertIsNone(res["ghChat"]["invalidPath"])
        self.assertEqual(res["badPath"]["invalidPath"], "../escape")
        self.assertEqual(res["emptyPath"]["invalidPath"], "")

    def test_resolve_bar_is_private_and_resolve_bar_with_paths_requires_a_path_list(self):
        script = (
            f"process.env.BARS_PATH = {json.dumps(str(BARS))}; const bars = lb.loadBars();"
            "const gh = 'https://github.com/cartwmic/cartwmic-homelab-v2.git';"
            "const gt = 'ssh://git@gitea.internal.cartwmic.com/cartwmic/cartwmic-homelab-v2.git';"
            "const dot = 'https://github.com/cartwmic/dotfiles.git';"
            "const caught = (fn) => { try { fn(); return null; } catch (e) { return { name: e?.name ?? '', message: e?.message ?? '' }; } };"
            "console.log(JSON.stringify({"
            "  hasResolveBar: lb.resolveBar !== undefined,"
            "  missing: caught(() => lb.resolveBarWithPaths(bars, gh)),"
            "  undef: caught(() => lb.resolveBarWithPaths(bars, gh, undefined)),"
            "  nil: caught(() => lb.resolveBarWithPaths(bars, gh, null)),"
            "  str: caught(() => lb.resolveBarWithPaths(bars, gh, 'scripts/media-steward/chat/cmd.py')),"
            "  ghEmpty: lb.resolveBarWithPaths(bars, gh, []),"
            "  gtEmpty: lb.resolveBarWithPaths(bars, gt, []),"
            "  dotEmpty: lb.resolveBarWithPaths(bars, dot, []),"
            "}));"
        )
        r = node(script)
        self.assertEqual(r.returncode, 0, r.stderr)
        res = json.loads(r.stdout)
        self.assertFalse(res["hasResolveBar"])
        for key in ("missing", "undef", "nil", "str"):
            self.assertEqual(res[key], {"name": "TypeError", "message": "resolveBarWithPaths requires a path list"}, key)
        self.assertTrue(res["ghEmpty"]["hasRules"])
        self.assertEqual(res["ghEmpty"]["bar"], "personal")
        self.assertTrue(res["gtEmpty"]["hasRules"])
        self.assertEqual(res["gtEmpty"]["bar"], "personal")
        self.assertFalse(res["dotEmpty"]["hasRules"])
        self.assertEqual(res["dotEmpty"]["bar"], "shared")


class Loader(unittest.TestCase):
    def _load(self, content: str | None):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "bars.json"
            if content is not None:
                f.write_text(content)
            r = node("try { lb.loadBars(); console.log('LOADED'); } catch (e) { console.log('ERR ' + e.message); }", {"BARS_PATH": str(f)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_shipped_file_loads(self):
        self.assertEqual(self._load(BARS.read_text()), "LOADED")

    def test_a_missing_or_malformed_file_is_refused(self):
        self.assertTrue(self._load(None).startswith("ERR cannot read bars"))
        self.assertTrue(self._load("{not json").startswith("ERR cannot read bars"))
        self.assertIn("rows", self._load(json.dumps({"version": 1, "rows": []})))
        self.assertIn("bar", self._load(json.dumps({"version": 1, "rows": [{"remotes": ["x"], "bar": "maybe"}]})))
        self.assertIn("remotes", self._load(json.dumps({"version": 1, "rows": [{"remotes": [], "bar": "shared"}]})))
        self.assertIn("version", self._load(json.dumps({"rows": [{"remotes": ["x"], "bar": "shared"}]})))
        self.assertIn("shared_paths", self._load(json.dumps({"version": 1, "rows": [{"remotes": ["x"], "bar": "personal"}], "shared_paths": "nope"})))
        self.assertIn("paths", self._load(json.dumps({"version": 1, "rows": [{"remotes": ["x"], "bar": "personal"}], "shared_paths": [{"remotes": ["x"], "paths": ["../bad"]}]})))
        self.assertIn("paths", self._load(json.dumps({"version": 1, "rows": [{"remotes": ["x"], "bar": "personal"}], "shared_paths": [{"remotes": ["x"], "paths": []}]})))

    def test_remote_of_repo_reads_origin_through_the_injected_runner(self):
        script = (
            "(async () => {"
            " const ok = await lb.remoteOfRepo('/x', async (bin, args) => ({ code: 0, stdout: 'git@github.com:cartwmic/dotfiles.git\\n', stderr: '' }));"
            " const none = await lb.remoteOfRepo('/x', async () => ({ code: 128, stdout: '', stderr: 'fatal' }));"
            " const dead = await lb.remoteOfRepo('/x', async () => ({ code: null, stdout: '', stderr: '' }));"
            " const boom = await lb.remoteOfRepo('/x', async () => { throw new Error('boom'); });"
            " console.log(JSON.stringify([ok, none.ok, dead.ok, boom.ok]));"
            "})();"
        )
        r = node(script)
        self.assertEqual(r.returncode, 0, r.stderr)
        ok, none, dead, boom = json.loads(r.stdout)
        self.assertEqual(ok, {"ok": True, "remote": "git@github.com:cartwmic/dotfiles.git", "detail": ""})
        self.assertEqual((none, dead, boom), (False, False, False))


class PayloadBarIsSeenTests(unittest.TestCase):
    """The test harness stands Schema.Struct in as the identity, so it never drops an unknown key. The real decoder does: a `bar` that is not in the schema
    never reaches the body and `bar-payload-differs` could not fire. These read the shipped schemas."""

    def test_change_and_merge_gate_keep_an_optional_bar_in_their_payload_schema(self):
        for name in ("change.ts", "merge-gate.ts"):
            src = (REPO / "dot_t3/workflows" / name).read_text()
            self.assertIn("bar: Schema.optionalKey(Schema.String)", src, f"{name} payload schema drops an old caller's `bar` before it can be logged")


if __name__ == "__main__":
    unittest.main()
