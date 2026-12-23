"""The landing-log-copy loader reads its approval row from the repo. A test that needs another row puts it in the loader's text."""
import json
import re


def with_row(text, **changes):
    row = {"enabled": True, "approved_by": "someone", "approved_at": "2026-01-01", "hosts": ["omarchy"], **changes}
    text, found = re.subn(r"\{\{- \$row := .*? -\}\}", lambda _: "{{- $row := %s | fromJson -}}" % json.dumps(json.dumps(row)), text)
    assert found == 1, "the loader no longer reads its row in one line"
    return text
