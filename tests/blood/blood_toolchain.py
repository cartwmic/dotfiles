"""Choose the checkout's compiler for Blood integration tests."""
import importlib.util
import os
from pathlib import Path
import shutil
import unittest

REPO = Path(__file__).resolve().parents[2]
PINS = REPO / "scripts/ci-tool-pins.txt"
_spec = importlib.util.spec_from_file_location("blood_cli", REPO / "scripts/blood.py")
BLOOD_CLI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BLOOD_CLI)


def compiler() -> str | None:
    """An explicit compiler (the GitHub build) must work. An incidental one is optional."""
    explicit = os.environ.get("BLOOD_BIN")
    pin = BLOOD_CLI.read_pin(PINS, "blood", BLOOD_CLI.host_platform())
    cc_ok, _, detail = BLOOD_CLI.check_clang()
    if pin and cc_ok:
        candidates = [explicit] if explicit else [str(Path.home() / ".local/bin/blood"), shutil.which("blood")]
        for candidate in candidates:
            if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
                if BLOOD_CLI.blood_version(candidate).split()[:2] == ["blood", pin[0].removeprefix("v")]:
                    return candidate
    if explicit:
        raise RuntimeError(f"BLOOD_BIN requires the pinned Blood compiler and clang 16+ ({detail})")
    return None


def require_compiler() -> str:
    blood = compiler()
    if not blood:
        raise unittest.SkipTest("not run here, no compiler matching the Blood pin with clang 16+")
    return blood
