#!/usr/bin/env python3
"""The watchdog's scan log: one row a scan with the private Plane copies and the memory of the shared one, only where the shared copy's command is installed.

    python3 tests/plane-shared/test_watchdog_row.py -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "t3-workflows"))
from harness_lib import WATCHDOG_END, WATCHDOG_SETUP, run_harness  # noqa: E402


class WatchdogRow(unittest.TestCase):
    def test_the_log_is_as_before_without_the_command_and_gains_one_row_with_it(self):
        run_harness("watchdog-plane-copies", WATCHDOG_SETUP + r"""
reset();
setSendMode('ok');
const bin = path.join(process.env.HOME, '.local/bin/plane-shared');
const scanRows = async (script) => {
  fs.mkdirSync(path.dirname(bin), {recursive: true});
  fs.rmSync(bin, {force: true});
  if (script) fs.writeFileSync(bin, '#!/bin/sh\n' + script, {mode: 0o755});
  const before = logRows().length;
  const {result} = await runAsync(WD, {});
  same([result.outcome, result.candidateCount], ['healthy', 0], 'a measurement is never a candidate');
  return logRows().slice(before).map(({utc, id, duration_ms, ...row}) => row);
};
const without = await scanRows('');
same(without.filter(r => r.action === 'plane-copies'), [], 'not installed: no row');
const measured = await scanRows('[ "$1" = measure ] && echo \'{"privateCopies": 3, "sharedBytes": 7}\'\n');
same(measured.filter(r => r.action !== 'plane-copies'), without, 'every other row is the same');
same(measured.filter(r => r.action === 'plane-copies').map(r => [r.outcome, r.privateCopies, r.sharedBytes]), [['ok', 3, 7]], 'installed: one row');
const broken = await scanRows('exit 1\n');
same(broken.filter(r => r.action === 'plane-copies').map(r => [r.outcome, !!r.reason, r.detail === r.reason.slice(0, 240)]), [['unavailable', true, true]], 'a failed measurement says so');
""" + WATCHDOG_END)


if __name__ == "__main__":
    unittest.main()
