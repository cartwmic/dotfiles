"""The Codex seat homes and their static manifest, rendered from the source (AGENT-41 run 4, Slice 2).

Chezmoi renders the repository here, as the personal profile on Linux with the hub off, into a scratch home. Every expected value the
launcher will read is checked against that render, never against a home:

- each file digest in the manifest is the sha256 of the bytes the readonly_ source renders for that file, with mode 0444;
- each registration is one hook of the rendered hooks.json: same event, matcher, command and source file;
- the four existing personal hook commands are each installed once, and they are the frozen command templates.

The manifest still names no config.toml and no skills tree, so the launcher's required-file check refuses every seat. The last test
pins that state; when those are rendered it changes with them.
"""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import test_codex_seat_io as sio_tests

sio = sio_tests.sio
core = sio_tests.core

REPO = pathlib.Path(__file__).resolve().parents[2]
SEATS = ("lead", "builder")
MANIFEST_TEMPLATE = "dot_local/share/agent-harness/readonly_codex-seat-manifest.json.tmpl"
HOME_FILES = {
    "hooks.json": "readonly_hooks.json.tmpl",
    "AGENTS.md": "readonly_AGENTS.md.tmpl",
    "seat.lock": "readonly_seat.lock.tmpl",
    "rules/agent-guard.rules": "private_rules/readonly_agent-guard.rules.tmpl",
}
FROZEN_COMMANDS = ("codex_guard_command", "codex_comment_sync_command", "codex_comment_sync_inject_command",
                   "codex_agent_check_stop_command")
# Slice 4 wrappers: the artifact gate through codex-hook-adapter, and the protect hook. Each writes the native deny itself when its program cannot run.
SLICE4_COMMANDS = ("codex_adapter_gate_command", "codex_protect_command")
# The eventName hooks/list reports for each hooks.json event: the mapping the removed diagnostic probe recorded (historical evidence). It is typed
# here, not imported from the template, so the rendered manifest is checked against an independent copy.
HOOK_EVENT_NAMES = {"PreToolUse": "preToolUse", "Stop": "stop", "UserPromptSubmit": "userPromptSubmit"}
# The canonical text an AGENTS.md carries: the shared instructions, the playbook, and the hindsight guide only for a full seat.
HINDSIGHT_GUIDE = "dot_local/share/agent-harness/canonical/instructions/hindsight-guidance.md"
SHARED_INSTRUCTIONS = "dot_local/share/agent-harness/canonical/instructions/AGENTS.md"
CONFIG = "data:\n  profile: personal\n  hub:\n    enabled: false\n"


_RENDER_CACHE = {}


def render_bytes(template_text, home):
    """The bytes chezmoi renders for template_text, as the personal profile on Linux, with the hub off."""
    key = (template_text, str(home))
    if key in _RENDER_CACHE:
        return _RENDER_CACHE[key]
    with tempfile.TemporaryDirectory() as tmp:
        cfg = os.path.join(tmp, "c.yaml")
        with open(cfg, "w", encoding="utf-8") as fh:
            fh.write(CONFIG)
        done = subprocess.run(
            ["chezmoi", "--source", str(REPO), "--config", cfg, "--config-format", "yaml", "--destination", home,
             "execute-template", "--override-data", json.dumps({"chezmoi": {"os": "linux"}})],
            input=template_text.encode("utf-8"), capture_output=True, timeout=180, env=dict(os.environ, HOME=home))
    if done.returncode != 0:
        raise AssertionError(done.stderr.decode("utf-8", "replace"))
    _RENDER_CACHE[key] = done.stdout
    return done.stdout


def source(rel):
    return (REPO / rel).read_text(encoding="utf-8")


def home_source(seat, name):
    return "dot_t3/private_codex-seats/private_%s/%s" % (seat, HOME_FILES[name])


class RenderedSeatHomeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp(prefix="codex-seat-home-render-")
        cls.addClassCleanup(shutil.rmtree, cls.home, True)
        cls.manifest_text = render_bytes(source(MANIFEST_TEMPLATE), cls.home).decode("utf-8")
        cls.manifest = json.loads(cls.manifest_text)
        cls.files = {}
        for seat in SEATS:
            for name in HOME_FILES:
                cls.files[(seat, name)] = render_bytes(source(home_source(seat, name)), cls.home)

    def test_every_manifest_digest_is_the_sha256_of_the_rendered_home_file(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                files = self.manifest["seats"][seat]["files"]
                for name in HOME_FILES:
                    digest = hashlib.sha256(self.files[(seat, name)]).hexdigest()
                    self.assertEqual(files[name], digest + ":0444", name)
                self.assertEqual(files["rules"], "dir:0700")

    def test_the_manifest_is_read_by_the_launcher_loader_for_both_seats(self):
        path = os.path.join(self.home, "codex-seat-manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.manifest_text)
        for seat in SEATS:
            with self.subTest(seat=seat):
                spec = sio.load_seat_spec(path, seat)
                self.assertIsNotNone(spec)
                # Test-edit: Slice 2 adds the skills tree to the manifest (run 4, codex-seat-skills.json); the Slice 1 pin was ["rules"].
                self.assertEqual(spec["trees"], ["rules", "skills"])

    def test_each_registration_is_one_hook_of_the_rendered_hooks_json(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                doc = json.loads(self.files[(seat, "hooks.json")].decode("utf-8"))
                listed = []
                for event in sorted(doc["hooks"]):
                    for group in doc["hooks"][event]:
                        for hook in group["hooks"]:
                            listed.append((HOOK_EVENT_NAMES[event], group.get("matcher"), hook["command"]))
                regs = [(r["event_name"], r.get("matcher"), r["command"]) for r in self.manifest["seats"][seat]["registrations"]]
                self.assertEqual(regs, listed)
                for r in self.manifest["seats"][seat]["registrations"]:
                    self.assertEqual(r["source"], "hooks.json")

    def test_the_agents_file_carries_the_shared_instructions_and_the_playbook(self):
        """Each seat's AGENTS.md is the canonical seat instructions plus its playbook (AGENT-41 run 4, parity). The hindsight guide is in
        the instructions of a full seat (lead) and left out of a worker's (builder), as the Claude seat files do."""
        shared = source(SHARED_INSTRUCTIONS)
        guide = source(HINDSIGHT_GUIDE)
        for seat in SEATS:
            with self.subTest(seat=seat):
                text = self.files[(seat, "AGENTS.md")].decode("utf-8")
                self.assertIn(shared.strip().splitlines()[0], text)
                self.assertIn(shared.strip(), text)
                self.assertIn(source("dot_local/share/agent-harness/seats/%s.md" % seat).strip(), text)
                if seat == "lead":
                    self.assertIn(guide.strip(), text)
                else:
                    self.assertNotIn(guide.strip(), text)

    def test_the_four_existing_personal_hook_commands_are_each_installed_once(self):
        # Test-edit: Slices 4 and the seat guard add commands. Each frozen command still appears exactly once in each seat's hooks file. The
        # file holds those four, the two Slice 4 wrappers and the seat guard (lead: 7 in all). The builder also has the seat stop (8 in all).
        parts = [
            *('%s: {{ includeTemplate %s . | toJson }}' % (json.dumps(name), json.dumps(name)) for name in FROZEN_COMMANDS + SLICE4_COMMANDS),
            *('"guard:%s": {{ includeTemplate "codex_seat_guard_command" (dict "seat" %s) | toJson }}' % (seat, json.dumps(seat)) for seat in SEATS),
            '"stop": {{ includeTemplate "codex_seat_stop_command" . | toJson }}',
        ]
        rendered = json.loads(render_bytes("{" + ", ".join(parts) + "}", self.home).decode("utf-8"))
        frozen = sorted(rendered[name] for name in FROZEN_COMMANDS)
        wrappers = sorted(rendered[name] for name in SLICE4_COMMANDS)
        for seat in SEATS:
            with self.subTest(seat=seat):
                doc = json.loads(self.files[(seat, "hooks.json")].decode("utf-8"))
                installed = sorted(h["command"] for event in doc["hooks"] for g in doc["hooks"][event] for h in g["hooks"])
                guard = rendered["guard:%s" % seat]
                expected = frozen + wrappers + [guard]
                if seat == "builder":
                    expected.append(rendered["stop"])
                for command in frozen:
                    self.assertEqual(installed.count(command), 1)
                self.assertEqual(installed, sorted(expected))
                self.assertEqual(len(installed), len(expected))

    def test_the_seat_guard_and_seat_stop_name_their_literal_seat_and_harness(self):
        # AGENT-41 run 4: the role is literal in each home, so the guard cannot bind to the environment alone.
        for seat in SEATS:
            with self.subTest(seat=seat):
                doc = json.loads(self.files[(seat, "hooks.json")].decode("utf-8"))
                commands = [h["command"] for event in doc["hooks"] for g in doc["hooks"][event] for h in g["hooks"]]
                guards = [c for c in commands if "seat_guard.py" in c]
                self.assertEqual(len(guards), 1)
                self.assertIn('--harness codex --seat %s)' % seat, guards[0])
                stops = [c for c in commands if "seat_stop.py" in c]
                self.assertEqual(len(stops), 1 if seat == "builder" else 0)

    def test_the_shipped_manifest_lists_config_and_skills_for_both_seats(self):
        # Test-edit: this was the Slice 1 pin that config.toml and the skills tree were missing from the manifest. Slice 2 lists them, so the
        # manifest check passes. A seat home that lacks them is still refused at launch (test_codex_seat_io: removed file, removed tree,
        # manifest without skills).
        for seat in SEATS:
            with self.subTest(seat=seat):
                spec = self.manifest["seats"][seat]
                self.assertEqual(core.required_problems(spec["files"], spec["trees"]), ())
                self.assertIn("config.toml", spec["files"])
                self.assertIn("skills", spec["trees"])


if __name__ == "__main__":
    unittest.main()
