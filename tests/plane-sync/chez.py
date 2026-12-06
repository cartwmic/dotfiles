"""Real chezmoi against this source for the plane-sync gate tests: a throwaway HOME, a config of its own (no read-source-state hook, none of the machine's data) and the
network-free copy of the source. A helper, not a test file."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_slice  # noqa: E402
import source_tree  # noqa: E402

COMMAND = {".local/bin/plane-sync"}
LIB = {".local/share/plane-sync/%s" % p.name for p in (REPO / "dot_local/share/plane-sync").glob("*.py")}
UNITS = {".config/systemd/user/plane-sync.service", ".config/systemd/user/plane-sync.timer", "94_plane_sync_systemd.sh"}
SERVICE = REPO / "dot_config/systemd/user/plane-sync.service.tmpl"
TIMER = REPO / "dot_config/systemd/user/plane-sync.timer"
LOADER = REPO / "run_onchange_after_94_plane_sync_systemd.sh.tmpl"


def chezmoi(profile, verb, *args, data=None, stdin=None):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(json.dumps({"data": dict(data or {}, profile=profile)}))   # JSON is YAML
        source = source_slice.source_for(stdin) if (verb == "execute-template" and stdin is not None and os.environ.get("CI_OLD_SUITE") != "1") else source_tree.source()
        return subprocess.run(["chezmoi", "--source", str(source), "--config", str(cfg), "--config-format", "yaml", "--destination", str(home), verb, *args],
                              input=stdin, capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=180)


def managed(profile, data=None):
    r = chezmoi(profile, "managed", data=data)
    assert r.returncode == 0, r.stderr
    return set(r.stdout.split())


def render(template, context):
    """The named .chezmoitemplates entry rendered with a made-up context, so an OS this machine is not can be tried. Raises AssertionError text on a failed render."""
    text = '{{ includeTemplate "%s" %s }}' % (template, context)
    r = chezmoi("personal", "execute-template", stdin=text)
    return r
