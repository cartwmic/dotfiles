"""One fresh reading by a model of the reviewer seats. The caller gives a request and data; the model sees nothing else, and no app keeps the chat.

`ask(request, data, accept)` tries the reviewer models of the seat file one after another, the one whose plan has most room first, until one gives an answer that `accept` takes.
Room is what `t3 usage limits` says: percent of the week left for each hour until its reset. A plan that is used up, or has under 15% of its few-hours window, comes last; one without a fresh reading in between.
No model is named here: name, app and level come from the seat file. plane-item uses it before it finishes an item.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

import words_check

# None of these stops a closing: they only decide who reads first and when the next one gets its turn.
SECONDS = 150            # for one model. The slowest of 150 real readings took 107 s. Too short costs a second reading, too long keeps an agent waiting for a model that hangs.
SHORT_WINDOW_FLOOR = 15  # percent, and
FRESH_SECONDS = 2 * 3600  # the same two values with which the scheduled jobs choose (dot_t3/workflows/stewards.ts). Below the floor a reading could stop half way, and the job this plan works for as well.


class NoAnswer(Exception):
    """No reviewer model gave a usable answer. `tried` says for each why."""

    def __init__(self, tried, seconds=0.0):
        self.tried, self.seconds = tried, seconds
        super().__init__("; ".join("%s: %s" % pair for pair in tried) or "the seat file names no reviewer model")


def seats():
    file = Path(os.environ.get("SEAT_MODELS_PATH") or Path.home() / ".config/agent-harness/seat-models.json")
    try:
        found = json.loads(file.read_text(encoding="utf-8"))["reviewers"]
        return [{"name": s["name"], "app": s["instanceId"], "model": s["model"], "effort": (s.get("options") or [{}])[0].get("value")} for s in found if s["instanceId"] in RUN]
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise NoAnswer([("seat file", type(exc).__name__)])


def _time(text):
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()


def room(accounts, app, now):
    """(2, percent of the week left for each hour) with room, (1, 0) without a fresh reading, (0, 0) used up."""
    best = (1, 0)
    for account in accounts:
        try:
            if account["driver"] != app or now - _time(account["limits"]["checkedAt"]) > FRESH_SECONDS:
                continue
            windows = {(w.get("kind"), w.get("label")): w for w in account["limits"]["windows"]}      # another label is for one model or for another maker's models
            week, short = windows[("weekly", "Weekly")], windows.get(("session", "Session"))
            hours, left = (_time(week["resetsAt"]) - now) / 3600, week["remainingPercent"]
            low = short is not None and short["remainingPercent"] < SHORT_WINDOW_FLOOR and _time(short["resetsAt"]) > now
        except (KeyError, TypeError, ValueError):
            continue
        if hours > 0:
            best = max(best if best[0] != 1 else (0, 0), (0, 0) if left <= 0 or low else (2, left / max(hours, 1)))
    return best


def by_room(found, now=None):
    try:
        done = subprocess.run(["t3", "usage", "limits"], capture_output=True, text=True, timeout=20)
        accounts = json.loads(done.stdout)["accounts"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        accounts = []
    now = time.time() if now is None else now
    return sorted(found, key=lambda seat: room(accounts, seat["app"], now), reverse=True)


def _run(command, text, folder):
    done = subprocess.run(command, input=text, capture_output=True, text=True, timeout=SECONDS, cwd=folder)
    if done.returncode:
        raise ValueError("exit %d" % done.returncode)
    return done.stdout


def _claude(seat, request, data, folder):
    answer = json.loads(_run(words_check.claude_command(seat["model"], seat["effort"], request), data, folder))
    return answer["result"], answer.get("total_cost_usd")


def _codex(seat, request, data, folder):
    last = Path(folder) / "answer"
    level = ["-c", 'model_reasoning_effort="%s"' % seat["effort"]] if seat["effort"] else []
    _run(["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "--no-subagents", "-m", seat["model"], *level,
          "-c", "project_doc_max_bytes=0", "-o", str(last), "-"], request + "\n\nINPUT:\n" + data, folder)
    return last.read_text(encoding="utf-8"), None


# Without these rules a reading could write files and run commands: tried on 30 December, both happened.
NO_TOOLS = json.dumps({"permissions": {"allow": [], "deny": ["command(*)", "write_file(*)", "read_file(*)", "read_url(*)", "mcp(*)"]}})


CHAT = re.compile(r'"conversation_id":"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"')


def _forget(printed):
    """Deletes the chat of this one reading. agy has no switch to keep none, and its own command leaves the transcript, which the hourly check for dropped requests would read as a chat of the owner."""
    chat = CHAT.search(printed)
    if not chat:
        return
    try:
        subprocess.run(["agy", "conversations", "clean", "--yes", chat[1]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
    shutil.rmtree(Path.home() / ".gemini/antigravity-cli/brain" / chat[1], ignore_errors=True)


def _antigravity(seat, request, data, folder):
    message = json.dumps({"event": "user", "message": {"role": "user", "content": request + "\n\nINPUT:\n" + data}})
    level = ["--effort", seat["effort"]] if seat["effort"] else []
    # --no-server: nothing goes on writing after this process has ended. The first line it prints names the chat, so a run that hangs is cleaned up as well.
    command = ["agy", "--print=", "--no-server", "--input-format", "stream-json", "--output-format", "stream-json", "--model", seat["model"], *level, "--disable-slash-commands", "--settings", NO_TOOLS]
    out = Path(folder) / "out"
    try:
        with out.open("w") as handle:
            done = subprocess.run(command, input=message + "\n", stdout=handle, stderr=subprocess.DEVNULL, text=True, timeout=SECONDS, cwd=folder)
        lines = out.read_text(encoding="utf-8")
    finally:
        _forget(out.read_text(encoding="utf-8", errors="replace"))
    if done.returncode:
        raise ValueError("exit %d" % done.returncode)
    result = [json.loads(line)["result"] for line in lines.splitlines() if line.startswith('{"event":"result"')][-1]
    if result["status"] != "SUCCESS":
        raise ValueError("status " + str(result["status"]))
    return result["response"], None


RUN = {"claudeAgent": _claude, "codex": _codex, "antigravity": _antigravity}


def ask(request, data, accept, only=None, only_model=None):
    """-> (what `accept` made of the answer, {"model", "seat", "tried": [(seat, why it failed)], "cost_usd" (None when the app names no price), "reader_s"}). `accept` gets the JSON object of the answer and raises ValueError, KeyError or TypeError when it is unusable."""
    tried, started = [], time.monotonic()
    if only:
        ordered = [s for s in seats() if s["name"] == only and (not only_model or s["model"] == only_model)]
        if not ordered:
            raise NoAnswer([(only, "seat/model not configured" if only_model else "seat not configured")], 0.0)
    else:
        ordered = by_room(seats())
    for seat in ordered:
        try:
            with tempfile.TemporaryDirectory(prefix="reviewer-read-", ignore_cleanup_errors=True) as folder:
                text, cost = RUN[seat["app"]](seat, request, json.dumps(data, ensure_ascii=False), folder)
            answer = accept(json.loads(re.search(r"\{.*\}", text, re.S)[0]))
        except subprocess.TimeoutExpired:
            tried.append((seat["name"], "no answer in %d seconds" % SECONDS))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            tried.append((seat["name"], str(exc)[:80] if type(exc) is ValueError else "no usable answer (%s)" % type(exc).__name__))
        else:
            return answer, {"model": seat["model"], "seat": seat["name"], "tried": tried, "cost_usd": cost, "reader_s": round(time.monotonic() - started, 1)}
    raise NoAnswer(tried, round(time.monotonic() - started, 1))


WRONG_CHECK_REQUEST = (
    "You raised a review finding on a pull request. The lead marked it wrong and gave a rebuttal and evidence reference. "
    "Decide whether the cited evidence proves your finding is factually wrong or already approved by the owner. "
    "A T3 owner decision card (including one recorded by Main on the owner's behalf) counts as owner approval; "
    "an order from the Coordinator or another agent, or a lead's opinion, is NOT proof. "
    "Return ONLY valid JSON: {\"agreed\": true or false, \"reason\": \"one short plain sentence\"}."
)


def accept_wrong_check(answer):
    if not isinstance(answer.get("agreed"), bool):
        raise ValueError("agreed must be boolean")
    reason = " ".join(str(answer.get("reason") or "").split())
    if not reason:
        raise ValueError("reason must be non-empty")
    return {"agreed": answer["agreed"], "reason": reason}


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "wrong-check":
        payload = json.loads(sys.stdin.read())
        only = str(payload.get("reviewer") or "").strip()
        only_model = str(payload.get("model") or "").strip() or None
        if not only:
            sys.stderr.write("wrong-check requires reviewer name\n")
            sys.exit(2)
        try:
            found, rec = ask(WRONG_CHECK_REQUEST, payload, accept_wrong_check, only=only, only_model=only_model)
        except NoAnswer as exc:
            sys.stderr.write("No reviewer answered the wrong-proof check: %s\n" % exc)
            sys.exit(1)
        print(json.dumps({**found, "reviewer": rec["seat"], "model": rec["model"], "reader_s": rec["reader_s"]}, ensure_ascii=False))
    else:
        sys.stderr.write("Usage: reviewer_read.py wrong-check\n")
        sys.exit(2)
