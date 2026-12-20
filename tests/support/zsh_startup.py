"""Render profile-specific shell startup files once for tests that run zsh in scratch homes."""
import functools
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


@functools.cache
def render(name, profile="personal"):
    source = "private_dot_zshrc.tmpl" if name == "zshrc" else f"dot_{name}.tmpl"
    template = (ROOT / source).read_text()
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text(f"data:\n  profile: {profile}\n")
        return subprocess.run(["chezmoi", "--source", str(ROOT), "--config", str(cfg), "execute-template"],
                              input=template, capture_output=True, text=True, check=True, timeout=60).stdout
