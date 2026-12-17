# Cleaning up workflow tests

Packed workers in `scripts/ci-par-fork.py` and `scripts/ci-par-suites.py` call
`os._exit(rc)`, which skips Python's `atexit` handlers. Register cleanup for
module resources with `unittest.addModuleCleanup` as soon as you acquire them.
See `test_obligation_gate_journey.py` for examples that close the Node worker
and remove the temporary Git repository.
