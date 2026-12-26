"""tests/support/source_slice.py: a render from a slice of the source is the same, byte for byte, as a render from the full copy.

Every template a converted suite renders is rendered twice per config, from `source_tree.source()` and from `source_slice.source_for(text)`, and
the output, the exit code and the error text (with the source paths made equal) must match. The configs differ in profile and OS, so a branch a
profile reaches (a `template "x"` inside an `if`) is rendered too. A template that needs a file the slice left out fails here, not in a suite.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_slice  # noqa: E402
import source_tree  # noqa: E402

REPO = source_tree.REPO
# Each template or root file a converted suite renders (see the suite's own call).
RENDERED = [
    ".chezmoiignore",
    ".chezmoitemplates/agent_events_config",
    "Library/LaunchAgents/local.agent-events.plist.tmpl",
    "dot_config/systemd/user/agent-events.service.tmpl",
    "dot_local/bin/executable_agent-events.tmpl",
    "dot_local/bin/executable_agent-traces.tmpl",
    "run_onchange_after_70_agent_events_launchd.sh.tmpl",
    "run_onchange_after_77_agent_events_systemd.sh.tmpl",
    # tests/instructions-profile and tests/t3-hook
    "dot_claude/CLAUDE.md.tmpl",
    "dot_codex/modify_AGENTS.md.tmpl",
    "dot_pi/private_agent/literal_AGENTS.md.tmpl",
    "dot_claude/modify_settings.json.tmpl",
    "dot_cursor/modify_hooks.json.tmpl",
    "dot_local/share/instances/launchd/local.coordinatord.work.plist.tmpl",
    # tests/agent-browser
    "dot_local/share/agent-harness/canonical/mcp/servers.json.tmpl",
    "dot_local/share/agent-harness/canonical/skills/using-browse/SKILL.md.tmpl",
    "run_onchange_after_91_browse_setup.sh.tmpl",
    "run_onchange_after_96_chromium_browse_policy_linux.sh.tmpl",
    "run_onchange_after_96_chromium_1password_linux.sh.tmpl",
    # tests/cursor (and tests/shx, through tests/shx/test_agent_access.py)
    "dot_cursor/rules/agent-harness.mdc.tmpl",
    "dot_local/share/agent-harness/adapters/claude/mcp-secrets.json.tmpl",
    "dot_local/share/agent-harness/canonical/instructions/profile-work.md",
    "dot_local/share/agent-harness/canonical/instructions/axon-playbook.md.tmpl",
    # tests/qmd
    "dot_config/qmd/index.yml.tmpl",
    "Library/LaunchAgents/local.qmd-refresh.plist.tmpl",
    "run_onchange_after_71_qmd_refresh_launchd.sh.tmpl",
    "run_onchange_after_10_mise_bootstrap.sh.tmpl",
    # tests/hub
    "dot_codex/modify_private_config.toml.tmpl",
    "dot_t3/private_userdata/modify_private_settings.json.tmpl",
    # tests/t3-hub (its seat files walk one fixed folder of the source, the canonical skills, through fleet_seat)
    "dot_claude/fleet/mcp.json.tmpl",
    "dot_claude/fleet/mcp-computer.json.tmpl",
    "dot_claude/fleet/mcp-homelab-chat.json.tmpl",
    "dot_claude/fleet/mcp-scout.json.tmpl",
    # tests/kgate
    "run_onchange_after_45_kgate_cluster_files.sh.tmpl",
    "dot_local/bin/executable_kgate.tmpl",
    # tests/session-keepalive
    "Library/LaunchAgents/local.session-keepalive.plist.tmpl",
    "run_onchange_after_79_session_keepalive_launchd.sh.tmpl",
    ".chezmoitemplates/session_keepalive_config",
    # tests/coordinator-pull-main
    "Library/LaunchAgents/local.coordinator-pull-main.plist.tmpl",
    ".chezmoitemplates/coordinator_pull_main_plist",
    "run_onchange_after_92_coordinator_pull_main_launchd.sh.tmpl",
    # tests/axon-playbook
    ".chezmoiexternal.toml",
    "dot_local/share/agent-harness/external-skills/coordinator/symlink_model-fit.tmpl",
    # tests/shx (test_skill.py)
    "dot_local/share/agent-harness/canonical/skills/using-shartifacts/SKILL.md.tmpl",
    # tests/reading-review (test_skill.py)
    "dot_local/share/agent-harness/canonical/skills/reading-review/SKILL.md.tmpl",
    # tests/computer-use-seat
    "dot_local/share/agent-harness/canonical/skills/using-computer/SKILL.md.tmpl",
    "dot_claude/fleet/seat-computer.json.tmpl",
    # tests/rustdesk (the before-the-fix helper is a test file)
    "dot_local/user_scripts/executable_configure_rustdesk_client.sh.tmpl",
    "run_onchange_after_61_configure_rustdesk_client.sh.tmpl",
    "dot_local/user_scripts/executable_configure_rustdesk.sh.tmpl",
    "tests/rustdesk/configure_rustdesk-before.sh.tmpl",
    "run_onchange_after_60_configure_rustdesk.sh.tmpl",
    # tests/lead-turn-end and tests/stop-running-jobs (the seat files walk the canonical skills, as in tests/t3-hub)
    "dot_claude/fleet/seat-builder.json.tmpl",
    "dot_claude/fleet/seat-lead.json.tmpl",
    "dot_claude/fleet/seat-planner.json.tmpl",
    "dot_claude/fleet/seat-reviewer.json.tmpl",
    "dot_claude/fleet/seat-scout.json.tmpl",
    "dot_claude/fleet/seat-coordinator.json.tmpl",
    "dot_pi/private_agent/extensions/lead-turn-end/config.json.tmpl",
    # tests/pi-mcp-lazy and tests/pi-settings-render
    "dot_local/share/pi-mcp-lazy/servers.list.tmpl",
    ".chezmoitemplates/pi_settings_desired",
    "dot_pi/private_agent/private_models.json.tmpl",
    "dot_local/bin/private_executable_pi.tmpl",
    # tests/instances
    "run_after_75_instances_reconcile.sh.tmpl",
    # tests/mistakes-report
    ".chezmoitemplates/mistakes_report_config",
    # tests/agent-desktop
    "run_onchange_after_66_agent_desktop_macos.sh.tmpl",
    # tests/agent-host
    "private_dot_ssh/modify_private_authorized_keys.tmpl",
    # tests/agent-kill-guard and tests/profiles
    "dot_codex/modify_hooks.json.tmpl",
    "run_after_90_codex_hook_trust.sh.tmpl",
    "dot_local/share/agent-harness/hooks/door.json.tmpl",
    # tests/leak-guard (the gh wrapper installer reads the lib folder through joinPath .chezmoi.sourceDir)
    "run_onchange_after_47_install-gh-wrapper.sh.tmpl",
    # tests/t3-pin
    "run_onchange_after_05_container_tools.sh.tmpl",
    # tests/heavy-gate
    "Library/LaunchAgents/local.heavy-gate-watchdog.plist.tmpl",
    "run_onchange_after_72_heavy_gate_watchdog_launchd.sh.tmpl",
    "run_onchange_after_73_heavy_gate_watchdog_systemd.sh.tmpl",
]
# The local data keys the work profile requires (placeholders), so the work render gets past require_work_data.
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "test-gateway-ref",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "test-devportal-ref"}
CONFIGS = [
    ("personal", {}),
    ("axon-work-computer", {**WORK_DATA, "chezmoi": {"os": "darwin"}, "agentEvents": {"enabled": True, "machine": "m", "endpoint": "https://x.example/v1/metrics"}}),
    ("termux", {"chezmoi": {"os": "android"}}),
]


def render(source, text, profile, override, home):
    cfg = Path(home) / "chezmoi.yaml"
    cfg.write_text("data:\n  profile: %s\n" % profile)
    r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "--destination", str(Path(home) / "dest"),
                        "execute-template", "--override-data", json.dumps(override)],
                       input=text, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    return r.returncode, r.stdout.replace(str(source), "SRC"), r.stderr.replace(str(source), "SRC")   # a template that prints the source folder prints its own root


ARG_TEXT_MAX = 96 * 1024   # Linux refuses one argument over 128 KiB (MAX_ARG_STRLEN); a longer text goes through stdin
SEP = "\x1e@@source-slice-test@@\x1e"   # a template of its own between the others: it renders as itself, and no template here prints it


def render_all(source, texts, profile, override, home):
    """Every text from one source, as few chezmoi calls as it takes (each text an argument, SEP between): the full copy is the same for
    every template, so one call per config stands for one per template. A call that fails is split in two and each half tried again, so
    a template that fails on its own is rendered alone and compared with its own exit code and error."""
    if len(texts) == 1:
        return [render(source, texts[0], profile, override, home)]
    big = [i for i, t in enumerate(texts) if len(t.encode()) > ARG_TEXT_MAX]
    if big:   # too long for one argument: render it on its own, through stdin
        i = big[0]
        return (render_all(source, texts[:i], profile, override, home) if i else []) + [render(source, texts[i], profile, override, home)] + \
            (render_all(source, texts[i + 1:], profile, override, home) if i + 1 < len(texts) else [])
    cfg = Path(home) / "chezmoi.yaml"
    cfg.write_text("data:\n  profile: %s\n" % profile)
    args = [a for t in texts for a in (t, SEP)][:-1]
    r = subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "--destination", str(Path(home) / "dest"),
                        "execute-template", "--override-data", json.dumps(override), "--", *args],
                       capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=120)
    outs = r.stdout.split(SEP)
    if r.returncode == 0 and len(outs) == len(texts):
        return [(0, o.replace(str(source), "SRC"), r.stderr.replace(str(source), "SRC")) for o in outs]
    half = len(texts) // 2
    return render_all(source, texts[:half], profile, override, home) + render_all(source, texts[half:], profile, override, home)


class SourceSliceTest(unittest.TestCase):
    def test_every_rendered_template_renders_the_same_from_the_slice_in_every_config(self):
        full = source_tree.source()
        texts = [(REPO / rel).read_text() for rel in RENDERED]
        # Templates that reach the same files share one slice, so each slice renders its templates in one call (render_all), as the full
        # copy does. A text that walks the tree gets the full copy itself: it matches by construction, so it is not rendered twice.
        groups = {}
        for i, text in enumerate(texts):
            groups.setdefault(source_slice.source_for(text), []).append(i)
        groups.pop(full, None)
        for profile, extra in CONFIGS:
            override = {"profile": profile, **extra}
            with tempfile.TemporaryDirectory() as home:   # one home per config: a render prints paths under it, so both sides need the same one
                from_slice = {}
                for root, idx in groups.items():   # slices are cheap to render, so a failing template is found here, by splitting
                    from_slice.update(zip(idx, render_all(root, [texts[i] for i in idx], profile, override, home)))
                # The full copy is dear (every template folder file, each call): the texts that rendered on their slice go in one call, and
                # each one that failed there is rendered alone once. If the one call fails anyway (a slice that renders what the full copy
                # cannot), render_all splits it, and the comparison below names the template.
                ok_idx = [i for i in sorted(from_slice) if from_slice[i][0] == 0]
                from_full = dict(zip(ok_idx, render_all(full, [texts[i] for i in ok_idx], profile, override, home) if ok_idx else []))
                from_full.update((i, render(full, texts[i], profile, override, home)) for i in sorted(from_slice) if i not in from_full)
                for i in sorted(from_slice):
                    with self.subTest(template=RENDERED[i], profile=profile):
                        self.assertEqual(from_slice[i], from_full[i])

    def test_a_slice_holds_the_special_files_the_stand_in_externals_and_only_the_templates_the_text_reaches(self):
        text = (REPO / "Library/LaunchAgents/local.agent-events.plist.tmpl").read_text()
        root = source_slice.source_for(text)
        names = sorted(p.name for p in root.iterdir())
        self.assertEqual(names, [".chezmoidata.toml", ".chezmoiexternal.toml", ".chezmoiignore", ".chezmoiremove", ".chezmoitemplates"])
        self.assertEqual(sorted(p.name for p in (root / ".chezmoitemplates").iterdir()), ["agent_events_config", "agent_host_config", "agent_kit_config"])

    def test_a_slice_carries_the_stand_in_externals_never_the_real_file(self):
        root = source_slice.source_for("{{ .profile }}")
        text = (root / source_tree.EXTERNALS).read_text()
        self.assertEqual((root / source_tree.EXTERNALS).read_text(), (source_tree.source() / source_tree.EXTERNALS).read_text())
        self.assertEqual(re.findall(r'url\s*=\s*"https?://', text), [], "no archive URL may point at the network")
        self.assertIn("file://", text)

    def test_the_same_files_make_one_slice(self):
        self.assertEqual(source_slice.source_for("{{ .profile }}"), source_slice.source_for("{{ .chezmoi.os }}"))

    def test_a_text_that_walks_the_source_tree_gets_the_full_copy(self):
        for text in ('{{ joinPath .chezmoi.sourceDir "x" }}', '{{ .chezmoi.workingTree }}', '{{ template "x" . }}{{ .chezmoi.sourceFile }}'):
            self.assertEqual(source_slice.source_for(text), source_tree.source(), text)

    def test_a_walk_of_one_fixed_folder_keeps_that_folder_and_nothing_else_of_the_tree(self):
        folder = "dot_local/share/agent-harness/canonical/skills"
        root = source_slice.source_for('{{ range glob (joinPath .chezmoi.sourceDir "%s" "*/SKILL.md") }}{{ . }}{{ end }}' % folder)
        self.assertNotEqual(root, source_tree.source())
        want = sorted(str(p.relative_to(REPO)) for p in (REPO / folder).rglob("*") if p.is_file() or p.is_symlink())
        self.assertEqual(sorted(str(p.relative_to(root)) for p in (root / folder).rglob("*") if p.is_file() or p.is_symlink()), want)
        self.assertFalse((root / "dot_local/bin").exists(), "only the walked folder comes along")
        two = source_slice.source_for('{{ joinPath .chezmoi.sourceDir "%s" }}{{ joinPath $.chezmoi.sourceDir "dot_local/share/agent-harness/hooks" }}' % folder)
        self.assertNotEqual(two, source_tree.source(), "two fixed folders are both kept")
        self.assertTrue((two / folder).is_dir() and (two / "dot_local/share/agent-harness/hooks").is_dir())
        for text in ('{{ joinPath .chezmoi.sourceDir "%s" }}{{ .chezmoi.sourceDir }}' % folder,   # a second, open use of the source folder
                     '{{ joinPath .chezmoi.sourceDir "../outside" }}', '{{ joinPath .chezmoi.sourceDir ".git" }}'):
            self.assertEqual(source_slice.source_for(text), source_tree.source(), text)

    def test_a_text_that_includes_the_externals_file_reads_the_stand_in(self):
        root = source_slice.source_for('{{ include ".chezmoiexternal.toml" }}')
        self.assertEqual((root / source_tree.EXTERNALS).read_text(), source_tree.externals_file().read_text())

    def test_a_template_reached_through_another_is_kept(self):
        files = source_slice.closure('{{ template "agent_events_config" . }}')
        self.assertIn(".chezmoitemplates/agent_events_config", files)
        self.assertIn(".chezmoitemplates/agent_host_config", files)

    def test_a_tmpl_file_run_by_includeTemplate_brings_the_templates_it_calls(self):
        files = source_slice.closure('{{ includeTemplate "dot_local/share/agent-harness/canonical/instructions/axon-playbook.md.tmpl" . }}')
        self.assertIn(".chezmoitemplates/require_work_data", files)

    def test_a_file_the_text_includes_by_path_is_kept(self):
        files = source_slice.closure('{{ include "dot_config/mise/config.toml" }}')
        self.assertEqual(files, {"dot_config/mise/config.toml"})

    def test_keep_adds_a_source_file(self):
        root = source_slice.source_for("{{ .profile }}", keep=["dot_zshenv.tmpl"])
        self.assertTrue((root / "dot_zshenv.tmpl").is_file())

    def test_each_call_gets_its_own_answer_so_keep_and_changes_do_not_carry_over(self):
        """closure works a text out once per process: a later call still gets only what the text reaches."""
        text = '{{ include "dot_config/mise/config.toml" }}'
        source_slice.source_for(text, keep=["dot_zshenv.tmpl"])
        files = source_slice.closure(text)
        self.assertEqual(files, {"dot_config/mise/config.toml"})
        files.add("dot_zshenv.tmpl")
        self.assertEqual(source_slice.closure(text), {"dot_config/mise/config.toml"})

    def test_apply_source_includes_kept_files_and_ignore_templates_without_full_tree(self):
        if os.environ.get("CI_OLD_SUITE") == "1":
            self.assertEqual(source_slice.apply_source("dot_codex/modify_private_config.toml.tmpl"), source_slice.source_tree.source())
        env = {k: v for k, v in os.environ.items() if k != "CI_OLD_SUITE"}
        r = subprocess.run(
            [sys.executable, "-c",
             "import json, sys; sys.path.insert(0, %r); import source_slice; "
             "s = source_slice.apply_source('dot_codex/modify_private_config.toml.tmpl'); "
             "print(json.dumps({"
             "'sliced': s != source_slice.source_tree.source(), "
             "'kept': (s / 'dot_codex/modify_private_config.toml.tmpl').is_file(), "
             "'ignore': (s / '.chezmoiignore').is_file(), "
             "'tmpl': (s / '.chezmoitemplates/t3_hub').is_file(), "
             "'tests': (s / 'tests').exists()}))" % str(Path(__file__).resolve().parent)],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"sliced": True, "kept": True, "ignore": True, "tmpl": True, "tests": False})

    def test_apply_source_expands_directories_and_includes_their_template_dependencies(self):
        env = {k: v for k, v in os.environ.items() if k != "CI_OLD_SUITE"}
        r = subprocess.run(
            [sys.executable, "-c",
             "import json, sys; sys.path.insert(0, %r); import source_slice; "
             "s = source_slice.apply_source('dot_claude/fleet'); "
             "print(json.dumps({"
             "'sliced': s != source_slice.source_tree.source(), "
             "'seat': (s / 'dot_claude/fleet/seat-lead.json.tmpl').is_file(), "
             "'tmpl': (s / '.chezmoitemplates/fleet_seat').is_file(), "
             "'tests': (s / 'tests').exists()}))" % str(Path(__file__).resolve().parent)],
            capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"sliced": True, "seat": True, "tmpl": True, "tests": False})


if __name__ == "__main__":
    unittest.main()
