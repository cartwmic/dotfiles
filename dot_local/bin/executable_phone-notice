#!/usr/bin/env python3
"""phone-notice: send one ntfy phone notice when owner questions wait in Main.

    phone-notice check [--json] [--urgent --key KEY --question TEXT [--card-key CARD_KEY] [--kind card|gate]]
    phone-notice off | on | status [--json]

Config: ${XDG_CONFIG_HOME:-~/.config}/agent-harness/phone-notice.json (or PHONE_NOTICE_CONFIG):
    {"ntfyUrl": "https://ntfy.example", "topic": "t3-questions", "mainThreadId": "<thread-id>"}
"""
from __future__ import annotations

import argparse, datetime, fcntl, json, os, re, subprocess, sys, tempfile, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

PROG, DEFAULT_TOPIC = "phone-notice", "t3-questions"
DELAY_SEC, QUIET_SEC = 600, 18000  # 10 minutes wait; 5 hours quiet
PRUNE_AFTER_MS, HTTP_TIMEOUT_SEC = 14 * 86400 * 1000, 10
OWNER_GATE_MOVERS = ("owner", None)
TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CARD_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*:\s+")
LAND_REQUEST_RE = re.compile(r"^(?:land-intent-[0-9a-f]{64}:\s+)?Approve this intent\?\s+")
PRIVATE_MARKER = "\n--- private reasons (not for notices) ---\n"
MAIN_BASE, DEFAULT_SENTENCE = "https://app.t3.codes", "Open Main to answer."

HELP_EPILOG = """settings file:
  ${XDG_CONFIG_HOME:-~/.config}/agent-harness/phone-notice.json
  (override path with PHONE_NOTICE_CONFIG)

example:
  {
    "ntfyUrl": "https://ntfy.example",
    "topic": "t3-questions",
    "mainThreadId": "<main-thread-id>"
  }

Wait is fixed at 10 minutes and quiet time at 5 hours. Without this file no notice is sent."""

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "share/agent-harness/workflow_clients"))
from plain_sentence import first_sentence as _first_sentence  # noqa: E402


def state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local/state")) / "agent-ops"


def config_path() -> Path:
    if os.environ.get("PHONE_NOTICE_CONFIG"):
        return Path(os.environ["PHONE_NOTICE_CONFIG"])
    return Path(os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")) / "agent-harness/phone-notice.json"


def now_ms() -> int:
    try:
        return int(os.environ["PHONE_NOTICE_NOW_MS"])
    except (KeyError, ValueError):
        return int(time.time() * 1000)


def nonneg_int(val: object, default: int) -> int:
    try:
        n = int(val)  # type: ignore[arg-type]
        return n if n >= 0 else default
    except (TypeError, ValueError):
        return default


def parse_iso_ms(val: object) -> int | None:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    try:
        dt = datetime.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        return int((dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp() * 1000)
    except ValueError:
        return None


def valid_url(url: object) -> str:
    if not isinstance(url, str):
        return ""
    s = url.strip()
    p = urllib.parse.urlparse(s)
    return s if p.scheme in ("http", "https") and p.netloc else ""


def resolve_main_url(raw: dict) -> str:
    tid = str(raw.get("mainThreadId") or "").strip()
    if not tid:
        return ""
    t3_home = os.environ.get("T3CODE_HOME") or os.path.join(os.path.expanduser("~"), ".t3")
    try:
        eid = (Path(t3_home) / "userdata/environment-id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not eid:
        return ""
    return f"{MAIN_BASE}/threads/{urllib.parse.quote(eid, safe='')}/{urllib.parse.quote(tid, safe='')}"


def load_config() -> dict:
    raw: dict = {}
    if config_path().is_file():
        try:
            parsed = json.loads(config_path().read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                raw = parsed
        except (OSError, ValueError):
            pass
    topic = str(raw.get("topic") or DEFAULT_TOPIC).strip()
    return {
        "ntfyUrl": valid_url(raw.get("ntfyUrl")),
        "topic": topic if TOPIC_RE.fullmatch(topic) else "",
        "mainUrl": resolve_main_url(raw),
    }


def append_row(outcome: str, **fields: object) -> None:
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    row = {"utc": stamp, "workflow": PROG, "run": PROG, "stage": PROG, "outcome": outcome, **fields}
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        with (state_dir() / "workflows.jsonl").open("a", encoding="utf-8") as h:
            h.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def load_state() -> dict:
    st: dict = {"version": 1, "quietUntilMs": 0, "notifiedKeys": {}}
    p = state_dir() / "phone-notice-state.json"
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                st["quietUntilMs"] = nonneg_int(raw.get("quietUntilMs"), 0)
                if isinstance(raw.get("notifiedKeys"), dict):
                    st["notifiedKeys"] = {str(k): nonneg_int(v, 0) for k, v in raw["notifiedKeys"].items() if isinstance(k, str) and k}
        except (OSError, ValueError):
            pass
    return st


def save_state(st: dict) -> None:
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".phone-notice-state.", dir=str(d))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as h:
            h.write(json.dumps(st, sort_keys=True) + "\n")
            h.flush()
            os.fsync(h.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, d / "phone-notice-state.json")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def is_owner_item(item: object) -> bool:
    """True for decision cards and known owner gates; excludes agent gates and unknown-table gates."""
    return (isinstance(item, dict) and isinstance(item.get("key"), str) and bool(item["key"].strip())
            and item.get("mover") != "agent"
            and (item.get("kind") == "card" or item.get("mover") in OWNER_GATE_MOVERS))


def question_first_sentence(item: dict) -> str:
    intent = item.get("intent")
    if isinstance(intent, dict) and isinstance(intent.get("lines"), list) and intent["lines"]:
        if sent := _first_sentence(intent["lines"][0]).strip():
            return sent
    raw = str(item.get("question") or "")
    raw = (raw[:raw.find(PRIVATE_MARKER)] if PRIVATE_MARKER in raw else raw).strip()
    if not raw:
        return DEFAULT_SENTENCE
    if m := LAND_REQUEST_RE.match(raw):
        try:
            req, _ = json.JSONDecoder().raw_decode(raw[m.end():])
            if isinstance(req, dict) and isinstance(req.get("lines"), list) and req["lines"]:
                if sent := _first_sentence(req["lines"][0]).strip():
                    return sent
        except ValueError:
            pass
    if item.get("kind") == "card":
        card_key = item.get("card_key")
        if isinstance(card_key, str) and card_key.strip():
            prefix = card_key.strip() + ": "
            text = raw[len(prefix):] if raw.startswith(prefix) else raw
        else:
            text = CARD_KEY_RE.sub("", raw)
        missing = str(item.get("missing") or "").strip()
        if missing and text.endswith(" Missing: " + missing):
            text = text[:-len(" Missing: " + missing)].strip()
        rec = str(item.get("recommendation") or "").strip()
        if rec and text.endswith(" Recommendation: " + rec):
            text = text[:-len(" Recommendation: " + rec)].strip()
        elif not rec and text.rfind(" Recommendation: ") > 0:
            text = text[:text.rfind(" Recommendation: ")].strip()
        return _first_sentence(text).strip() or DEFAULT_SENTENCE
    return _first_sentence(next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")).strip() or DEFAULT_SENTENCE


def format_notice(items: list[dict]) -> tuple[str, str]:
    n = len(items)
    title = "1 question waits for you in Main" if n == 1 else f"{n} questions wait for you in Main"
    return title, question_first_sentence(items[0]) if items else DEFAULT_SENTENCE


def evaluate(items: list[dict], state: dict, now: int) -> dict:
    delay_ms, quiet_until = DELAY_SEC * 1000, nonneg_int(state.get("quietUntilMs"), 0)
    owners = [it for it in items if is_owner_item(it)]
    live = {str(it["key"]) for it in owners}
    notified = {k: v for k, v in (state.get("notifiedKeys") or {}).items() if k in live or (now - nonneg_int(v, 0)) < PRUNE_AFTER_MS}
    next_st = {"version": 1, "quietUntilMs": quiet_until, "notifiedKeys": notified}
    urgent, ready, young = [], [], []
    for it in owners:
        if str(it["key"]) in notified:
            continue
        asked = parse_iso_ms(it.get("askedAt"))
        if it.get("urgent") is True:
            urgent.append((asked if asked is not None else now, it))
        elif asked is not None and (now - asked) >= delay_ms:
            ready.append((asked, it))
        elif asked is not None:
            young.append((asked, it))
    urgent.sort(key=lambda p: (p[0], str(p[1]["key"])))
    ready.sort(key=lambda p: (p[0], str(p[1]["key"])))
    if urgent:
        return {"action": "send", "batch": [it for _, it in urgent] + [it for _, it in ready], "urgent": True, "state": next_st}
    if ready:
        return {"action": "quiet" if now < quiet_until else "send", "batch": [] if now < quiet_until else [it for _, it in ready], "urgent": False, "state": next_st}
    return {"action": "waiting" if young else "none", "batch": [], "urgent": False, "state": next_st}


def read_open_items() -> tuple[list[dict] | None, str]:
    here = Path(__file__).resolve().parent
    oi = os.environ.get("OPEN_ITEMS_BIN") or next((str(here / n) for n in ("open-items", "executable_open-items") if (here / n).is_file()), "open-items")
    try:
        done = subprocess.run([oi, "--json"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)[:200]
    if done.returncode not in (0, 2):
        return None, " ".join((done.stderr or done.stdout or "").split())[:200] or f"open-items exited {done.returncode}"
    try:
        parsed = json.loads(done.stdout)
    except ValueError:
        return None, "open-items printed invalid JSON"
    return (parsed, "") if isinstance(parsed, list) else (None, "open-items did not print a JSON array")


def send_ntfy(cfg: dict, title: str, body: str, urgent: bool) -> tuple[bool, str]:
    url = f"{cfg['ntfyUrl'].rstrip('/')}/{urllib.parse.quote(cfg['topic'], safe='')}"
    headers = {"Title": title.encode("ascii", "replace").decode("ascii"), "Priority": "high" if urgent else "default",
               "Content-Type": "text/plain; charset=utf-8", "Click": cfg["mainUrl"]}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=body.encode("utf-8"), headers=headers, method="POST"), timeout=HTTP_TIMEOUT_SEC) as r:
            r.read()
            return (200 <= getattr(r, "status", 200) < 300), f"http {getattr(r, 'status', 200)}"
    except urllib.error.HTTPError as exc:
        return False, f"http {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)[:200]


def cmd_check(as_json: bool, urgent_direct: bool, direct_key: str, direct_question: str, direct_card_key: str = "", direct_kind: str = "card") -> int:
    def out(code: int, payload: dict) -> int:
        if as_json:
            print(json.dumps(payload, sort_keys=True))
        return code

    off_flag = state_dir() / "phone-notice.off"
    if off_flag.exists():
        append_row("suppressed-off")
        return out(0, {"outcome": "suppressed-off"})
    cfg = load_config()
    if missing := [k for k in ("ntfyUrl", "topic", "mainUrl") if not cfg.get(k)]:
        append_row("unconfigured", detail="missing " + ", ".join(missing))
        return out(0, {"outcome": "unconfigured", "detail": "missing " + ", ".join(missing)})

    state_dir().mkdir(parents=True, exist_ok=True)
    with (state_dir() / "phone-notice.lock").open("a+", encoding="utf-8") as lh:
        try:
            fcntl.flock(lh.fileno(), fcntl.LOCK_EX if urgent_direct else (fcntl.LOCK_EX | fcntl.LOCK_NB))
        except BlockingIOError:
            append_row("busy")
            return out(0, {"outcome": "busy"})
        try:
            if off_flag.exists():
                append_row("suppressed-off")
                return out(0, {"outcome": "suppressed-off"})
            now, st, extend_quiet = now_ms(), load_state(), True
            if urgent_direct and direct_key:
                if direct_key in st["notifiedKeys"]:
                    return out(0, {"outcome": "none"})
                direct_item = {
                    "key": direct_key,
                    "kind": direct_kind,
                    "mover": "card" if direct_kind == "card" else "owner",
                    "question": direct_question,
                    "urgent": True,
                    **({"card_key": direct_card_key} if direct_card_key else {}),
                }
                items, _ = read_open_items()
                if items is not None:
                    merged = [direct_item] + [it for it in items if isinstance(it, dict) and str(it.get("key") or "") != direct_key]
                    plan = evaluate(merged, st, now)
                    batch = [direct_item] + [it for it in plan["batch"] if str(it.get("key") or "") != direct_key]
                    action, is_urgent, next_st = "send", True, plan["state"]
                else:
                    action, batch, is_urgent, next_st, extend_quiet = "send", [direct_item], True, st, False
            else:
                items, err = read_open_items()
                if items is None:
                    append_row("check-failed", detail=err)
                    return out(1, {"outcome": "check-failed", "detail": err})
                plan = evaluate(items, st, now)
                action, batch, is_urgent, next_st = plan["action"], plan["batch"], plan["urgent"], plan["state"]

            if action == "send":
                title, body = format_notice(batch)
                ok, detail = send_ntfy(cfg, title, body, is_urgent)
                if not ok:
                    append_row("send-failed", detail=detail, count=len(batch), urgent=is_urgent, keys=[str(it["key"]) for it in batch])
                    return out(1, {"outcome": "send-failed", "detail": detail})
                for it in batch:
                    next_st["notifiedKeys"][str(it["key"])] = now
                if extend_quiet:
                    next_st["quietUntilMs"] = now + QUIET_SEC * 1000
                save_state(next_st)
                append_row("sent", count=len(batch), urgent=is_urgent, topic=cfg["topic"], keys=[str(it["key"]) for it in batch])
                return out(0, {"outcome": "sent", "count": len(batch), "urgent": is_urgent, "title": title})

            save_state(next_st)
            outcome = "suppressed-quiet" if action == "quiet" else action
            append_row(outcome)
            return out(0, {"outcome": outcome})
        finally:
            fcntl.flock(lh.fileno(), fcntl.LOCK_UN)


def cmd_switch(turn_on: bool) -> int:
    flag = state_dir() / "phone-notice.off"
    try:
        if turn_on:
            flag.unlink(missing_ok=True)
            append_row("switched-on")
            print("Phone notices are on.")
        else:
            state_dir().mkdir(parents=True, exist_ok=True)
            flag.write_text(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n", encoding="utf-8")
            append_row("switched-off")
            print("Phone notices are off.")
    except OSError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_status(as_json: bool) -> int:
    cfg, st, now = load_config(), load_state(), now_ms()
    off, configured = (state_dir() / "phone-notice.off").exists(), bool(cfg["ntfyUrl"] and cfg["topic"] and cfg["mainUrl"])
    counts = {"sent": 0, "suppressed-quiet": 0, "suppressed-off": 0, "send-failed": 0, "check-failed": 0}
    log_p = state_dir() / "workflows.jsonl"
    if log_p.is_file():
        cutoff = now - 86400 * 1000
        for line in log_p.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"phone-notice"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            ts = parse_iso_ms(row.get("utc"))
            if row.get("stage") == PROG and ts is not None and ts >= cutoff and row.get("outcome") in counts:
                counts[row["outcome"]] += 1
    quiet_rem = max(0, (st["quietUntilMs"] - now) // 1000)
    info = {"enabled": not off, "configured": configured, "topic": cfg["topic"] or None, "delaySec": DELAY_SEC,
            "quietSec": QUIET_SEC, "quietRemainingSec": quiet_rem, "notifiedCount": len(st["notifiedKeys"]), "last24h": counts}
    if as_json:
        print(json.dumps(info, sort_keys=True))
    else:
        cfg_note = "yes" if configured else f"no (write {config_path()} with ntfyUrl, topic, mainThreadId)"
        print(f"Phone notices: {'on' if not off else 'off'} | configured: {cfg_note} | topic: {info['topic'] or 'unset'}")
        print(f"Delay: {DELAY_SEC}s | Quiet: {QUIET_SEC}s (remaining: {quiet_rem}s) | Notified: {info['notifiedCount']}")
        print(f"Last 24h: sent={counts['sent']}, quiet={counts['suppressed-quiet']}, off={counts['suppressed-off']}, failed={counts['send-failed'] + counts['check-failed']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog=PROG,
        description="Send one ntfy phone notice when owner questions wait in Main.",
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    pc = sub.add_parser("check", help="Check waiting questions once and send at most one notice.")
    pc.add_argument("--json", action="store_true")
    pc.add_argument("--urgent", action="store_true")
    pc.add_argument("--key", default="")
    pc.add_argument("--question", default="")
    pc.add_argument("--card-key", default="")
    pc.add_argument("--kind", choices=("card", "gate"), default="card")
    sub.add_parser("off", help="Turn phone notices off immediately without restarting T3.")
    sub.add_parser("on", help="Turn phone notices back on.")
    ps = sub.add_parser("status", help="Show switch state, config status, quiet time, and last 24h counts.")
    ps.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args.json, args.urgent, args.key, args.question, args.card_key, args.kind)
    return cmd_switch(args.cmd == "on") if args.cmd in ("on", "off") else cmd_status(args.json)


if __name__ == "__main__":
    sys.exit(main())
