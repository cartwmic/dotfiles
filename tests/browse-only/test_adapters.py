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

for _name in ADAPTER_MODULES:
    _module = importlib.import_module(_name)
    for _attr, _value in vars(_module).items():
        if isinstance(_value, type) and issubclass(_value, unittest.TestCase) and _value.__module__ == _name:
            globals()[_attr] = _value


class EveryAdapterIsLoaded(unittest.TestCase):
    def test_each_adapter_module_contributes_test_classes(self):
        for name in ADAPTER_MODULES:
            module = sys.modules[name]
            classes = [v for v in vars(module).values()
                       if isinstance(v, type) and issubclass(v, unittest.TestCase) and v.__module__ == name]
            self.assertTrue(classes, name + " holds no test class")
            for cls in classes:
                self.assertIs(globals().get(cls.__name__), cls, cls.__name__ + " is not run by this file")


if __name__ == "__main__":
    unittest.main()
