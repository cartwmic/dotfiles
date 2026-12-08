"""Every harness wiring replays the shared cases.json through its own rendered config.

Each adapter_<harness>.py holds the TestCase classes for one harness (Claude Code, Codex, Cursor, Antigravity); this file only
brings them into one module so `unittest discover` runs them. The Pi extension has its own node test
(dot_pi/private_agent/extensions/browse-only/index.test.ts), which scripts/ci-linux.sh runs.
"""
import importlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

ADAPTER_MODULES = ("adapter_claude", "adapter_codex", "adapter_cursor", "adapter_antigravity")
ROOT = Path(__file__).resolve().parents[2]
# The adapter scripts chezmoi deploys (the Claude, Codex and Pi wirings are a command line or a TypeScript extension, tested above and in index.test.ts).
ADAPTER_SCRIPTS = (
    "dot_cursor/hooks/executable_browse_only_guard.py",
    "dot_local/share/agent-harness/hooks/executable_browse_only_antigravity.py",
)

for _name in ADAPTER_MODULES:
    _module = importlib.import_module(_name)
    for _attr, _value in vars(_module).items():
        if isinstance(_value, type) and issubclass(_value, unittest.TestCase) and _value.__module__ == _name:
            globals()[_attr] = _value
del _name, _module, _attr, _value   # the loop's last class would stay in this module under `_value` and run a second time (every id of it twice)


class EveryAdapterIsLoaded(unittest.TestCase):
    def test_each_adapter_module_contributes_test_classes(self):
        for name in ADAPTER_MODULES:
            module = sys.modules[name]
            classes = [v for v in vars(module).values()
                       if isinstance(v, type) and issubclass(v, unittest.TestCase) and v.__module__ == name]
            self.assertTrue(classes, name + " holds no test class")
            for cls in classes:
                self.assertIs(globals().get(cls.__name__), cls, cls.__name__ + " is not run by this file")


class AdapterScripts(unittest.TestCase):
    def test_each_script_runs_the_shared_hook_and_answers_in_its_harness_shape(self):
        # browse_only_guard (Cursor) and browse_only_antigravity (Antigravity) are replayed over every case by the adapter classes above;
        # this checks the one thing those do not name: each script hands the decision to the shared hook command and imports no rule of its own.
        for rel in ADAPTER_SCRIPTS:
            text = (ROOT / rel).read_text()
            self.assertIn("browse_only_hook.py", text, rel)
            self.assertNotIn("import browse_only", text, rel)
            self.assertIn("--harness", text, rel)


if __name__ == "__main__":
    unittest.main()
