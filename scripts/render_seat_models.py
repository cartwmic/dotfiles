#!/usr/bin/env python3
"""Write seats/models.json from seats/seats.json (the seat policy), or check that it is current.

models.json is the table the T3 workflows read (dot_local/share/agent-harness/seats/load-seat-models.ts); seats.json is the one place a model is
chosen. Edit seats.json, then run this. `--check` writes nothing and exits 1 when models.json differs (tests/seat-policy runs it).

    python3 scripts/render_seat_models.py [--check]
"""
import json
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import seat_policy  # noqa: E402

TARGET = seat_policy.SEATS_DIR / "models.json"
# `options` stay on one line: [{ "id": "effort", "value": "medium" }]
OPTION = re.compile(r'\[\s*\{\s*("id": "[^"]*"),\s*("value": "[^"]*")\s*\}\s*\]')


def render(policy=None):
    text = json.dumps(seat_policy.seat_models(policy), indent=2, ensure_ascii=False)
    return OPTION.sub(lambda m: "[{ %s, %s }]" % m.groups(), text) + "\n"


def main(argv):
    if argv not in ([], ["--check"]):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        want = render()
    except seat_policy.PolicyError as e:
        print("render_seat_models: %s" % e, file=sys.stderr)
        return 1
    if argv == ["--check"]:
        if TARGET.read_text(encoding="utf-8") != want:
            print("render_seat_models: %s is not what seats.json says; run python3 scripts/render_seat_models.py" % TARGET, file=sys.stderr)
            return 1
        return 0
    TARGET.write_text(want, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
