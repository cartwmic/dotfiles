"""The rules the SKILL.md of designing-the-smallest-version states in prose, pinned so an edit cannot drop them.
Run: python3 -I tests/designing-the-smallest-version/test_skill_text.py"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402
from work_data import WORK_DATA  # noqa: E402

SKILL_DIR = ROOT / "dot_local/share/agent-harness/canonical/skills/designing-the-smallest-version"
SKILL = (SKILL_DIR / "SKILL.md.tmpl").read_text(encoding="utf-8")


class SecurityRule(unittest.TestCase):
    def test_generic_security_sections_stay_out(self):
        self.assertIn("add no generic security or threat sections", SKILL)

    def test_an_owner_stated_security_requirement_is_a_constraint_the_design_meets(self):
        self.assertIn("A security requirement the owner states", SKILL)
        self.assertIn("is a constraint the design must meet", SKILL)
        self.assertIn("show where the design meets it and the decision that does", SKILL)

    def test_the_old_blanket_ban_is_gone(self):
        self.assertNotIn("add no security or threat sections", SKILL)


class RegisterLabels(unittest.TestCase):
    def test_the_label_is_named_where_the_design_has_a_place_for_it(self):
        self.assertIn("in the `Inputs used` header line of `DESIGN.md` (label, file, commit)", SKILL)
        self.assertIn("Inputs used (given / inferred; with several registers, each one's label, file and commit)", SKILL)  # the header template
        self.assertNotIn("Inputs list of Section 1", SKILL)  # Section 1 is Orientation: it has no Inputs list


class DogfoodPath(unittest.TestCase):
    CHECKLIST = (Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/review-plans/references/review-checklist.md").read_text(encoding="utf-8")

    def test_the_path_names_the_measures_and_the_way_back_for_each_increment(self):
        self.assertIn("switched on for real use when built", SKILL)
        self.assertIn("the number that would change course, and the one command that undoes it", SKILL)
        self.assertIn("An increment never depends on an observation period.", SKILL)
        self.assertIn("measures and where logged, change-course number, undo command, depends on (steps only), parallel?", SKILL)  # the template line

    def test_the_plan_review_checklist_asks_for_the_same_and_not_for_a_rollout_strategy(self):
        self.assertIn("Each step is switched on for real use when built", self.CHECKLIST)
        self.assertNotIn("Rollout and rollback strategy exists", self.CHECKLIST)


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class DesignMatrixProfileIsolation(unittest.TestCase):
    def test_personal_desktop_uses_blood_while_work_and_container_keep_python(self):
        skill_tmpl = (SKILL_DIR / "SKILL.md.tmpl").read_text(encoding="utf-8")
        ref_tmpl = (SKILL_DIR / "references/axiomatic-design.md.tmpl").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix="dmat-skill-") as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("{}\n", encoding="utf-8")
            for label, override, want_skill, forbid_skill, want_ref in (
                ("personal-desktop", {"profile": "personal", "chezmoi": {"os": "linux"}}, "Run `design-matrix TABLE.md", "design_matrix.py", "shown by `design-matrix --help`"),
                ("personal-container", {"profile": "personal", "chezmoi": {"os": "linux"}, "container": {"enabled": True}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix ", "at the head of `scripts/design_matrix.py`"),
                ("work", {**WORK_DATA, "profile": "axon-work-computer", "chezmoi": {"os": "darwin"}}, "Run `python3 <skill-dir>/scripts/design_matrix.py TABLE.md", "`design-matrix ", "at the head of `scripts/design_matrix.py`"),
            ):
                for name, tmpl, want, forbid in (
                    ("SKILL.md", skill_tmpl, want_skill, forbid_skill),
                    ("axiomatic-design.md", ref_tmpl, want_ref, None),
                ):
                    out = subprocess.run(
                        ["chezmoi", "--source", str(ROOT), "--config", str(cfg), "execute-template", "--override-data", json.dumps(override)],
                        input=tmpl, capture_output=True, text=True, check=True, timeout=60,
                    ).stdout
                    self.assertIn(want, out, (label, name))
                    if forbid:
                        self.assertNotIn(forbid, out, (label, name))

        py_rel = ".local/share/agent-harness/canonical/skills/designing-the-smallest-version/scripts/design_matrix.py"
        shim_rel = ".local/bin/design-matrix"
        for label, profile, data, expect_shim in (
            ("personal-desktop", "personal", {"chezmoi": {"os": "linux"}}, True),
            ("personal-container", "personal", {"chezmoi": {"os": "linux"}, "container": {"enabled": True}}, False),
            ("work", "axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}}, False),
        ):
            cm = source_tree.ScratchChezmoi(profile)
            managed = set(cm.run("managed", "--override-data", json.dumps(data), "--path-style=relative", text=True, check=True).stdout.splitlines())
            # Python copy stays in place on every profile so no machine loses design-matrix if Clang 16+ is missing.
            self.assertIn(py_rel, managed, label)
            if expect_shim:
                self.assertIn(shim_rel, managed, label)
            else:
                self.assertNotIn(shim_rel, managed, label)

        # Fallback shim runs design_matrix.py cleanly when no Blood binary is built.
        shim = ROOT / "dot_local/bin/executable_design-matrix"
        self.assertTrue(shim.is_file() and os.access(shim, os.X_OK))
        r_fb = subprocess.run(
            [str(shim), "--help"],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "DESIGN_MATRIX_SCRIPT": str(SKILL_DIR / "scripts/design_matrix.py")},
        )
        self.assertEqual(r_fb.returncode, 0, r_fb.stderr)
        self.assertIn("design_matrix", r_fb.stdout)


if __name__ == "__main__":
    unittest.main()
