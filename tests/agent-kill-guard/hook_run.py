"""Run the kill-guard hook script in this process (tests/support/inproc.py) instead of starting a new interpreter for every call.

A test that checks the hook's verdict, stderr or log calls `run_hook_script`. A test that checks the process itself, or swaps a module the hook
imports from its own folder (the loaded `bash_rules` would be shared), starts a real process. The first call of the file named by `real_start` does too.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402


def run_hook_script(script, *args, input="", env=None, cwd=None):
    return inproc.run_script(script, *args, input=input, env=env, cwd=cwd)
