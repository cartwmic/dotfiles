"""Runs the kit merge gate once on a passing kgate run, with its fake gh, so `log-probe` can look at the record it leaves.

    log-probe --expect 'kgate/whole-suite' -- python3 tests/ci-main-status/probe_kit_receipt_log.py
    log-probe --expect 'HTTP 403' -- python3 tests/ci-main-status/probe_kit_receipt_log.py fail

The hidden-red log goes where the gate writes it for a person ($HOME/.local/state/ci-main-status/hidden-red.jsonl), not into the tests' own folder. With
`fail` the fake gh refuses the status post (HTTP 403), as a token without statuses:write is refused. It prints the gate's exit code and output.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kit_receipt import PR  # noqa: E402
from test_kit_receipt_status import FLOOR, KitReceiptStatuses  # noqa: E402

t = KitReceiptStatuses("test_posts_the_whole_suite_status_on_the_head_when_the_gate_passes")
t.setUp()
try:
    log = Path.home() / ".local/state/ci-main-status/hidden-red.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    t.env["CI_MAIN_STATUS_HIDDEN_LOG"] = str(log)
    t.kgate(t.record("kgate-7"), t.record("kgate-8", cmd=FLOOR))
    if sys.argv[1:] == ["fail"]:
        t.fail_path = {"/statuses/": "HTTP 403: Resource not accessible"}
        t.write_fixture()
    rc, out = t.gate("--pr", PR)
    print(rc, out)
    sys.exit(rc)
finally:
    t.doCleanups()
