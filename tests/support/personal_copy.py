"""Renders the templates in a folder as the personal profile, in place and without chezmoi: `x.py.tmpl` becomes `x.py`. Used from Python and, as `python3 personal_copy.py FOLDER`, by the workflow
harness. It knows one marker, `{{ if eq .profile "personal" }}` with an optional `{{ else }}` and its `{{ end }}`, never one inside another; anything else left over is an error."""
import re
import shutil
import sys
from pathlib import Path

CHOICE = re.compile(r'\{\{ if eq \.profile "personal" \}\}(.*?)(?:\{\{ else \}\}.*?)?\{\{ end \}\}', re.S)


def render(folder):
    for template in Path(folder).glob("*.tmpl"):
        text = CHOICE.sub(r"\1", template.read_text())
        if "{{" in text:
            raise ValueError(f"{template.name}: a marker this renderer does not know")
        copy = template.with_suffix("")
        copy.write_text(text)
        shutil.copymode(template, copy)
        template.unlink()


if __name__ == "__main__":
    render(sys.argv[1])
