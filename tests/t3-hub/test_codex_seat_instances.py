"""AGENT-41 run 4, Slice 2: the dedicated Codex instances for lead and builder, projected offline.

The personal T3 settings scripts (modify_private_settings.json.tmpl and modify_client-settings.json.tmpl) are rendered and run over
scratch input. Nothing here touches the live ~/.t3, starts T3, or calls a provider. The flag is flipped only in a scratch copy of the
source, through flip_codex(), which asserts that no other byte of seats.json changed.

Instance ids: seat-<seat>-codex (t3_adapters.codex.instance_pattern). Cleanup-only legacy ids: codex-seat-<seat> (legacy_prefix), owned
so an upgrade deletes them, never wanted.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "support"))
import old_suite  # noqa: E402
import source_slice  # noqa: E402

POLICY_REL = "dot_local/share/agent-harness/seats/seats.json"
SEATS = ["lead", "builder", "planner", "reviewer", "scout", "computer"]
DEDICATED = {"lead", "builder"}
ADVERTISED = json.loads((REPO / "tests/t3-hub/fixtures/driver-models/codex.json").read_text(encoding="utf-8"))["models"]


def flip_codex(root, src=REPO):
    """A scratch copy of the source with only t3_adapters.codex.enabled turned on. The edit is one textual span: every other byte of
    seats.json is the shipped byte."""
    src = Path(src)
    shutil.copytree(src, root, symlinks=True, ignore=lambda d, names: [n for n in names if n in (".git", "tests") and Path(d) == src])
    policy = root / POLICY_REL
    original = policy.read_text(encoding="utf-8")
    block = original.index('"codex": {', original.index('"t3_adapters"'))
    span = original.index('"enabled": false', block)
    assert original[block + len('"codex": {'):span].strip() == "", "enabled must be codex's first key, with nothing before it"
    flipped = original[:span] + '"enabled": true' + original[span + len('"enabled": false'):]
    policy.unlink(missing_ok=True)
    policy.write_text(flipped, encoding="utf-8")
    assert json.loads(flipped)["t3_adapters"]["codex"]["enabled"] is True
    return root


def render(source, home, name, profile="personal", os_name="linux"):
    """The template `name` under dot_t3/private_userdata, rendered from `source` with HOME=home (so .chezmoi.homeDir is home)."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "c.yaml"
        cfg.write_text("data:\n  profile: %s\n  hub:\n    enabled: false\n" % profile, encoding="utf-8")
        tpl = (Path(source) / "dot_t3/private_userdata" / name).read_text(encoding="utf-8")
        r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "execute-template", "--override-data",
                            json.dumps({"chezmoi": {"os": os_name}})],
                           input=tpl, capture_output=True, text=True, timeout=300, env=dict(os.environ, HOME=str(home)))
        assert r.returncode == 0, r.stderr
        return r.stdout


def run_script(script, text):
    """Run a rendered modify script over `text`, executed directly as chezmoi runs it, and return what it writes."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "modify.sh"
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        r = subprocess.run([str(path)], input=text, capture_output=True, text=True, timeout=120,
                           env=dict(os.environ, HOME="/nonexistent-home-for-test"))
        assert r.returncode == 0, r.stderr
        return r.stdout


def want_of(script):
    return json.loads(re.search(r"(?m)^WANT='(.*)'$", script).group(1))


def owned_of(script):
    return json.loads(re.search(r"(?m)^OWNED='(.*)'$", script).group(1))


def pref_want_of(script):
    return json.loads(re.search(r"(?m)^WANT_PREFS='(.*)'$", script).group(1))


class Projection(unittest.TestCase):
    """Renders once per class: the source with the flag on (scratch) and the shipped source (off)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        if old_suite.OLD:
            off_src = REPO
            cls.on_src = flip_codex(cls.tmp / "on")
        else:
            settings_tpl = (REPO / "dot_t3/private_userdata/modify_private_settings.json.tmpl").read_text(encoding="utf-8")
            client_tpl = (REPO / "dot_t3/private_userdata/modify_client-settings.json.tmpl").read_text(encoding="utf-8")
            off_src = source_slice.source_for(
                settings_tpl,
                client_tpl,
                keep=("dot_t3/private_userdata/modify_private_settings.json.tmpl", "dot_t3/private_userdata/modify_client-settings.json.tmpl"),
            )
            cls.on_src = flip_codex(cls.tmp / "on", src=off_src)
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        cls.on = render(cls.on_src, cls.home, "modify_private_settings.json.tmpl")
        cls.off = render(off_src, cls.home, "modify_private_settings.json.tmpl")
        cls.on_prefs = render(cls.on_src, cls.home, "modify_client-settings.json.tmpl")
        cls.off_prefs = render(off_src, cls.home, "modify_client-settings.json.tmpl")

    def test_flag_on_wants_exactly_the_two_dedicated_instances(self):
        want = want_of(self.on)
        self.assertEqual(sorted(k for k in want if k.endswith("-codex")), ["seat-builder-codex", "seat-lead-codex"])
        self.assertEqual([k for k in want if k.startswith("codex-seat-")], [], "legacy ids are never wanted")

    def test_each_dedicated_instance_carries_both_seat_names_an_absolute_home_and_its_wrapper(self):
        want = want_of(self.on)
        home = str(self.home)
        for seat in sorted(DEDICATED):
            entry = want["seat-%s-codex" % seat]
            self.assertEqual((entry["driver"], entry["enabled"]), ("codex", True), seat)
            self.assertEqual(entry["environment"], [
                {"name": "T3_SEAT", "value": seat, "sensitive": False},
                {"name": "COORDINATOR_SEAT", "value": seat, "sensitive": False},
                {"name": "CODEX_HOME", "value": "%s/.t3/codex-seats/%s" % (home, seat), "sensitive": False},
            ], seat)
            self.assertEqual(entry["config"], {"setupMode": "existing", "binaryPath": "%s/.local/bin/codex-seat-launch-%s" % (home, seat)}, seat)
            self.assertNotIn("launchArgs", entry["config"], "no argument override may reach the launcher")

    def test_no_codex_instance_is_wanted_for_the_other_seats_or_the_coordinator(self):
        want = want_of(self.on)
        for seat in set(SEATS) - DEDICATED:
            self.assertNotIn("seat-%s-codex" % seat, want, seat)
        self.assertNotIn("seat-coordinator-codex", want)

    def test_flag_off_wants_no_codex_instance_and_owns_new_ids_for_lead_and_builder_only(self):
        """Only lead and builder own a dedicated id, so an entry for any other seat (seat-reviewer-codex) is not ours to remove. Every known
        seat's legacy codex-seat-<seat> id is owned, so an upgrade cleans it up."""
        self.assertEqual([k for k in want_of(self.off) if "codex" in k], [])
        owned = owned_of(self.off)
        for seat in DEDICATED:
            self.assertIn("seat-%s-codex" % seat, owned, seat)
        for seat in set(SEATS) - DEDICATED:
            self.assertNotIn("seat-%s-codex" % seat, owned, seat)
        self.assertNotIn("seat-coordinator-codex", owned)
        for seat in SEATS:
            self.assertIn("codex-seat-%s" % seat, owned, seat)

    def test_stale_legacy_and_dedicated_entries_are_removed_on_an_apply_with_the_flag_off(self):
        stale = {"providerInstances": {
            "codex-seat-lead": {"driver": "codex", "enabled": True, "environment": [{"name": "T3_SEAT", "value": "lead", "sensitive": False}]},
            "seat-lead-codex": {"driver": "codex", "enabled": True},
            "seat-lead": {"driver": "claudeAgent", "enabled": True},
            "my-tool": {"driver": "pi", "enabled": True, "displayName": "kept by hand"},
        }}
        out = json.loads(run_script(self.off, json.dumps(stale)))
        self.assertNotIn("codex-seat-lead", out["providerInstances"])
        self.assertNotIn("seat-lead-codex", out["providerInstances"])
        # The Claude seat instances are rewritten to the template's values on every apply, so they equal the flag-off render.
        self.assertEqual(out["providerInstances"]["seat-lead"], want_of(self.off)["seat-lead"], "a Claude seat is rendered, not copied")
        self.assertEqual(out["providerInstances"]["my-tool"], stale["providerInstances"]["my-tool"], "an entry this template does not own is kept")

    def test_a_user_entry_for_a_codex_seat_that_is_not_dedicated_survives_every_apply(self):
        """seat-reviewer-codex and seat-planner-codex are not owned by this template under either flag, so a hand-made entry under them is
        kept by the instance script and by the picker script, flag on or off."""
        user = {"providerInstances": {
            "seat-reviewer-codex": {"driver": "codex", "enabled": True, "displayName": "by hand"},
            "seat-planner-codex": {"driver": "codex", "enabled": False, "displayName": "by hand"},
        }}
        for label, script in (("on", self.on), ("off", self.off)):
            with self.subTest(flag=label):
                out = json.loads(run_script(script, json.dumps(user)))
                for key in ("seat-reviewer-codex", "seat-planner-codex"):
                    self.assertEqual(out["providerInstances"][key], user["providerInstances"][key], key)
        picker = {"providerModelPreferences": {"seat-reviewer-codex": {"hiddenModels": ["x"], "modelOrder": []}}}
        for label, script in (("on", self.on_prefs), ("off", self.off_prefs)):
            with self.subTest(picker=label):
                out = json.loads(run_script(script, json.dumps(picker)))
                self.assertEqual(out.get("providerModelPreferences", {}).get("seat-reviewer-codex"), {"hiddenModels": ["x"], "modelOrder": []})

    def test_flag_on_second_apply_is_byte_identical(self):
        once = run_script(self.on, json.dumps({"providerInstances": {}}))
        self.assertEqual(run_script(self.on, once), once)

    def test_flag_on_writes_the_same_unrelated_entries_as_flag_off(self):
        seed = json.dumps({"providerInstances": {
            "coordinator": {"driver": "claudeAgent", "enabled": True, "displayName": "Claude (coordinator)"},
            "my-tool": {"driver": "pi", "enabled": True, "displayName": "kept by hand"},
        }})
        on, off = json.loads(run_script(self.on, seed)), json.loads(run_script(self.off, seed))
        for key in ("coordinator", "my-tool"):
            self.assertEqual(on["providerInstances"][key], off["providerInstances"][key], key)

    def test_the_client_settings_hide_every_advertised_model_on_each_dedicated_instance(self):
        prefs = pref_want_of(self.on_prefs)
        for seat in sorted(DEDICATED):
            self.assertEqual(sorted(prefs["seat-%s-codex" % seat]["hiddenModels"]), sorted(ADVERTISED), seat)
            self.assertIn("gpt-6.3-astra", prefs["seat-%s-codex" % seat]["hiddenModels"], "Astra is hidden too")
        self.assertEqual([k for k in prefs if k.endswith("-codex") and k not in ("seat-lead-codex", "seat-builder-codex")], [])

    def test_the_client_settings_remove_legacy_picker_metadata_on_an_upgrade(self):
        legacy = json.dumps({"providerModelPreferences": {"codex-seat-builder": {"hiddenModels": ["gpt-6.2-sol"], "modelOrder": []},
                                                          "claude-hub": {"hiddenModels": [], "modelOrder": []}}})
        out = json.loads(run_script(self.off_prefs, legacy))
        self.assertNotIn("codex-seat-builder", out.get("providerModelPreferences", {}))
        self.assertIn("claude-hub", out["providerModelPreferences"], "an unrelated entry is kept")

    def test_the_wrapper_and_home_are_absolute_paths_with_no_trailing_slash(self):
        want = want_of(self.on)
        for seat in DEDICATED:
            entry = want["seat-%s-codex" % seat]
            home = entry["environment"][2]["value"]
            self.assertTrue(home.startswith("/") and not home.endswith("/"), home)
            self.assertTrue(entry["config"]["binaryPath"].startswith("/") and not entry["config"]["binaryPath"].endswith("/"))


if __name__ == "__main__":
    unittest.main()
