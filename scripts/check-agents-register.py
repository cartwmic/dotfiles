#!/usr/bin/env python3
"""check-agents-register.py [options]: check dot_local/share/agent-harness/agents.json, the register of durable agents.

The register has one row per durable agent (a T3 thread or a pod): host, brain, triggers (each with a schedule and an approval row), seat and owner repo.
This script fails when a row is malformed, or when a steward the real sources name has no row. The sources:

  - dot_t3/workflows/stewards.ts: every STEWARDS spec and every K8S_STEWARDS namespace;
  - dot_config/private_agent-harness/schedule-approvals.yaml: every row is some trigger's approval row or a reasoned `not_agents` entry;
  - dot_local/share/agent-harness/seats/seats.json: every row's seat;
  - the homelab repo's k8s steward directories and the coordinator repo's lead type files (pinned copies in tests/agents-register/pinned-sources.json,
    or the real trees with --k8s-dir and --leads-dir, which CI cannot reach);
  - the steward-threads.json state file (--threads-file): every thread key in it must be some row's brain, so an orphan thread fails.

The alert steward is folded into homelab-steward. The pins in pinned-sources.json record the old alert-steward names and paths. A `replaces` pin is an old alert-steward
agent path: homelab-steward's `replaces` must list its label. A `related` pin is an old name in a separate thing (the CI runner set, a proxy key): its label goes in
`related_old_names`, never in `replaces`. With --k8s-dir/--leads-dir each pin's needle must still be in the real file; nothing else about those trees is checked.

A field of the wrong type is a shape problem (exit 1), never a crash.

It never changes a source. Every run appends one JSON line (UTC time, outcome ok|failed|refused|error, exit code, mode, counts, the problems or the reason) to
${XDG_STATE_HOME:-~/.local/state}/check-agents-register/log.jsonl; a log that cannot be written never changes the exit code.
Exit 0 clean, 1 problems (one line each, naming the row and field), 2 bad input (a missing or unreadable file, a source that parses to nothing, or a usage error).
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULTS = {
    "register": REPO / "dot_local/share/agent-harness/agents.json",
    "stewards_ts": REPO / "dot_t3/workflows/stewards.ts",
    "approvals": REPO / "dot_config/private_agent-harness/schedule-approvals.yaml",
    "seats": REPO / "dot_local/share/agent-harness/seats/seats.json",
    "pinned": REPO / "tests/agents-register/pinned-sources.json",
}
HOMELAB_ROW = "homelab-steward"
ALERT_RX = re.compile(r"alert[- ]steward", re.I)
TRIGGER_PREFIXES = ("workflow", "shim", "bridge", "keeper")
NOT_AGENT_KINDS = ("k8s-dir", "lead-type", "approval-row")
PIN_ROLES = {"replaces": "replaces", "related": "related_old_names"}  # pin role -> the homelab-steward row field that lists its label


class InputError(Exception):
    """A source is missing or parses to nothing (exit 2)."""


# ---- readers ----

def read_text(path, what):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise InputError(f"{what}: cannot read ({e.strerror})")


def read_json(path, what):
    text = read_text(path, what)
    try:
        return json.loads(text)
    except ValueError as e:
        raise InputError(f"{what}: not valid JSON ({e})")


def _slice(text, start_rx, what):
    """The lines from the one matching start_rx to the closing `];` at the start of a line."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(start_rx, line):
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("];"):
                    return lines[i + 1 : j]
            raise InputError(f"{what}: no closing `];`")
    raise InputError(f"{what}: not found")


def parse_stewards(ts_text):
    """[(name, threadKey)] for every STEWARDS spec. Fails closed when the counts of name:, threadKey: and pairs disagree."""
    body = _slice(ts_text, r"const STEWARDS\b", "stewards.ts STEWARDS")
    names, keys, pairs, current = 0, 0, [], None
    for line in body:
        m = re.match(r'^    name: "([^"]+)"', line)
        if m:
            names += 1
            current = [m.group(1), None]
            continue
        m = re.match(r'^    threadKey: "([^"]+)"', line)
        if m:
            keys += 1
            if current is not None and current[1] is None:
                current[1] = m.group(1)
                pairs.append(tuple(current))
    if not pairs or not (names == keys == len(pairs)):
        raise InputError(f"stewards.ts STEWARDS: parsed {len(pairs)} pairs from {names} name: and {keys} threadKey: lines (must all agree, and not be zero)")
    return pairs


def parse_k8s_stewards(ts_text):
    """[(name, namespace)] for every K8S_STEWARDS entry."""
    body = _slice(ts_text, r"const K8S_STEWARDS\b", "stewards.ts K8S_STEWARDS")
    out = []
    for line in body:
        m = re.search(r'\{\s*name:\s*"([^"]+)",\s*namespace:\s*"([^"]+)"', line)
        if m:
            out.append((m.group(1), m.group(2)))
    if not out:
        raise InputError("stewards.ts K8S_STEWARDS: parsed no entries")
    return out


def parse_approvals(text):
    """{row key: schedule text or None} for every two-space key under `schedules:`; the key rule is the one scheduleApproval() in stewards.ts uses."""
    rows, inside, current = {}, False, None
    for line in text.splitlines():
        if re.match(r"^schedules:\s*$", line):
            inside = True
            continue
        if inside and re.match(r"^\S", line) and not line.startswith("#"):
            break
        if not inside:
            continue
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            current = m.group(1)
            rows[current] = None
            continue
        m = re.match(r'^    schedule:\s*"?(.*?)"?\s*$', line)
        if m and current:
            rows[current] = m.group(1)
    if not rows:
        raise InputError("schedule-approvals.yaml: no rows found under `schedules:`")
    return rows


def tree_k8s_dirs(k8s_dir):
    base = Path(k8s_dir)
    if not base.is_dir():
        raise InputError("--k8s-dir: not a folder")
    return sorted(d.name for d in base.iterdir() if d.is_dir() and (d.name.endswith("-steward") or d.name == "steward-shim"))


def tree_lead_types(leads_dir):
    base = Path(leads_dir)
    if not base.is_dir():
        raise InputError("--leads-dir: not a folder")
    types = {}
    for f in sorted(base.glob("*.json")):
        d = read_json(f, f"leads/{f.name}")
        types[d.get("type", f.stem)] = [s["id"] for s in d.get("schedules", [])]
    if not types:
        raise InputError("--leads-dir: no lead type files")
    return types


# ---- checks ----

def _triggers(agent):
    return [t for t in agent.get("triggers", []) if isinstance(t, dict)]


def _agents(reg):
    return [a for a in reg.get("agents", []) if isinstance(a, dict)] if isinstance(reg.get("agents"), list) else []


def _strs(v):
    """The non-blank strings of a list field (anything else gives an empty list; shape() reports the wrong type)."""
    return [x for x in v if _str(x)] if isinstance(v, list) else []


def _str(v):
    """v when it is a non-blank string, else None."""
    return v if isinstance(v, str) and v.strip() else None


def shape(reg, ctx):
    """Required fields (non-blank strings), types, uniqueness, prefixes with a real suffix, pairing, seats, approval rows, ghost k8s namespaces."""
    p = []
    agents = reg.get("agents")
    if not isinstance(agents, list) or not agents:
        return ["agents: missing or empty"]
    names, brains, trigs = {}, {}, {}
    for i, a in enumerate(agents):
        if not isinstance(a, dict):
            p.append(f"agents[{i}]: not an object")
            continue
        n = _str(a.get("name")) or f"#{i}"
        for f in ("name", "host", "brain", "seat", "owner_repo"):
            if f not in a or a[f] in ("", None):
                p.append(f"agents[{n}].{f}: missing")
            elif not _str(a[f]):
                p.append(f"agents[{n}].{f}: must be a non-blank string")
        if "triggers" not in a or a["triggers"] in ("", None):
            p.append(f"agents[{n}].triggers: missing")
        for f in ("replaces", "related_old_names", "lead_types"):
            v = a.get(f)
            if v is not None and not (isinstance(v, list) and all(_str(x) for x in v)):
                p.append(f"agents[{n}].{f}: must be a list of non-blank strings")
        if n in names:
            p.append(f"agents[{n}].name: duplicate")
        names[n] = True
        host, brain = _str(a.get("host")) or "", _str(a.get("brain")) or ""
        if brain:
            if brain in brains:
                p.append(f"agents[{n}].brain: duplicate of {brains[brain]} (one row per brain)")
            brains[brain] = n
            kind = brain.split(":", 1)[0]
            if kind not in ("thread", "pod"):
                p.append(f"agents[{n}].brain: must start thread: or pod: (got {brain!r})")
            elif not _str(brain.split(":", 1)[1] if ":" in brain else ""):
                p.append(f"agents[{n}].brain: {brain!r} has nothing after {kind}:")
        if host in ("agent-host", "omarchy"):
            if brain and not brain.startswith("thread:"):
                p.append(f"agents[{n}].host: {host} needs a thread: brain")
        elif host.startswith("own-pod:"):
            ns = host[len("own-pod:"):]
            if not ns.strip():
                p.append(f"agents[{n}].host: {host!r} has nothing after own-pod:")
            elif brain != "pod:" + ns:
                p.append(f"agents[{n}].host: {host} needs brain pod:{ns}")
        elif host:
            p.append(f"agents[{n}].host: must be agent-host, omarchy or own-pod:<namespace> (got {host!r})")
        seat = a.get("seat")
        if seat == "none":
            if not _str(a.get("note")):
                p.append(f"agents[{n}].seat: none needs a row note")
        elif _str(seat) and seat not in ctx["seats"]:
            p.append(f"agents[{n}].seat: {seat!r} is not a key of seats.json")
        if not isinstance(a.get("triggers"), list) or not a.get("triggers"):
            if "triggers" in a:
                p.append(f"agents[{n}].triggers: must be a non-empty list")
            continue
        for k, t in enumerate(a["triggers"]):
            if not isinstance(t, dict):
                p.append(f"agents[{n}].triggers[{k}]: not an object")
                continue
            tn = _str(t.get("trigger")) or f"#{k}"
            for f in ("trigger", "schedule", "approval_row"):
                if f not in t or t[f] in ("", None):
                    p.append(f"agents[{n}].triggers[{tn}].{f}: missing")
                elif not _str(t[f]):
                    p.append(f"agents[{n}].triggers[{tn}].{f}: must be a non-blank string")
            tr = _str(t.get("trigger")) or ""
            if tr:
                kind, sep, rest = tr.partition(":")
                if kind not in TRIGGER_PREFIXES or not sep:
                    p.append(f"agents[{n}].triggers[{tn}].trigger: prefix must be one of {', '.join(TRIGGER_PREFIXES)}")
                elif not rest.strip():
                    p.append(f"agents[{n}].triggers[{tn}].trigger: nothing after {kind}:")
                elif kind == "keeper" and not re.match(r"^[^/\s]+/[^/\s]+$", rest):
                    p.append(f"agents[{n}].triggers[{tn}].trigger: keeper triggers are keeper:<lead type>/<schedule id> (got {tr!r})")
                elif kind in ("bridge", "shim") and rest not in ctx["k8s_dirs"]:
                    p.append(f"agents[{n}].triggers[{tn}].trigger: {rest!r} is not a k8s steward directory")
                if tr in trigs:
                    p.append(f"agents[{n}].triggers[{tn}].trigger: duplicate of {trigs[tr]}")
                trigs[tr] = n
            if (t.get("schedule") == "none" or t.get("approval_row") == "none") and not _str(t.get("note")):
                p.append(f"agents[{n}].triggers[{tn}].note: needed when schedule or approval_row is none")
            ar = _str(t.get("approval_row"))
            if ar and ar != "none":
                if ar not in ctx["approvals"]:
                    p.append(f"agents[{n}].triggers[{tn}].approval_row: {ar!r} is not a row in schedule-approvals.yaml")
                elif tr.startswith("workflow:") and ctx["approvals"][ar] is not None and t.get("schedule") != ctx["approvals"][ar]:
                    p.append(f"agents[{n}].triggers[{tn}].schedule: {t.get('schedule')!r} differs from the approval row's {ctx['approvals'][ar]!r}")
    return p


def not_agents(reg):
    out = reg.get("not_agents")
    return out if isinstance(out, list) else []


def coverage(reg, ctx):
    """Every steward, namespace, approval row, k8s directory and lead type the sources name is in the register or a reasoned exclusion."""
    p = []
    agents = _agents(reg)
    by_trigger = {}
    for a in agents:
        for t in _triggers(a):
            if _str(t.get("trigger")):
                by_trigger[t["trigger"]] = a
    na = {}
    for i, e in enumerate(not_agents(reg)):
        if not isinstance(e, dict) or e.get("kind") not in NOT_AGENT_KINDS or not _str(e.get("id")) or not _str(e.get("reason")):
            p.append(f"not_agents[{i}]: needs kind ({', '.join(NOT_AGENT_KINDS)}), id and reason")
            continue
        na.setdefault(e["kind"], set()).add(e["id"])
    # STEWARDS specs
    spec_names = {n for n, _ in ctx["steward_specs"]}
    for name, key in ctx["steward_specs"]:
        row = by_trigger.get("workflow:" + name)
        if row is None:
            p.append(f"stewards.ts spec {name}: no row has trigger workflow:{name}")
        elif row.get("brain") != "thread:" + key:
            p.append(f"agents[{row.get('name')}].brain: spec {name} has threadKey {key}, so its row's brain must be thread:{key} (got {row.get('brain')!r})")
    for trig, row in by_trigger.items():
        if trig.startswith("workflow:") and trig[len("workflow:"):] not in spec_names:
            p.append(f"agents[{row.get('name')}].triggers: {trig} is not a spec in stewards.ts")
    # K8S_STEWARDS namespaces
    own = {a["host"] for a in agents if _str(a.get("host"))}
    for name, ns in ctx["k8s_specs"]:
        if not ("own-pod:" + ns in own or ("bridge:" + ns) in by_trigger or ("shim:" + ns) in by_trigger):
            p.append(f"stewards.ts K8S_STEWARDS {name} (namespace {ns}): no row has host own-pod:{ns} or trigger bridge:{ns} / shim:{ns}")
    # approval rows, both ways
    used = {t["approval_row"] for a in agents for t in _triggers(a) if _str(t.get("approval_row"))}
    for key in ctx["approvals"]:
        if key not in used and key not in na.get("approval-row", set()):
            p.append(f"schedule-approvals.yaml row {key}: no trigger names it as approval_row and it is not in not_agents")
    for i in sorted(na.get("approval-row", set())):
        if i not in ctx["approvals"]:
            p.append(f"not_agents approval-row {i}: not a row in schedule-approvals.yaml")
        if i in used:
            p.append(f"not_agents approval-row {i}: also used as a trigger's approval_row")
    # k8s steward directories
    triggers_ns = {t[len("bridge:"):] for t in by_trigger if t.startswith("bridge:")} | {t[len("shim:"):] for t in by_trigger if t.startswith("shim:")}
    for d in ctx["k8s_dirs"]:
        if not ("own-pod:" + d in own or d in triggers_ns or d in na.get("k8s-dir", set())):
            p.append(f"k8s/{d}: no row has host own-pod:{d} or trigger bridge:{d} / shim:{d}, and it is not a not_agents k8s-dir")
    for h in sorted(x for x in own if x.startswith("own-pod:")):
        if h[len("own-pod:"):] not in ctx["k8s_dirs"]:
            p.append(f"agents: host {h} has no k8s/{h[len('own-pod:'):]} directory")
    for i in sorted(na.get("k8s-dir", set())):
        if i not in ctx["k8s_dirs"]:
            p.append(f"not_agents k8s-dir {i}: no such k8s directory")
    # lead types
    types = ctx["lead_types"]
    covered = set(na.get("lead-type", set()))
    for a in agents:
        lt = _strs(a.get("lead_types"))
        covered.update(lt)
        for r in _strs(a.get("replaces")):
            m = re.match(r"^coordinator:leads/(.+)\.json$", r)
            if m:
                covered.add(m.group(1))
        for t in lt:
            if t not in types:
                p.append(f"agents[{a.get('name')}].lead_types: {t!r} is not a lead type")
                continue
            have = {x["trigger"][len("keeper:" + t + "/"):] for x in _triggers(a) if str(x.get("trigger", "")).startswith("keeper:" + t + "/")}
            for sid in types[t]:
                if sid not in have:
                    p.append(f"agents[{a.get('name')}].triggers: lead type {t} schedule {sid} has no keeper:{t}/{sid} trigger")
        for x in _triggers(a):
            m = re.match(r"^keeper:([^/]+)/(.+)$", str(x.get("trigger", "")))
            if not m:
                continue
            t, sid = m.groups()
            if t not in lt:
                p.append(f"agents[{a.get('name')}].triggers[{x['trigger']}]: lead type {t} is not in the row's lead_types")
            elif t in types and not ((sid == "none" and not types[t]) or sid in types[t]):
                p.append(f"agents[{a.get('name')}].triggers[{x['trigger']}]: {sid} is not a schedule of lead type {t}")
    for t in types:
        if t not in covered:
            p.append(f"coordinator lead type {t}: no row has it in lead_types or replaces coordinator:leads/{t}.json, and it is not a not_agents lead-type")
    for i in sorted(na.get("lead-type", set())):
        if i not in types:
            p.append(f"not_agents lead-type {i}: no such lead type")
    return p


def alert_steward(reg, ctx):
    """The alert steward is folded into homelab-steward. Each pin has a role: `replaces` (an old alert-steward agent path the fold covers, listed in the row's `replaces`)
    or `related` (an old name in a separate thing, such as the CI runner set; listed in the row's `related_old_names`, never in `replaces`)."""
    p = []
    pins = ctx["pins"]
    seen = set()
    for i, pin in enumerate(pins):
        bad = [f for f in ("label", "repo", "file", "needle") if not isinstance(pin.get(f), str) or not pin.get(f)]
        if bad:
            p.append(f"pinned alert_steward_pins[{i}]: missing {', '.join(bad)}")
            continue
        if pin["repo"] not in ("homelab", "coordinator"):
            p.append(f"pinned alert_steward_pins[{pin['label']}].repo: must be homelab or coordinator")
        if pin.get("role") not in PIN_ROLES:
            p.append(f"pinned alert_steward_pins[{pin['label']}].role: must be one of {', '.join(PIN_ROLES)}")
        if "alert" not in pin["needle"].lower():
            p.append(f"pinned alert_steward_pins[{pin['label']}].needle: must contain alert")
        if pin["label"] in seen:
            p.append(f"pinned alert_steward_pins[{pin['label']}].label: duplicate")
        seen.add(pin["label"])
    rows = {a.get("name"): a for a in _agents(reg) if isinstance(a.get("name"), str)}
    home = rows.get(HOMELAB_ROW)
    if home is None:
        return p + [f"agents[{HOMELAB_ROW}]: no such row (the alert steward is folded into it)"]
    for pin in pins:
        label, role = pin.get("label"), pin.get("role")
        if not isinstance(label, str) or role not in PIN_ROLES:
            continue
        field, other = PIN_ROLES[role], PIN_ROLES["related" if role == "replaces" else "replaces"]
        if label not in _strs(home.get(field)):
            p.append(f'agents[{HOMELAB_ROW}].{field}: missing "{label}"')
        if label in _strs(home.get(other)):
            p.append(f'agents[{HOMELAB_ROW}].{other}: "{label}" is a {role} pin; it belongs in {field}')
    labels = {x.get("label") for x in pins}
    for a in rows.values():
        if a is home:
            continue
        for f in ("replaces", "related_old_names"):
            for r in _strs(a.get(f)):
                if ALERT_RX.search(r) or r in labels:
                    p.append(f"agents[{a.get('name')}].{f}: {r!r} names the alert steward; it belongs on {HOMELAB_ROW} only")
    for a in rows.values():
        fields = [a.get("name"), a.get("brain"), a.get("host")] + [t.get("trigger") for t in _triggers(a)]
        if any(ALERT_RX.search(str(f)) for f in fields):
            p.append(f"agents[{a.get('name')}]: name, brain, host and triggers must not name alert-steward (listed as {HOMELAB_ROW} only)")
    note = home.get("note") if isinstance(home.get("note"), str) else ""
    for lit in ("alert-steward", "R-55"):
        if lit not in note:
            p.append(f"agents[{HOMELAB_ROW}].note: must contain {lit!r}")
    return p


def threads(reg, keys):
    brains = {a.get("brain") for a in _agents(reg) if isinstance(a.get("brain"), str)}
    return [f"steward-threads.json key {k}: no row has brain thread:{k} (orphan durable thread)" for k in keys if "thread:" + k not in brains]


def _tree_text(root, prefix, rel):
    f = Path(root) / rel[len(prefix) + 1:]
    return f.read_text(encoding="utf-8", errors="replace") if f.is_file() else None


def live_alert(ctx, repo, root, prefix):
    """Each pinned needle is still in the real file. That is all: an unrelated edit that mentions alert-steward does not fail this."""
    p = []
    for pin in ctx["pins"]:
        if pin.get("repo") != repo or not isinstance(pin.get("file"), str) or not isinstance(pin.get("needle"), str) or not pin["file"].startswith(prefix + "/"):
            continue
        text = _tree_text(root, prefix, pin["file"])
        if text is None:
            p.append(f'pin "{pin["label"]}": needle not found in {pin["file"]} (file missing)')
        elif pin["needle"] not in text:
            p.append(f'pin "{pin["label"]}": needle not found in {pin["file"]}')
    return p


# ---- main ----

def build_ctx(args):
    ts = read_text(args.stewards_ts, "stewards.ts")
    pinned = read_json(args.pinned, "pinned-sources.json")
    if not isinstance(pinned, dict):
        raise InputError("pinned-sources.json: not an object")
    ctx = {
        "steward_specs": parse_stewards(ts),
        "k8s_specs": parse_k8s_stewards(ts),
        "approvals": parse_approvals(read_text(args.approvals, "schedule-approvals.yaml")),
        "pins": [x for x in pinned.get("alert_steward_pins", []) if isinstance(x, dict)] if isinstance(pinned.get("alert_steward_pins", []), list) else [],
    }
    seats = read_json(args.seats, "seats.json")
    if not isinstance(seats, dict) or not isinstance(seats.get("seats"), dict) or not seats["seats"]:
        raise InputError("seats.json: no `seats` object")
    ctx["seats"] = set(seats["seats"])
    ctx["k8s_dirs"] = tree_k8s_dirs(args.k8s_dir) if args.k8s_dir else list(pinned.get("k8s_steward_dirs", []))
    ctx["lead_types"] = tree_lead_types(args.leads_dir) if args.leads_dir else dict(pinned.get("lead_types", {}))
    if not ctx["k8s_dirs"] or not ctx["lead_types"]:
        raise InputError("pinned-sources.json: no k8s_steward_dirs or lead_types")
    return ctx


def log_path():
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "check-agents-register", "log.jsonl")


def log_run(started, outcome, code, **extra):
    """Append one JSON line for this run (design principle 14). A log that cannot be written never changes the exit code."""
    record = {"ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "script": "check-agents-register.py", "action": "check",
              "outcome": outcome, "exit": code, "duration_ms": round((time.monotonic() - started) * 1000), **extra}
    try:
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        pass  # the log is a record, not a dependency of the verdict


def run(args):
    """(exit code, log fields). Prints the verdict."""
    reg = read_json(args.register, "agents.json")
    if not isinstance(reg, dict):
        raise InputError("agents.json: not an object")
    ctx = build_ctx(args)
    problems = shape(reg, ctx) + coverage(reg, ctx) + alert_steward(reg, ctx)
    mode = "live" if (args.k8s_dir or args.leads_dir) else "pinned"
    if args.k8s_dir:
        problems += live_alert(ctx, "homelab", Path(args.k8s_dir), "k8s")
    if args.leads_dir:
        problems += live_alert(ctx, "coordinator", Path(args.leads_dir), "leads")
    if args.threads_file:
        tj = read_json(args.threads_file, "steward-threads.json")
        if not isinstance(tj, dict):
            raise InputError("steward-threads.json: not an object")
        problems += threads(reg, sorted(tj))
    fields = {"mode": mode, "agents": len(_agents(reg)), "threads_file": bool(args.threads_file), "problem_count": len(problems)}
    if problems:
        for line in problems:
            print(line)
        print(f"{len(problems)} problem(s)")
        return 1, {**fields, "problems": problems[:50]}
    print(f"ok: {len(reg['agents'])} agents; k8s dirs {'live' if args.k8s_dir else 'pinned'}, lead types {'live' if args.leads_dir else 'pinned'}, threads file {'checked' if args.threads_file else 'not given'} ({mode} mode)")
    return 0, fields


def main(argv=None):
    started = time.monotonic()
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    for k, v in DEFAULTS.items():
        ap.add_argument("--" + k.replace("_", "-"), default=str(v))
    ap.add_argument("--k8s-dir", help="an extracted homelab repo's k8s folder (never a working tree)")
    ap.add_argument("--leads-dir", help="an extracted coordinator repo's leads folder (never a working tree)")
    ap.add_argument("--threads-file", help="steward-threads.json: every key must be some row's thread: brain")
    try:
        args = ap.parse_args(argv)
    except SystemExit as stop:  # a usage error (exit 2) or --help (exit 0): both leave a record
        code = stop.code if isinstance(stop.code, int) else 2
        log_run(started, "ok" if code == 0 else "refused", code, **({"reason": "help"} if code == 0 else {"reason": "usage"}))
        raise
    try:
        code, fields = run(args)
    except InputError as e:
        print(f"check-agents-register: {e}", file=sys.stderr)
        log_run(started, "refused", 2, reason=str(e))
        return 2
    except Exception as e:  # a bug here must not be silent in the log
        log_run(started, "error", 1, reason=type(e).__name__)
        raise
    log_run(started, "failed" if code else "ok", code, **fields)
    return code


if __name__ == "__main__":
    sys.exit(main())
