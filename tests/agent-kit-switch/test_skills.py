"""The four Loop Engine skills choose their text by `agent_kit_config.enabled`: the kit's words where the kit is on, the Rust engine's where it is not (the work profile; personal with the kit off fails the render, tests/agent-kit).

The real chezmoi renders the real source into a throwaway HOME (files only, no run script, no network). The raw texts are in
.chezmoitemplates/skill-texts/<skill>/*.kit.md and *.rust.md.

    python3 -m unittest discover -s tests/agent-kit-switch -v
"""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402  (the source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)

SKILLS = ".local/share/agent-harness/canonical/skills"
TEXTS = REPO / ".chezmoitemplates/skill-texts"
# deployed file -> (text folder, text name)
FILES = {
    SKILLS + "/using-loop-engine/SKILL.md": ("using-loop-engine", "SKILL"),
    SKILLS + "/using-loop-engine/references/agent-usage.md": ("using-loop-engine", "agent-usage"),
    SKILLS + "/using-lean-change-provider/SKILL.md": ("using-lean-change-provider", "SKILL"),
    SKILLS + "/using-lean-change-provider/references/README.md": ("using-lean-change-provider", "README"),
    SKILLS + "/coordinating-loop-engine/SKILL.md": ("coordinating-loop-engine", "SKILL"),
}
KIT_COMMANDS = {"start", "event", "append", "terminate", "show", "history", "read", "list"}
RUST_HEADING = "## Runs still on the Rust engine"
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def render(profile, enabled=None, extra=""):
    """The five files, rendered for a profile; `enabled` sets agentKit.enabled (None leaves the profile's default)."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    data = "data:\n  profile: %s\n%s" % (profile, extra)
    if enabled is not None:
        data += "  agentKit:\n    enabled: %s\n" % ("true" if enabled else "false")
    (root / "chezmoi.yaml").write_text(data)
    home = root / "home"
    targets = [home / rel for rel in FILES]
    for t in targets:
        t.parent.mkdir(parents=True, exist_ok=True)
    run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                          "apply", "--exclude=scripts,externals", *map(str, targets)],
                         capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=300)
    assert run.returncode == 0, run.stderr
    return tmp, {rel: (home / rel).read_text() for rel in FILES}


def text(folder, name, kind):
    return (TEXTS / folder / ("%s.%s.md" % (name, kind))).read_text()


class Choice(unittest.TestCase):
    def check(self, profile, enabled, kind, extra=""):
        tmp, files = render(profile, enabled, extra)
        self.addCleanup(tmp.cleanup)
        for rel, (folder, name) in FILES.items():
            with self.subTest(rel):
                self.assertEqual(files[rel], text(folder, name, kind))

    def test_personal_gets_the_kits_words(self):
        self.check("personal", None, "kit")

    def test_the_work_profile_gets_the_rust_texts_byte_for_byte(self):
        self.check("axon-work-computer", None, "rust", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))


class PolicyDocument(unittest.TestCase):
    """The policy-document skill stays on the Rust engine (the kit refuses its program); on personal it also says so."""
    PATH = SKILLS + "/using-policy-document-provider/SKILL.md"

    def render(self, profile, extra=""):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n%s" % (profile, extra))
        target = root / "home" / self.PATH
        target.parent.mkdir(parents=True)
        run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(root / "home"),
                              "apply", "--exclude=scripts,externals", str(target)], capture_output=True, text=True, env=source_tree.chezmoi_env(root / "home"), timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr)
        return target.read_text()

    def test_personal_adds_one_paragraph_to_the_work_text(self):
        work = self.render("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
        personal = self.render("personal")
        self.assertNotIn("stay on the Rust engine", work)
        paragraph = next(p for p in personal.split("\n\n") if "stay on the Rust engine" in p)
        self.assertEqual(personal.replace(paragraph + "\n\n", ""), work)
        self.assertIn("capture` is not supported", paragraph)


class KitWords(unittest.TestCase):
    """What an agent on the kit is taught is what the kit has: every `workflows` line names a kit command, the dropped words appear only as a statement that they are gone."""

    def kit_texts(self):
        return {p: p.read_text() for p in sorted(TEXTS.glob("*/*.kit.md"))}

    def outside_rust_section(self, body):
        return body.split(RUST_HEADING)[0]

    def test_there_is_a_kit_text_for_each_deployed_file(self):
        self.assertEqual(sorted(p.name for p in TEXTS.glob("*/*.kit.md")), sorted("%s.kit.md" % n for _, n in FILES.values()))

    def test_every_workflows_command_line_names_a_kit_command(self):
        line = re.compile(r"^\s*(?:run-and-wake -- sh -c ')?workflows(?: --database \S+| --config \S+)* (\S+)", re.M)
        for path, body in self.kit_texts().items():
            for word in line.findall(self.outside_rust_section(body)):
                with self.subTest(path=path.name, word=word):
                    self.assertIn(word, KIT_COMMANDS)

    def test_no_loop_engine_command_line_outside_the_rust_section(self):
        for path, body in self.kit_texts().items():
            with self.subTest(path=path.name):
                self.assertEqual(re.findall(r"^\s*loop-engine .*$", self.outside_rust_section(body), re.M), [])

    def test_no_old_flag_or_answer_field_outside_the_rust_section(self):
        for path, body in self.kit_texts().items():
            # the two lines that say what is gone name the old words on purpose
            kit = "\n".join(l for l in self.outside_rust_section(body).split("\n") if "There is no `monitor`" not in l and "result.run.id` is gone" not in l)
            for old in ("--json ", "result.run.id", "--compact", "--advice-exception", "--kind delta", "--id RECORD", "@/abs"):
                with self.subTest(path=path.name, old=old):
                    self.assertNotIn(old, kit)

    def test_the_look_first_rule_is_taught_as_the_installed_kit_enforces_it(self):
        for name in ("using-loop-engine/SKILL.kit.md", "using-lean-change-provider/SKILL.kit.md", "using-loop-engine/agent-usage.kit.md"):
            body = (TEXTS / name).read_text()
            with self.subTest(name):
                self.assertIn("run-not-observed", body)
                self.assertNotIn("does not refuse", body)
                self.assertRegex(body, r"--view status`.{0,80}(is not a look|does not count)")
        loop = (TEXTS / "using-loop-engine/SKILL.kit.md").read_text()
        self.assertIn("A completed `event` or `terminate` clears the look", loop)
        self.assertIn("An `append` does not clear it", loop)

    def test_the_nested_runs_steps_look_at_a_run_before_each_write_to_it(self):
        body = (TEXTS / "using-loop-engine/agent-usage.kit.md").read_text()
        block = re.search(r"### Link records.*?```sh\n(.*?)```", body, re.S).group(1).strip().split("\n")
        seen = set()
        for line in block:
            run = line.split()[2]
            if line.startswith("workflows show "):
                seen.add(run)
            else:
                with self.subTest(line=line[:60]):
                    self.assertIn(run, seen)
        replace = re.search(r"- \*\*Replace\.\*\*.*", body).group(0)
        self.assertRegex(replace, r"[Rr]un `show` on the parent.*then append a `child-run` record")

    def test_a_revise_is_followed_by_a_look_before_the_new_intent_is_written(self):
        body = (TEXTS / "using-lean-change-provider/SKILL.kit.md").read_text()
        self.assertRegex(body, r"request `revise`,\s+run `show`[^.]*, write `intent-2`")

    def test_timeout_ms_is_taught_with_its_default_and_its_refusals(self):
        loop = (TEXTS / "using-loop-engine/SKILL.kit.md").read_text()
        for word in ("--timeout-ms MS", "30000", "host-timeout", "invalid-timeout"):
            with self.subTest(word):
                self.assertIn(word, self.outside_rust_section(loop))

    def test_run_id_is_only_on_start_lines(self):
        for path, body in self.kit_texts().items():
            for line in self.outside_rust_section(body).split("\n"):
                if "--run-id" in line and "workflows" in line:
                    with self.subTest(path=path.name, line=line[:70]):
                        self.assertRegex(line, r"workflows (--\S+ \S+ )*start ")

    def test_the_rust_section_holds_the_old_commands_word_for_word(self):
        body = (TEXTS / "using-loop-engine/SKILL.kit.md").read_text().split(RUST_HEADING)[1]
        for old in ("loop-engine --json --config /absolute/providers.toml start lean-change @/absolute/profile.json \"change\"",
                    "loop-engine monitor --run RUN --database /absolute/loop.db --json --attention-seconds 300",
                    "loop-engine --json show RUN --view full", "loop-engine --json --database /absolute/loop.db reclaim [--apply]"):
            with self.subTest(old=old):
                self.assertIn(old, body)


if __name__ == "__main__":
    unittest.main()
