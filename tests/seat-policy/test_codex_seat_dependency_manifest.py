"""The deployed files a Codex seat launch depends on, named in the manifest (AGENT-41 run 4).

Build time: the rendered manifest names each role dependency at its deployed path, with the sha256 and mode of the reviewed source.
Launch: the launcher reads that one manifest and checks the files on disk. It never reads the source tree.

A missing dependency, a changed digest, a wrong mode or an extra file in a managed tree refuses the launch. The inventory checks read the
rows of codex-seat-dependencies.json directly: a hook command may run only a listed file, and a listed Python script may import only
listed siblings. Those two are the regression evidence for a missed dependency.
"""
import atexit
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEATS_DIR = ROOT / "dot_local" / "share" / "agent-harness" / "seats"
INVENTORY = SEATS_DIR / "codex-seat-dependencies.json"
MANIFEST_TEMPLATE = ROOT / "dot_local" / "share" / "agent-harness" / "readonly_codex-seat-manifest.json.tmpl"
sys.path.insert(0, str(SEATS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import codex_seat_gate as gate  # noqa: E402
import codex_seat_launch as core  # noqa: E402
import test_codex_seat_home as home_tests  # noqa: E402

RENDER_HOME = Path(tempfile.mkdtemp(prefix="codex-dep-render-"))
atexit.register(shutil.rmtree, str(RENDER_HOME), True)
_RENDERED = {}
# A $HOME path under the hooks or bin directory: what a registered hook command runs.
RUN_PATH = re.compile(r"\$HOME/(\.local/(?:share/agent-harness/hooks/|bin/)[A-Za-z0-9_./-]+)")
# A module a script imports by its bare name: the sibling it needs.
IMPORT = re.compile(r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*)", re.MULTILINE)
# The codex hook command templates, each of which names the scripts a hook runs.
HOOK_TEMPLATES = (
    "codex_guard_command",
    "codex_comment_sync_command",
    "codex_comment_sync_inject_command",
    "codex_agent_check_stop_command",
    "codex_adapter_gate_command",
    "codex_protect_command",
    "codex_seat_guard_command",
    "codex_seat_stop_command",
)


def inventory():
    """The rows of the one inventory, read as the manifest template reads them."""
    return json.loads(INVENTORY.read_text(encoding="utf-8"))["dependencies"]


def role_rows(role):
    return [row for row in inventory() if role in row["roles"]]


def rendered_manifest():
    """The manifest as chezmoi renders it, once for the run, at the scratch account home RENDER_HOME."""
    if "manifest" not in _RENDERED:
        text = MANIFEST_TEMPLATE.read_text()
        _RENDERED["manifest"] = json.loads(home_tests.render_bytes(text, str(RENDER_HOME)))
    return _RENDERED["manifest"]


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def unlisted_hook_runs(texts, installed):
    """Each path a hook command runs that no inventory row installs."""
    problems = set()
    for text in texts:
        for path in RUN_PATH.findall(text):
            if path not in installed:
                problems.add("hook command runs %s, which is not a dependency" % path)
    return sorted(problems)


def sibling_problems(rows, role, root=ROOT):
    """Each sibling module a Python script of the role imports, when some inventory row installs it, must be a row of the same role."""
    everything = {row["installed"] for row in rows}
    mine = {row["installed"] for row in rows if role in row["roles"]}
    problems = set()
    for row in rows:
        if role not in row["roles"] or not row["installed"].endswith(".py"):
            continue
        path = root / row["source"]
        if not path.is_file():
            continue
        folder = row["installed"].rsplit("/", 1)[0]
        for name in IMPORT.findall(path.read_text()):
            target = "%s/%s.py" % (folder, name)
            if target in everything and target not in mine:
                problems.add("missing dependency: %s" % target)
    return sorted(problems)


class LaunchCheckTest(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="codex-dep-manifest-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.seat_home = self.scratch / ".t3" / "codex-seats" / "lead"
        self.seat_home.mkdir(parents=True)

    def deployed(self, rel, body=b"print('ok')\n", mode=0o755):
        path = self.scratch / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        os.chmod(path, mode)
        return path

    def entry(self, path, mode=0o755):
        return "%s:%04o" % (sha256_of(path), mode)

    def manifest_problems(self, files, trees=(), dependencies=()):
        spec = {"files": files, "trees": list(trees), "dependencies": list(dependencies)}
        return gate.manifest_check(spec, str(self.seat_home), str(self.scratch))

    def comment_sync(self):
        rel = ".local/share/agent-harness/hooks/comment_sync_adapter.py"
        return rel, self.deployed(rel)

    def test_a_named_dependency_that_is_on_disk_with_its_digest_and_mode_is_not_refused(self):
        rel, path = self.comment_sync()
        problems = self.manifest_problems({str(path): self.entry(path)})
        self.assertFalse([p for p in problems if "comment_sync_adapter" in p], problems)

    def test_a_missing_hook_script_refuses_the_launch(self):
        rel, path = self.comment_sync()
        files = {str(path): self.entry(path)}
        path.unlink()
        self.assertIn("missing %s" % path, self.manifest_problems(files))

    def test_the_browse_core_is_a_required_dependency_and_a_missing_one_refuses_the_launch(self):
        rel = ".local/share/agent-harness/hooks/browse_only.py"
        path = self.deployed(rel)
        files = {str(path): self.entry(path)}

        def browse_problems(**kw):
            return [p for p in self.manifest_problems(files, dependencies=[rel], **kw) if "browse_only" in p]

        self.assertEqual(browse_problems(), [], "a named browse core on disk with its digest passes this check")
        path.unlink()
        self.assertIn("missing %s" % path, browse_problems())
        self.assertIn("required dependency missing from the manifest: %s" % rel, self.manifest_problems({}, dependencies=[rel]))

    def test_a_changed_digest_refuses_the_launch(self):
        rel, path = self.comment_sync()
        files = {str(path): self.entry(path)}
        path.write_bytes(b"print('changed')\n")
        self.assertIn("digest or mode mismatch %s" % path, self.manifest_problems(files))

    def test_a_wrong_mode_refuses_the_launch(self):
        rel, path = self.comment_sync()
        files = {str(path): self.entry(path, mode=0o755)}
        os.chmod(path, 0o644)
        self.assertIn("digest or mode mismatch %s" % path, self.manifest_problems(files))

    def test_an_extra_file_in_a_managed_tree_refuses_the_launch(self):
        rules = self.seat_home / "rules"
        rules.mkdir()
        os.chmod(rules, 0o700)
        (rules / "extra.rules").write_text("allow\n")
        problems = self.manifest_problems({"rules": "dir:0700"}, trees=["rules"])
        self.assertIn("unexpected file in a managed tree", problems)

    def test_each_dependency_missing_from_the_manifest_refuses_by_its_installed_path(self):
        """The dependency list is the manifest's own (the one inventory, rendered). Each listed path the manifest does not name refuses."""
        for role in ("lead", "builder"):
            rels = [row["installed"] for row in role_rows(role)]
            present = {}
            for rel in rels:
                path = self.deployed(rel)
                present[str(path)] = self.entry(path)
            for rel in rels:
                with self.subTest(role=role, dependency=rel):
                    files = dict(present)
                    del files[str(self.scratch / rel)]
                    problems = self.manifest_problems(files, dependencies=rels)
                    self.assertIn("required dependency missing from the manifest: %s" % rel, problems)

    def test_a_manifest_with_no_dependency_list_refuses_the_launch(self):
        problems = gate.manifest_check({"files": {}, "trees": []}, str(self.seat_home), str(self.scratch))
        self.assertIn("the manifest names no dependency list", problems)


class DeployedListTest(unittest.TestCase):
    def test_the_manifest_dependency_list_is_the_inventory_for_each_role(self):
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                listed = rendered_manifest()["seats"][role]["dependencies"]
                self.assertEqual(sorted(listed), sorted(row["installed"] for row in role_rows(role)))

    def test_the_launcher_keeps_no_dependency_list_of_its_own(self):
        """One inventory: render, preflight and protection all read the same rows. The launcher has no list of its own."""
        self.assertFalse(hasattr(core, "DEPLOYED_DEPENDENCIES"))
        self.assertFalse(hasattr(core, "_COMMON_DEPENDENCIES"))

    def test_the_auth_helper_is_a_named_dependency_of_both_roles(self):
        """The op read helper the private Codex config calls. It is hashed and mode-checked only; no test runs it or reads a credential."""
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                sources = [row["source"] for row in role_rows(role)]
                self.assertIn("dot_local/user_scripts/executable_op_read_cached.sh", sources)
                self.assertIn(".local/user_scripts/op_read_cached.sh", rendered_manifest()["seats"][role]["dependencies"])

    def test_each_seat_launches_through_its_own_wrapper_and_only_the_builder_stops_jobs(self):
        lead = rendered_manifest()["seats"]["lead"]["dependencies"]
        builder = rendered_manifest()["seats"]["builder"]["dependencies"]
        self.assertIn(".local/bin/codex-seat-launch-lead", lead)
        self.assertNotIn(".local/bin/codex-seat-launch-builder", lead)
        self.assertIn(".local/bin/codex-seat-launch-builder", builder)
        self.assertNotIn(".local/bin/codex-seat-launch-lead", builder)
        for installed in (".local/share/agent-harness/seats/seat_stop.py", ".local/share/agent-harness/hooks/stop_running_jobs.py"):
            with self.subTest(dependency=installed):
                self.assertIn(installed, builder)
                self.assertNotIn(installed, lead)


class RenderedManifestTest(unittest.TestCase):
    def expected_for(self, role):
        """Every inventory row for the role, at its deployed path under RENDER_HOME. A template's digest is the sha256 of its own
        rendered bytes, rendered here as the installed file is."""
        out = {}
        for row in role_rows(role):
            source = ROOT / row["source"]
            if row["source"].endswith(".tmpl"):
                digest = hashlib.sha256(home_tests.render_bytes(source.read_text(), str(RENDER_HOME))).hexdigest()
            else:
                digest = sha256_of(source)
            mode = "0755" if os.path.basename(row["source"]).startswith("executable_") else "0644"
            out[os.path.join(str(RENDER_HOME), row["installed"])] = "%s:%s" % (digest, mode)
        return out

    def test_the_rendered_manifest_names_each_dependency_at_its_deployed_path(self):
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                files = rendered_manifest()["seats"][role]["files"]
                actual = {k: v for k, v in files.items() if k.startswith("/")}
                self.assertEqual(actual, self.expected_for(role))

    def test_the_template_dependency_is_named_with_the_digest_of_its_rendered_bytes(self):
        """bash_rules.py.tmpl is a template. Its digest is the sha256 of the bytes chezmoi renders for it, under the same root context."""
        rendered = home_tests.render_bytes((ROOT / "dot_local/share/agent-harness/hooks/bash_rules.py.tmpl").read_text(), str(RENDER_HOME))
        want = "%s:0644" % hashlib.sha256(rendered).hexdigest()
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                files = rendered_manifest()["seats"][role]["files"]
                key = os.path.join(str(RENDER_HOME), ".local/share/agent-harness/hooks/bash_rules.py")
                self.assertEqual(files.get(key), want)
                self.assertIn(".local/share/agent-harness/hooks/bash_rules.py", rendered_manifest()["seats"][role]["dependencies"])


class EveryRowRefusesTest(unittest.TestCase):
    """For every row a role needs: a missing file, a changed digest and a wrong mode each refuse the launch, by the file's deployed path.
    The deployed bytes are the source's own (rendered, for a template) and the digest and mode are the manifest's, so the positive
    control must pass before each mutation."""

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="codex-dep-every-"))
        self.addCleanup(shutil.rmtree, str(self.scratch), True)
        self.seat_home = self.scratch / ".t3" / "codex-seats" / "lead"
        self.seat_home.mkdir(parents=True)

    def deploy(self, role):
        """Write each dependency of the role under the scratch home. Returns the installed names and the manifest entry for each path."""
        manifest = rendered_manifest()["seats"][role]["files"]
        rows = {row["installed"]: row for row in role_rows(role)}
        files = {}
        for installed, row in sorted(rows.items()):
            key = os.path.join(str(RENDER_HOME), installed)
            self.assertIn(key, manifest, "the rendered manifest does not name %s" % installed)
            source = ROOT / row["source"]
            body = home_tests.render_bytes(source.read_text(), str(RENDER_HOME)) if row["source"].endswith(".tmpl") else source.read_bytes()
            path = self.scratch / installed
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            os.chmod(path, int(manifest[key].split(":")[1], 8))
            files[str(path)] = manifest[key]
        return sorted(rows), files

    def test_a_missing_changed_or_wrong_moded_file_refuses_the_launch_for_every_row(self):
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                installed, files = self.deploy(role)

                def check():
                    return gate.manifest_check({"files": files, "trees": [], "dependencies": installed}, str(self.seat_home), str(self.scratch))

                problems = check()
                for path in files:
                    self.assertNotIn("missing %s" % path, problems, "positive control: a deployed file is reported missing")
                    self.assertNotIn("digest or mode mismatch %s" % path, problems, "positive control: a deployed file mismatches")
                for path in sorted(files):
                    original, mode = Path(path).read_bytes(), stat.S_IMODE(os.stat(path).st_mode)
                    cases = (
                        ("missing", lambda p=path: os.unlink(p), "missing %s" % path),
                        ("changed digest", lambda p=path, b=original: Path(p).write_bytes(b + b"# changed\n"),
                         "digest or mode mismatch %s" % path),
                        ("wrong mode", lambda p=path, m=mode: os.chmod(p, m ^ 0o100), "digest or mode mismatch %s" % path),
                    )
                    for label, mutate, want in cases:
                        with self.subTest(dependency=path, case=label):
                            try:
                                mutate()
                                self.assertIn(want, check())
                            finally:
                                Path(path).write_bytes(original)
                                os.chmod(path, mode)


class LoadedByHooksTest(unittest.TestCase):
    """Files the seat hooks load that no import or hook command names: the adapter's gate and inject scripts, the helper commands the
    hooks run by path or bare name, the per-profile files the hook scripts read beside themselves, and every module of the two Python
    packages the hooks load (agent_check and vouch). Found by reading the sources (AGENT-41 run 4 parity trace)."""

    NAMED = (
        "dot_local/share/agent-harness/hooks/gh_surface.py",
        "dot_local/share/agent-harness/hooks/comment_sync_gate.py",
        "dot_local/share/agent-harness/hooks/comment_sync_inject.py",
        "dot_local/bin/executable_comment-sync",
        "dot_local/bin/executable_public-text-check",
        "dot_local/bin/executable_vouch",
        "dot_local/share/agent-harness/hooks/profile.tmpl",
        "dot_local/share/agent-harness/hooks/container.tmpl",
        "dot_local/share/agent-harness/hooks/door.json.tmpl",
        "dot_local/share/agent-harness/coordinator-instance.tmpl",
    )
    PACKAGES = ("dot_local/share/agent-harness/agent_check", "dot_local/share/vouch/vouch")

    def package_sources(self):
        found = []
        for package in self.PACKAGES:
            for path in sorted((ROOT / package).rglob("*.py")):
                if "__pycache__" not in path.parts:
                    found.append(path.relative_to(ROOT).as_posix())
        return found

    def test_each_named_file_and_package_module_is_a_dependency_of_both_roles(self):
        wanted = list(self.NAMED) + self.package_sources()
        self.assertGreater(len(self.package_sources()), 0)
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                listed = [row["source"] for row in role_rows(role)]
                self.assertEqual([source for source in wanted if source not in listed], [])


class InventoryRegressionTest(unittest.TestCase):
    """Regression evidence for a missed dependency: a hook command or a listed script's sibling import that the inventory does not name.
    Both checks read the rows directly. Neither proves a sibling that no row installs at all; see the report."""

    def test_every_script_a_codex_hook_runs_is_a_listed_dependency(self):
        texts = [(ROOT / ".chezmoitemplates" / name).read_text() for name in HOOK_TEMPLATES]
        runs = set()
        for text in texts:
            runs |= set(RUN_PATH.findall(text))
        self.assertIn(".local/share/agent-harness/hooks/comment_sync_adapter.py", runs)
        self.assertIn(".local/bin/agent-check", runs)
        self.assertEqual(unlisted_hook_runs(texts, {row["installed"] for row in inventory()}), [])

    def test_a_hook_that_runs_an_unlisted_script_is_refused(self):
        problems = unlisted_hook_runs(["sh $HOME/.local/share/agent-harness/hooks/not_listed.py"], set())
        self.assertEqual(problems, ["hook command runs .local/share/agent-harness/hooks/not_listed.py, which is not a dependency"])

    def test_every_sibling_a_role_script_imports_is_a_listed_dependency_of_that_role(self):
        for role in ("lead", "builder"):
            with self.subTest(role=role):
                self.assertEqual(sibling_problems(inventory(), role), [])

    def test_an_unlisted_sibling_is_refused_by_its_installed_path(self):
        scratch = Path(tempfile.mkdtemp(prefix="codex-dep-sibling-"))
        self.addCleanup(shutil.rmtree, str(scratch), True)
        for rel, text in (("dot_local/share/agent-harness/hooks/tool_a.py", "import tool_b\n"),
                          ("dot_local/share/agent-harness/hooks/tool_b.py", "x = 1\n")):
            path = scratch / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        rows = [
            {"source": "dot_local/share/agent-harness/hooks/tool_a.py", "installed": ".local/share/agent-harness/hooks/tool_a.py", "roles": ["lead"]},
            {"source": "dot_local/share/agent-harness/hooks/tool_b.py", "installed": ".local/share/agent-harness/hooks/tool_b.py", "roles": ["builder"]},
        ]
        self.assertEqual(sibling_problems(rows, "lead", scratch), ["missing dependency: .local/share/agent-harness/hooks/tool_b.py"])


if __name__ == "__main__":
    unittest.main()
