"""The class table of public-text-check (dot_local/share/agent-harness/public-text-classes.json.tmpl) as a profile renders it.

The personal render holds every class. The work render has no `key or token` class.
"""
import functools
import subprocess
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/public-text-classes.json.tmpl"


@functools.lru_cache(maxsize=None)
def render(profile="personal"):
    done = subprocess.run(["chezmoi", "execute-template", "--override-data", '{"profile": "%s"}' % profile],
                          input=TEMPLATE.read_text(), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout
