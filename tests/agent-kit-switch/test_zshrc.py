"""The shell's run-watching helpers called `loop-engine monitor`, which the kit's `workflows` does not have; they were removed at the owner's choice. A run is watched with `workflows show`."""
import unittest
from pathlib import Path

ZSHRC = Path(__file__).resolve().parents[2] / "private_dot_zshrc.tmpl"


class RemovedHelpers(unittest.TestCase):
    def test_the_zshrc_defines_no_loop_engine_monitor_helper(self):
        text = ZSHRC.read_text()
        for word in ("loop-engine-mon", "LOOP_ENGINE_MONITOR_DIR", "loop-engine monitor"):
            with self.subTest(word=word):
                self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
