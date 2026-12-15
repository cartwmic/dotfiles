"""The seat skills tree (AGENT-41 run 4, Slice 2): every keep-list skill of a role is a real copy in the seat home, and the manifest names
each of its files with a digest and mode. Canonical skills are digested from their sources at render time; the two external skills
(statechart, omarchy) carry per-file digests reviewed in the inventory, derived from the pinned external trees by the build script.

A keep-list name with no source fails the build (scripts/codex-seat-skills-build.py). A missing external tree leaves that skill
absent from the seat home, and the manifest then refuses the launch.
"""
import atexit
import functools
import hashlib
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_codex_seat_dependency_manifest as dep  # noqa: E402
import test_codex_seat_home as home_tests  # noqa: E402
import codex_seat_gate as gate  # noqa: E402

BUILD = ROOT / "scripts" / "codex-seat-skills-build.py"
INVENTORY = ROOT / "dot_local" / "share" / "agent-harness" / "seats" / "codex-seat-skills.json"
SEATS_JSON = ROOT / "dot_local" / "share" / "agent-harness" / "seats" / "seats.json"
CANONICAL = ROOT / "dot_local" / "share" / "agent-harness" / "canonical" / "skills"
COPY_SCRIPT = ROOT / "run_after_92_codex_seat_skills.sh.tmpl"
SEATS = ("lead", "builder")


def load_build():
    spec = importlib.util.spec_from_file_location("codex_seat_skills_build", BUILD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def keep_names(seat):
    return json.loads(SEATS_JSON.read_text())["seats"][seat]["skills"]["keep"]


def inventory():
    return json.loads(INVENTORY.read_text())["skills"]


def rendered_source_bytes(source):
    path = ROOT / source
    if source.endswith(".tmpl"):
        return home_tests.render_bytes(path.read_text(), str(dep.RENDER_HOME))
    return path.read_bytes()


def canonical_source(entry, name, rel):
    """The repo path a canonical file is read from: its recorded source, or the default when its name is unchanged."""
    return entry["sources"].get(rel, "dot_local/share/agent-harness/canonical/skills/%s/%s" % (name, rel))


def deploy_canonical(entry, name, tree):
    """Write one canonical skill under tree/<name> as chezmoi deploys it: rendered bytes, pinned modes, empty folders included."""
    for rel in entry["dirs"]:
        (tree / name / rel).mkdir(parents=True, exist_ok=True)
    for rel in entry["files"]:
        target = tree / name / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(rendered_source_bytes(canonical_source(entry, name, rel)))
        os.chmod(target, 0o755 if rel in entry["executable"] else 0o644)


class GeneratorTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp(prefix="codex-skills-repo-"))
        self.addCleanup(shutil.rmtree, self.repo, True)
        base = self.repo / "dot_local" / "share" / "agent-harness" / "canonical" / "skills" / "alpha"
        (base / "scripts").mkdir(parents=True)
        (base / "SKILL.md").write_text("# alpha\n")
        (base / "scripts" / "executable_run.sh").write_text("#!/bin/sh\n")
        (base / "notes.md.tmpl").write_text("{{ 1 }}\n")

    def test_a_canonical_skill_becomes_dirs_files_and_sources_with_mapped_names_and_modes(self):
        build = load_build()
        skill = build.canonical_skill(self.repo, "alpha")
        self.assertEqual(skill["dirs"], ["scripts"])
        self.assertEqual(sorted(skill["files"]), ["SKILL.md", "notes.md", "scripts/run.sh"])
        self.assertEqual(skill["executable"], ["scripts/run.sh"], "SKILL.md must stay 0444; only executable_ is 0555")
        self.assertEqual(skill["sources"], {
            "notes.md": "dot_local/share/agent-harness/canonical/skills/alpha/notes.md.tmpl",
            "scripts/run.sh": "dot_local/share/agent-harness/canonical/skills/alpha/scripts/executable_run.sh",
        })

    def test_two_source_files_that_install_under_one_name_refuse_the_build(self):
        build = load_build()
        (self.repo / "dot_local" / "share" / "agent-harness" / "canonical" / "skills" / "alpha" / "scripts" / "run.sh").write_text("x\n")
        with self.assertRaises(build.BuildError) as raised:
            build.canonical_skill(self.repo, "alpha")
        self.assertIn("two source files install as scripts/run.sh", str(raised.exception))

    def test_a_keep_name_with_no_source_refuses_the_build(self):
        build = load_build()
        with self.assertRaises(build.BuildError) as raised:
            build.inventory(self.repo, ["alpha", "ghost"])
        self.assertIn("ghost", str(raised.exception))

    def test_the_external_skills_are_pinned_to_their_reviewed_tree_digests(self):
        build = load_build()
        for name, pin in build.EXTERNAL_PINS.items():
            with self.subTest(skill=name):
                self.assertEqual(inventory()[name]["tree_sha256"], pin)


class CommittedInventoryTest(unittest.TestCase):
    def test_every_keep_list_name_of_both_roles_has_an_inventory_entry(self):
        for seat in SEATS:
            for name in keep_names(seat):
                with self.subTest(seat=seat, skill=name):
                    self.assertIn(name, inventory())

    def test_the_canonical_skills_match_a_fresh_build_from_the_repo(self):
        build = load_build()
        for name, entry in inventory().items():
            if entry["source"] != "canonical":
                continue
            with self.subTest(skill=name):
                self.assertEqual(entry, build.canonical_skill(ROOT, name))

    def test_the_inventory_says_which_external_root_each_external_skill_is_copied_from(self):
        for name in ("statechart", "omarchy"):
            with self.subTest(skill=name):
                self.assertEqual(inventory()[name]["source"], "external")
                self.assertTrue(inventory()[name]["root"].startswith(("/", ".local/")), inventory()[name]["root"])


class ManifestSkillsTest(unittest.TestCase):
    def test_the_manifest_names_the_skills_tree_and_every_keep_list_file_with_digest_and_mode(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                files = dep.rendered_manifest()["seats"][seat]["files"]
                self.assertEqual(files.get("skills"), "dir:0700")
                self.assertIn("skills", dep.rendered_manifest()["seats"][seat]["trees"])
                for name in keep_names(seat):
                    entry = inventory()[name]
                    self.assertEqual(files.get("skills/%s" % name), "dir:0700")
                    for rel in entry["dirs"]:
                        self.assertEqual(files.get("skills/%s/%s" % (name, rel)), "dir:0700", rel)
                    for rel, sha in entry["files"].items():
                        key = "skills/%s/%s" % (name, rel)
                        mode = "0555" if rel in entry["executable"] else "0444"
                        if entry["source"] == "external":
                            want = "%s:%s" % (sha, mode)
                        else:
                            want = "%s:%s" % (hashlib.sha256(rendered_source_bytes(canonical_source(entry, name, rel))).hexdigest(), mode)
                        self.assertEqual(files.get(key), want, key)

    def test_a_missing_external_skill_directory_refuses_the_launch(self):
        """Missing external input blocks the affected launch: with the statechart directory absent, the manifest check reports it."""
        seat = "lead"
        files = dep.rendered_manifest()["seats"][seat]["files"]
        spec_files = {k: v for k, v in files.items() if k.startswith("skills/") or k == "skills"}
        scratch = Path(tempfile.mkdtemp(prefix="codex-skills-missing-"))
        self.addCleanup(shutil.rmtree, scratch, True)
        seat_home = scratch / ".t3" / "codex-seats" / seat
        (seat_home / "skills").mkdir(parents=True)
        os.chmod(seat_home / "skills", 0o700)
        problems = gate.manifest_check({"files": spec_files, "trees": ["skills"], "dependencies": []}, str(seat_home), str(scratch))
        self.assertTrue(any("skills/statechart" in p for p in problems), problems[:5])


class CopyScriptTest(unittest.TestCase):
    def test_the_copy_script_installs_each_canonical_keep_skill_so_the_manifest_accepts_it(self):
        scratch = Path(tempfile.mkdtemp(prefix="codex-skills-copy-"))
        self.addCleanup(shutil.rmtree, scratch, True)
        home = scratch / "account"
        deployed = home / ".local" / "share" / "agent-harness" / "canonical" / "skills"
        for seat in SEATS:
            for name in keep_names(seat):
                entry = inventory()[name]
                if entry["source"] != "canonical":
                    continue
                deploy_canonical(entry, name, deployed)
        script = scratch / "copy.sh"
        script.write_text(full_copy_script())
        done = subprocess.run(["sh", str(script)], env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        for seat in SEATS:
            with self.subTest(seat=seat):
                seat_home = home / ".t3" / "codex-seats" / seat
                full = dep.rendered_manifest()["seats"][seat]["files"]
                canonical_names = {n for n in keep_names(seat) if inventory()[n]["source"] == "canonical"}
                canonical = {k: v for k, v in full.items()
                             if k == "skills" or (k.startswith("skills/") and k.split("/")[1] in canonical_names)}
                problems = gate.manifest_check({"files": canonical, "trees": ["skills"], "dependencies": []},
                                               str(seat_home), str(home))
                bad = [p for p in problems if not p.startswith("required ") and p != "the manifest names no dependency list"]
                self.assertEqual(bad, [], bad[:5])
        # Test-edit: this drops an assertIn on the copy script's wording. The kgate pod and the scratch home have no statechart root, so the
        # skill must be absent and the full manifest must name it. Stdout wording is not a contract.
        seat_home = home / ".t3" / "codex-seats" / "lead"
        self.assertFalse((seat_home / "skills" / "statechart").exists(), "statechart was copied with no external root")
        full = {"files": dep.rendered_manifest()["seats"]["lead"]["files"], "trees": ["skills"], "dependencies": []}
        problems = gate.manifest_check(full, str(seat_home), str(home))
        self.assertTrue(any("skills/statechart" in p for p in problems), problems[:5])


@functools.cache
def deployed_canonical():
    """The canonical skills as chezmoi deploys them (rendered templates, pinned modes), built once; each scratch account copies it."""
    tree = Path(tempfile.mkdtemp(prefix="codex-skills-deployed-"))
    atexit.register(shutil.rmtree, str(tree), True)
    for seat in SEATS:
        for name in keep_names(seat):
            entry = inventory()[name]
            if entry["source"] == "canonical":
                deploy_canonical(entry, name, tree)
    return tree


@functools.cache
def shipped_copy_script():
    """The copy script as the repo renders it: the Codex flag is off there, so no copy work is in the text."""
    return home_tests.render_bytes(COPY_SCRIPT.read_text(), str(dep.RENDER_HOME)).decode("utf-8")


@functools.cache
def full_copy_script():
    """The copy script with the Codex flag on, so its work is in the text. The flag is set in a scratch seats.json; the repo's stays off."""
    return copy_script_with_lead_keep(tuple(keep_names("lead")))


@functools.cache
def copy_script_with_lead_keep(names):
    """The copy script rendered with the Codex flag on and the lead's keep list set to `names`. The scratch source holds only the seat list
    (edited), the inventory and the container template, so the repo itself is not changed."""
    src = Path(tempfile.mkdtemp(prefix="codex-skills-keep-"))
    atexit.register(shutil.rmtree, str(src), True)
    doc = json.loads(SEATS_JSON.read_text())
    doc["seats"]["lead"]["skills"]["keep"] = list(names)
    doc["t3_adapters"]["codex"]["enabled"] = True
    seats_dir = src / "dot_local" / "share" / "agent-harness" / "seats"
    seats_dir.mkdir(parents=True)
    (seats_dir / "seats.json").write_text(json.dumps(doc))
    shutil.copy(INVENTORY, seats_dir / "codex-seat-skills.json")
    (src / ".chezmoitemplates").mkdir()
    shutil.copy(ROOT / ".chezmoitemplates" / "container", src / ".chezmoitemplates" / "container")
    cfg_dir = Path(tempfile.mkdtemp(prefix="codex-skills-cfg-"))
    atexit.register(shutil.rmtree, str(cfg_dir), True)
    cfg = cfg_dir / "c.yaml"
    cfg.write_text(home_tests.CONFIG, encoding="utf-8")
    done = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                           "--destination", str(dep.RENDER_HOME), "execute-template", "--override-data",
                           json.dumps({"chezmoi": {"os": "linux"}})],
                          input=COPY_SCRIPT.read_text().encode("utf-8"), capture_output=True, timeout=180,
                          env=dict(os.environ, HOME=str(dep.RENDER_HOME)))
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    return done.stdout.decode("utf-8")


def snapshot(root):
    """Every path under root, and root itself, with mode, mtime, size and whether it is a symlink."""
    root = Path(root)
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath, name)
            st = os.lstat(path)
            out[path.relative_to(root).as_posix()] = (stat.S_IMODE(st.st_mode), st.st_mtime_ns, st.st_size, stat.S_ISLNK(st.st_mode))
    st = os.lstat(root)
    out["."] = (stat.S_IMODE(st.st_mode), st.st_mtime_ns, st.st_size, False)
    return out


class CopyScriptFlagTest(unittest.TestCase):
    """run_after_92 honours t3_adapters.codex.enabled as run_after_93 does. The shipped flag is off: the rendered script carries no copy work, and
    a full apply on an account with the canonical skills writes nothing. With the flag on, the work is in the text and runs. No test changes the repo's flag."""

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="codex-skills-flag-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.home = self.scratch / "account"
        shutil.copytree(deployed_canonical(), self.home / ".local" / "share" / "agent-harness" / "canonical" / "skills")

    def run_script(self, text):
        script = self.scratch / "copy.sh"
        script.write_text(text, encoding="utf-8")
        return subprocess.run(["sh", str(script)], env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)},
                              capture_output=True, text=True, timeout=300)

    def test_the_shipped_flag_is_off(self):
        self.assertFalse(json.loads(SEATS_JSON.read_text())["t3_adapters"]["codex"]["enabled"])

    def test_flag_off_renders_no_copy_work_and_a_full_apply_writes_nothing(self):
        shipped = shipped_copy_script()
        self.assertNotIn("python3 -I", shipped)
        self.assertNotIn("CODEX_SKILLS", shipped)
        before = snapshot(self.home)
        done = self.run_script(shipped)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.home / ".t3").exists(), "a full apply with the flag off created the seat homes")
        self.assertEqual(snapshot(self.home), before)

    def test_flag_on_renders_the_copy_work_and_it_installs_the_keep_list(self):
        enabled = full_copy_script()
        self.assertIn("python3 -I", enabled)
        done = self.run_script(enabled)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((self.home / ".t3" / "codex-seats" / "lead" / "skills").is_dir())


class CopyScriptGuardTest(unittest.TestCase):
    """The copy script checks every path it may write before it changes anything, removes a skill that leaves the keep list, and writes
    nothing when nothing changed (AGENT-41 run 4, skills)."""

    def setUp(self):
        self.scratch = Path(tempfile.mkdtemp(prefix="codex-skills-guard-"))
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.home = self.scratch / "account"
        shutil.copytree(deployed_canonical(), self.home / ".local" / "share" / "agent-harness" / "canonical" / "skills")
        self.seat = self.home / ".t3" / "codex-seats" / "lead"
        self.canonical = [n for n in keep_names("lead") if inventory()[n]["source"] == "canonical"]
        self.assertGreaterEqual(len(self.canonical), 2)
        done = self.run_script(full_copy_script())
        self.assertEqual(done.returncode, 0, done.stderr)

    def run_script(self, text, cwd=None):
        script = self.scratch / "copy.sh"
        script.write_text(text, encoding="utf-8")
        return subprocess.run(["sh", str(script)], env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)},
                              capture_output=True, text=True, timeout=300, cwd=cwd)

    def plant_outside(self):
        outside = self.scratch / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep me\n")
        os.utime(sentinel, ns=(1, 1))
        os.chmod(outside, 0o755)
        return outside, sentinel

    def test_a_symlink_at_the_skills_folder_refuses_and_touches_nothing_outside_the_tree(self):
        shutil.rmtree(self.home / ".t3")
        self.seat.mkdir(parents=True)
        outside, sentinel = self.plant_outside()
        before = snapshot(outside)
        (self.seat / "skills").symlink_to(outside, target_is_directory=True)
        done = self.run_script(full_copy_script())
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("refused", done.stderr)
        self.assertEqual(snapshot(outside), before, "the copy script changed a path outside the seat tree")
        self.assertEqual(sentinel.read_text(), "keep me\n")
        self.assertFalse((self.home / ".t3" / "codex-seats" / "builder").exists(), "the builder home was made before the refusal")

    def test_a_symlink_below_a_skill_refuses_and_touches_nothing_outside_the_tree(self):
        name, rel = next((n, d) for n in self.canonical for d in inventory()[n]["dirs"])
        link = self.seat / "skills" / name / rel
        shutil.rmtree(link)
        outside, _ = self.plant_outside()
        before = snapshot(outside)
        link.symlink_to(outside, target_is_directory=True)
        done = self.run_script(full_copy_script())
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn("refused", done.stderr)
        self.assertEqual(snapshot(outside), before, "the copy script wrote through a symlink below a skill")

    def test_a_symlink_in_unrelated_session_data_neither_refuses_nor_changes_anything(self):
        """Only the managed skill folders and their parents are checked. A symlink in session data under the seat is not a reason to refuse."""
        outside, sentinel = self.plant_outside()
        before = snapshot(outside)
        sessions = self.seat / "sessions"
        sessions.mkdir()
        (sessions / "link-to-outside").symlink_to(outside, target_is_directory=True)
        (sessions / "file-link").symlink_to(sentinel)
        done = self.run_script(full_copy_script())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(snapshot(outside), before, "the copy script changed a path outside the seat tree")
        self.assertEqual(sentinel.read_text(), "keep me\n")
        self.assertTrue((sessions / "link-to-outside").is_symlink(), "the session link was removed")
        self.assertTrue((sessions / "file-link").is_symlink(), "the session file link was removed")

    def test_a_skill_that_leaves_the_keep_list_is_removed_and_the_seat_files_are_kept(self):
        keep_one, dropped = self.canonical[0], self.canonical[1]
        config = self.seat / "config.toml"
        config.write_text('model_provider = "cliproxy"\n\n[hooks.state."hook-a"]\ntrusted_hash = "sha256:abc"\n')
        os.utime(config, ns=(2, 2))
        hooks = self.seat / "hooks.json"
        hooks.write_text("{}\n")
        os.utime(hooks, ns=(3, 3))
        done = self.run_script(copy_script_with_lead_keep((keep_one,)))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.seat / "skills" / dropped).exists(), "a skill no longer in the keep list is still in the seat home")
        self.assertTrue((self.seat / "skills" / keep_one).is_dir())
        self.assertEqual(config.read_text(), 'model_provider = "cliproxy"\n\n[hooks.state."hook-a"]\ntrusted_hash = "sha256:abc"\n')
        self.assertEqual(os.lstat(config).st_mtime_ns, 2)
        self.assertEqual(os.lstat(hooks).st_mtime_ns, 3)

    def test_a_second_run_with_nothing_changed_writes_nothing(self):
        tree = self.home / ".t3" / "codex-seats"
        before = snapshot(tree)
        done = self.run_script(full_copy_script())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(snapshot(tree), before, "a second run with the same keep list changed the seat homes")
        keep_one = self.canonical[0]
        self.assertEqual(self.run_script(copy_script_with_lead_keep((keep_one,))).returncode, 0)
        before = snapshot(tree)
        done = self.run_script(copy_script_with_lead_keep((keep_one,)))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(snapshot(tree), before, "a second run with the narrowed keep list changed the seat homes")

    def test_a_name_with_a_newline_is_removed_whole_and_nothing_else_is_touched(self):
        """A file name may hold a newline. Split at the newline, "stale\\nvictim" becomes "stale" and "victim": the second half is a
        path relative to the working directory. The run starts in a scratch folder whose only file is the sentinel victim, so a
        split would delete that sentinel and nothing real. Correct: the whole name goes, and only managed skill paths are touched."""
        keep_one = self.canonical[0]
        cwd = self.scratch / "cwd"
        cwd.mkdir()
        victim = cwd / "victim"
        victim.write_text("cwd sentinel\n")
        stale = self.seat / "skills" / keep_one / "stale\nvictim"
        stale.write_text("stale\n")
        notes = self.seat / "skills" / "notes"
        notes.mkdir()
        (notes / "keep\nvictim").write_text("not a managed skill\n")
        unrelated = self.home / "unrelated" / "sentinel.txt"
        unrelated.parent.mkdir()
        unrelated.write_text("unrelated\n")
        done = self.run_script(full_copy_script(), cwd=str(cwd))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(os.path.lexists(stale), "the stale newline-named file was not removed by its whole name")
        self.assertEqual(victim.read_text(), "cwd sentinel\n", "a split name deleted a file outside the skill")
        self.assertEqual((notes / "keep\nvictim").read_text(), "not a managed skill\n", "a folder that is not a managed skill was touched")
        self.assertEqual(unrelated.read_text(), "unrelated\n")
        self.assertTrue((self.seat / "skills" / keep_one).is_dir())


if __name__ == "__main__":
    unittest.main()
