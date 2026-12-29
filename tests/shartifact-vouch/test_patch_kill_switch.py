"""Pure in-process unit tests for shartifact_vouch_gate.patch_targets_kill_switch."""
import importlib.util
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/hooks/shartifact_vouch_gate.py"
_SPEC = importlib.util.spec_from_file_location("shartifact_vouch_gate_pure", GATE)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


class PatchKillSwitchPure(unittest.TestCase):
    def test_add_update_and_move_headers_targeting_switch_are_detected(self):
        for patch in (
            "*** Begin Patch\n*** Add File: ~/.config/agent-harness/disable-shartifact-vouch\n+\n*** End Patch\n",
            "*** Begin Patch\r\n*** Update File: /tmp/disable-shartifact-vouch\r\n*** End Patch\r\n",
            "*** Begin Patch\n*** Update File: /tmp/a\n*** Move to: /tmp/disable-shartifact-vouch\n*** End Patch\n",
            "*** Begin Patch\n*** Add File: /tmp/disable-shartifact-vouch/\n+\n*** End Patch\n",
        ):
            with self.subTest(patch=patch):
                self.assertTrue(_MOD.patch_targets_kill_switch(patch))

    def test_delete_body_mentions_other_files_and_non_strings_pass(self):
        for patch in (
            "*** Begin Patch\n*** Delete File: /tmp/disable-shartifact-vouch\n*** End Patch\n",
            "*** Begin Patch\n*** Add File: /tmp/notes.md\n+disable-shartifact-vouch\n*** End Patch\n",
            "",
            None,
            ["not", "a", "string"],
        ):
            with self.subTest(patch=patch):
                self.assertFalse(_MOD.patch_targets_kill_switch(patch))


if __name__ == "__main__":
    unittest.main()
