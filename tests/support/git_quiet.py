"""Keep Git's background maintenance off even when a test file is run directly without scripts/ci-suite.

CI runners (scripts/ci-linux.sh, scripts/ci-suite, scripts/test-changed, kgate test, mise-tests)
put scripts/ci-offline first on PATH. Importing this module from shared test support ensures a
direct `python3 -m unittest` run on macOS or Linux gets the same wrapper once, with no per-test
git maintenance flags.
"""
import os
import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OFFLINE = REPO / "scripts/ci-offline"
GITCONFIG = OFFLINE / "gitconfig"


def install():
    """Prepend scripts/ci-offline to PATH (recording the real git and chezmoi) if not already active."""
    if not (OFFLINE / "git").is_file():
        return
    offline = str(OFFLINE)
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    if offline in parts:
        return
    clean_path = os.pathsep.join(p for p in parts if not p.rstrip("/").endswith("scripts/ci-offline"))
    for var, tool in (("CI_OFFLINE_REAL_GIT", "git"), ("CI_OFFLINE_REAL_CHEZMOI", "chezmoi")):
        if not os.environ.get(var):
            found = shutil.which(tool, path=clean_path)
            if found:
                os.environ[var] = found
    os.environ["PATH"] = offline + (os.pathsep + os.environ["PATH"] if os.environ.get("PATH") else "")
