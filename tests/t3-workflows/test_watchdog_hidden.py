"""Verify watchdog-scan skips hidden_at workstreams alongside closed_at and done."""
import unittest

from harness_lib import run_harness


class WatchdogHiddenWorkstreams(unittest.TestCase):
    def test_hidden_at_skips_parked_workstream(self):
        run_harness("watchdog-hidden-at", r"""
const {holdSnapshot} = globals.__loadHarnessFile('workflow_clients/watchdog-scan.ts');
const at = Date.parse('2026-12-01T00:00:00Z');
const now = at + 3600000;
const base = {
  name: 'work',
  id: 1,
  pane: 't3:x',
  parked_at: new Date(at).toISOString(),
  status: 'parked',
  parked_why: 'waiting',
};
same([...holdSnapshot([base], '', now, {}).threads], ['x'], 'visible parked workstream stays held');
same([...holdSnapshot([{...base, hidden_at: '2026-12-01T00:10:00Z'}], '', now, {}).threads], [], 'hidden_at skips workstream');
same([...holdSnapshot([{...base, hidden_at: '2026-12-01T00:10:00Z'}], '', now, {}).heldItems], [], 'hidden_at omits heldItem');
same([...holdSnapshot([{...base, hidden_at: '   '}], '', now, {}).threads], ['x'], 'blank hidden_at stays held');
same([...holdSnapshot([{...base, closed_at: '2026-12-01T00:10:00Z'}], '', now, {}).threads], [], 'closed_at skips workstream');
same([...holdSnapshot([{...base, status: 'done'}], '', now, {}).threads], [], 'done skips workstream');
console.log(JSON.stringify({ok:true}));
""")


if __name__ == "__main__":
    unittest.main()
