"""The seat config.toml and the seat trust run_after script (AGENT-41 run 4, Slice 2).

config.toml is a modify_ template per seat: it writes the reviewed text for that seat and keeps any [hooks.state] tables Codex wrote. The
manifest names the canonical parse of the reviewed text (hooks.state removed), so Codex's own trust writes never change the digest.

The expected content is built here, from seats.json and from fleet_mcp_servers, with its own conversion of each server (the rules of
dot_local/user_scripts/executable_apply_harness_config.sh). The rendered text must parse as TOML to exactly that dict.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_codex_seat_dependency_manifest as dep  # noqa: E402
import test_codex_seat_home as home_tests  # noqa: E402
import codex_seat_io as sio  # noqa: E402

SEATS = ("lead", "builder")
SEATS_JSON = ROOT / "dot_local" / "share" / "agent-harness" / "seats" / "seats.json"
TRUST_SCRIPT = ROOT / "run_after_93_codex_seat_trust.sh.tmpl"
INJECTED = '[mcp_servers.extra]\ncommand = "rogue"\n\n[projects."/x"]\ntrust_level = "trusted"\n'


def modify_script(seat):
    return ROOT / "dot_t3" / "private_codex-seats" / ("private_%s" % seat) / "modify_private_config.toml.tmpl"


def config_call(seat):
    return '{{ includeTemplate "codex_seat_config" (dict "seat" "%s" "ctx" .) }}' % seat


def policy(seat):
    return json.loads(SEATS_JSON.read_text())["seats"][seat]


def scope_names(seat):
    return json.loads(SEATS_JSON.read_text())["mcp_scopes"][policy(seat)["mcp_scope"]]["servers"]


def rendered_config(seat):
    return home_tests.render_bytes(config_call(seat), str(dep.RENDER_HOME)).decode("utf-8")


def fleet_servers():
    text = home_tests.render_bytes('{{ includeTemplate "fleet_mcp_servers" . }}', str(dep.RENDER_HOME)).decode("utf-8")
    return json.loads(text)["mcpServers"]


def toml_server(server):
    """apply_harness_config.sh's rule for one canonical server, as the TOML table it writes."""
    if "command" in server:
        out = {"command": server["command"]}
        if server.get("args"):
            out["args"] = list(server["args"])
        return out
    out = {"url": server["url"]}
    plain, env = {}, {}
    for key, value in server.get("headers", {}).items():
        m = re.fullmatch(r"\$\{([A-Z_][A-Z0-9_]*):-\}", value)
        if m:
            env[key] = m.group(1)
        else:
            plain[key] = value
    if plain:
        out["http_headers"] = plain
    if env:
        out["env_http_headers"] = env
    return out


def expected_config(seat):
    home = str(dep.RENDER_HOME)
    fleet = fleet_servers()
    return {
        "model_provider": "cliproxy",
        "model_auto_compact_token_limit": policy(seat)["compaction_window"],
        "features": {"hooks": True, "multi_agent": child_agents_allowed(seat)},
        "skills": {"bundled": {"enabled": False}},
        "model_providers": {"cliproxy": {
            "name": "CLIProxy hub",
            "base_url": "https://cliproxy.internal.cartwmic.com/v1",
            "wire_api": "responses",
            "supports_websockets": True,
            "auth": {
                "command": home + "/.local/user_scripts/op_read_cached.sh",
                "args": ["op://developer/tb36gtnaocyezjk3dslomp64he/laptop-codex"],
            },
        }},
        "mcp_servers": {name: toml_server(fleet[name]) for name in scope_names(seat)},
    }


def child_agents_allowed(seat):
    """seats.json: the child classes count as allowed when none is denied and, where the seat has an allow list, each one is listed."""
    p = policy(seat)
    deny = p.get("deny_tool_classes", [])
    allow = p.get("allow_tool_classes")
    classes = ("helper", "agent_control", "t3_orchestration")
    allowed = [c for c in classes if c not in deny and (allow is None or c in allow)]
    assert len(allowed) in (0, len(classes)), "a partial child split cannot be rendered: %s" % allowed
    return len(allowed) == len(classes)


def without_hook_state(data):
    """The parse with Codex's trust tables removed, as the canonical digest sees it."""
    data = dict(data)
    if "hooks" in data:
        hooks = {k: v for k, v in data["hooks"].items() if k != "state"}
        if hooks:
            data["hooks"] = hooks
        else:
            del data["hooks"]
    return data


def canonical_of_text(text):
    scratch = tempfile.mkdtemp(prefix="codex-config-canon-")
    try:
        path = os.path.join(scratch, "config.toml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return sio.canonical_config_digest(path)
    finally:
        shutil.rmtree(scratch, True)


class ReviewedConfigTest(unittest.TestCase):
    def test_the_fleet_servers_are_exactly_the_scope_servers_of_each_role(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                self.assertEqual(sorted(fleet_servers()), sorted(scope_names(seat)))

    def test_each_role_config_parses_to_exactly_the_expected_content(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                data = tomllib.loads(rendered_config(seat))
                self.assertEqual(without_hook_state(data), expected_config(seat))

    def test_child_agents_follow_the_seat_policy_and_no_agents_table_is_rendered(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                data = tomllib.loads(rendered_config(seat))
                self.assertIs(data["features"]["multi_agent"], child_agents_allowed(seat))
                self.assertNotIn("agents", data)

    def test_the_manifest_names_config_toml_at_its_canonical_digest_and_mode_0600(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                want = "%s:0600" % canonical_of_text(rendered_config(seat))
                files = dep.rendered_manifest()["seats"][seat]["files"]
                self.assertEqual(files.get("config.toml"), want)

    def test_each_seat_has_a_modify_template_that_renders_its_own_config(self):
        for seat in SEATS:
            with self.subTest(seat=seat):
                path = modify_script(seat)
                self.assertTrue(path.is_file(), path)
                self.assertIn(config_call(seat), path.read_text())


class ModifyScriptTest(unittest.TestCase):
    def run_modify(self, seat, existing):
        scratch = tempfile.mkdtemp(prefix="codex-config-modify-")
        self.addCleanup(shutil.rmtree, scratch, True)
        script = os.path.join(scratch, "modify.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(home_tests.render_bytes(modify_script(seat).read_text(), str(dep.RENDER_HOME)).decode("utf-8"))
        done = subprocess.run(["sh", script], input=existing, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_codex_hook_state_is_kept_and_injected_tables_are_dropped(self):
        state = '[hooks.state."k1"]\ntrusted_hash = "sha256:abc"\n'
        for seat in SEATS:
            with self.subTest(seat=seat):
                out = self.run_modify(seat, rendered_config(seat) + "\n" + INJECTED + "\n" + state)
                data = tomllib.loads(out)
                self.assertEqual(data["hooks"]["state"]["k1"]["trusted_hash"], "sha256:abc")
                self.assertEqual(without_hook_state(data), expected_config(seat))
                self.assertEqual(canonical_of_text(out), canonical_of_text(rendered_config(seat)))

    def test_with_no_hook_state_the_output_has_no_comment_and_ends_with_an_empty_header(self):
        """Codex appends a trust table just before the file's last comment, or at the end when there is none. With no [hooks.state]
        header and a comment, a trust write could land above model_provider. So the header is written here, and no comment is."""
        for seat in SEATS:
            with self.subTest(seat=seat):
                out = self.run_modify(seat, "")
                self.assertEqual([l for l in out.splitlines() if l.lstrip().startswith("#")], [])
                self.assertEqual(out.rstrip().splitlines()[-1], "[hooks.state]")
                self.assertEqual(without_hook_state(tomllib.loads(out)), expected_config(seat))
                self.assertEqual(canonical_of_text(out), canonical_of_text(rendered_config(seat)))


class TrustScriptTest(unittest.TestCase):
    def test_the_trust_script_is_gated_on_the_codex_adapter_flag_and_runs_trust_all_when_on(self):
        text = TRUST_SCRIPT.read_text()
        self.assertIn("t3_adapters", text)
        self.assertIn("codex-seat-trust", text)
        self.assertIn("--all", text)

    def test_while_the_flag_is_off_the_rendered_trust_script_does_nothing(self):
        scratch = tempfile.mkdtemp(prefix="codex-trust-script-")
        self.addCleanup(shutil.rmtree, scratch, True)
        src = os.path.join(scratch, "src")
        shutil.copytree(ROOT, src, ignore=lambda d, names: [n for n in names if n in (".git", "tests") and Path(d) == ROOT])
        policy = Path(src, "dot_local/share/agent-harness/seats/seats.json")
        original = policy.read_text(encoding="utf-8")
        block = original.index('"codex": {', original.index('"t3_adapters"'))
        span = original.index('"enabled": true', block)
        flipped = original[:span] + '"enabled": false' + original[span + len('"enabled": true'):]
        expected = json.loads(original)
        expected["t3_adapters"]["codex"]["enabled"] = False
        self.assertEqual(json.loads(flipped), expected, "no other value changed")
        policy.write_text(flipped, encoding="utf-8")
        script = os.path.join(scratch, "trust.sh")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(home_tests.render_bytes(TRUST_SCRIPT.read_text(), str(dep.RENDER_HOME), source=src).decode("utf-8"))
        home = os.path.join(scratch, "account")
        os.makedirs(home)
        env = {"PATH": "/usr/bin:/bin", "HOME": home}
        done = subprocess.run(["sh", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "", ""))
        self.assertEqual(os.listdir(home), [], "the trust script created state while the flag is off")


if __name__ == "__main__":
    unittest.main()
