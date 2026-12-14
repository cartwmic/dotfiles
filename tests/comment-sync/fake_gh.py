"""The stand-in `gh` of the comment-sync tests: a small sh script, not a Python program, because a started python costs about 40 ms of CPU and 0.2 s on a cold pod,
and the suite starts it more than a hundred times (comment-sync starts gh with Popen, which no in-process runner can take over).

It answers `gh api [--paginate] PATH` from files the test writes (`write_data`): the file at DATA/PATH holds the JSON answer, and DATA/PATH.pages holds the same answer as
`--paginate` prints it (one array per page, back to back; the test writes the split, the script only picks the file). It answers `gh pr view ...` with FAKE_GH_PR_URL, or fails
as gh does when the branch has no pull request. FAKE_GH_FAIL makes it exit 4. A path with no file is a 404. FAKE_CALLS names a file where each call is noted as `gh ARGS`.
"""
import json
from pathlib import Path

SCRIPT = """#!/bin/sh
if [ -n "$FAKE_CALLS" ]; then echo "gh $*" >> "$FAKE_CALLS"; fi
if [ "$1 $2" = "pr view" ]; then
  if [ -z "$FAKE_GH_PR_URL" ]; then printf 'no pull requests found' >&2; exit 1; fi
  echo "$FAKE_GH_PR_URL"
  exit 0
fi
if [ -n "$FAKE_GH_FAIL" ]; then exit 4; fi
if [ -n "$FAKE_GH_HANG" ]; then exec tail -f /dev/null; fi
if [ -n "$FAKE_GH_STDERR" ]; then printf '%s\n' "$FAKE_GH_STDERR" >&2; exit 1; fi
for path; do :; done
file="$FAKE_GH_DATA/$path"
if [ -n "$FAKE_GH_PAGES" ] && [ -f "$file.pages" ]; then cat "$file.pages"; exit 0; fi
if [ -f "$file" ]; then cat "$file"; exit 0; fi
printf '404 %s' "$path" >&2
exit 1
"""


def write_data(data_dir, answers):
    """DATA/PATH for each path in `answers` ({path: JSON value}); a list also gets its paginated form in PATH.pages, two items a page."""
    for path, value in answers.items():
        file = Path(data_dir) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(value))
        pages = file.with_name(file.name + ".pages")
        pages.unlink(missing_ok=True)
        if isinstance(value, list):
            pages.write_text("".join(json.dumps(value[i:i + 2]) for i in range(0, len(value), 2)))
