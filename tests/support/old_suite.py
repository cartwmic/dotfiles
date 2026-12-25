"""The old-suite switch: `@pruned` marks a test proven redundant (every mutant it kills stays killed by other tests, and
every line it covers stays covered). By default the test is not collected, so it costs nothing and is absent from the run. With CI_OLD_SUITE=1 it is
collected and runs as before, so the old suite is one environment variable away. The test code stays in its file.

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
    from old_suite import pruned
    ...
    @pruned
    def test_something(self): ...

How: unittest collects an attribute only if it is callable. `pruned` returns the function when CI_OLD_SUITE is "1" and None otherwise, so the class
attribute is None and the loader skips it (no skip line in the log, no id).
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_quiet  # noqa: E402
git_quiet.install()

OLD = os.environ.get("CI_OLD_SUITE") == "1"


def pruned(test):
    return test if OLD else None
