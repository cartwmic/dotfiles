#!/usr/bin/env python3
"""Compliance signals per seat: hindsight use (calls per tool, and retains carrying a project: tag), release/bump scripts, hook refusals, reviewer-brief reads by any tool.
    nice -n 10 python3 compliance_grep.py --start ISO_START [--end ISO_END] [--out DIR]   (--out defaults to $AUDIT_OUT/instructions)
Counts tool_use blocks (deduped by tool_use id) in assistant messages inside the window (--start up to --end, when given), and refusal strings in tool results.
Seat comes from <out>/sessions.jsonl (path -> seat_label). Output: <out>/compliance.json"""
import argparse, datetime as dt, json, os, re
from collections import Counter, defaultdict
ap = argparse.ArgumentParser(); ap.add_argument("--start", required=True); ap.add_argument("--end", default=""); ap.add_argument("--out", default=os.path.join(os.environ.get("AUDIT_OUT") or os.path.join(os.path.expanduser("~"), ".local", "state", "steward-checks", "audit-1116"), "instructions")); a = ap.parse_args()
start = dt.datetime.fromisoformat(a.start.replace("Z", "+00:00")); ss = start.strftime("%Y-%m-%dT%H:%M:%S")
es = dt.datetime.fromisoformat(a.end.replace("Z", "+00:00")).strftime("%Y-%m-%dT%H:%M:%S") if a.end else ""   # no --end: open-ended
P = os.path.expanduser("~/.claude/projects")
seat = {}
for l in open(os.path.join(a.out, "sessions.jsonl")):
    d = json.loads(l); seat[d["path"]] = ("subagent" if d["is_sub"] else d["seat_label"])
BASH = {"loop_engine_bump": r"loop_engine_bump", "agent_kit_bump": r"agent_kit_bump", "release_prep": r"release-prep|release\.yml",
        "git_describe_tags": r"git describe --tags", "reviewer_brief_cat": r"(cat|sed|head|bat|less)\b[^|;&]*reviewer-brief",
        "design_principles_cat": r"(cat|sed|head|bat|less)\b[^|;&]*design-principles", "findings_contract_cat": r"(cat|sed|head)\b[^|;&]*findings-contract",
        "pr_decisions_check": r"pr-decisions-check", "merge_pr_sh": r"merge-pr\.sh"}
BASHRX = {k: re.compile(v) for k, v in BASH.items()}
REFUSE = {"sleep_poll_refused": "sleep-poll loop is refused", "pr_decisions_missing": "Decisions line is missing", "flake_runs_refused": "refuses --runs",
          "playbook_rule_refusal": "ledger refus", "kill_pattern_refused": "refuse_pattern_kill"}
res = defaultdict(Counter); seen = set()
for dp, dn, fn in os.walk(P):
    for f in fn:
        if not f.endswith(".jsonl"): continue
        p = os.path.join(dp, f)
        try:
            if os.path.getmtime(p) < start.timestamp(): continue
        except OSError: continue
        rel = os.path.relpath(p, P); s = seat.get(rel.replace(os.sep, "/"), "unmapped")
        for line in open(p, errors="replace"):
            if '"type":"assistant"' in line:
                if '"tool_use"' not in line: continue
                try: r = json.loads(line)
                except ValueError: continue
                if (r.get("timestamp") or "")[:19] < ss or (es and (r.get("timestamp") or "")[:19] >= es): continue
                for b in (r.get("message") or {}).get("content") or []:
                    if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("id") in seen: continue
                    seen.add(b.get("id")); nm = b.get("name") or ""; inp = b.get("input") or {}
                    if nm.startswith("mcp__hindsight__"): res[s]["hindsight:" + nm[16:]] += 1
                    if nm in ("mcp__hindsight__retain", "mcp__hindsight__sync_retain") and any(str(t).startswith("project:") for t in (inp.get("tags") or [])):
                        res[s]["hindsight:retain_project_tagged"] += 1   # tagged share = this / (retain + sync_retain); the guide's tag rule
                    if nm == "Read":
                        fp = str(inp.get("file_path", ""))
                        for k in ("reviewer-brief.md", "design-principles.md", "findings-contract.md", "COMMON.md"):
                            if fp.endswith(k): res[s]["Read:" + k] += 1
                    if nm == "Bash":
                        c = str(inp.get("command", ""))
                        for k, rx in BASHRX.items():
                            if rx.search(c): res[s]["bash:" + k] += 1
            elif '"tool_result"' in line:
                hits = [k for k, sub in REFUSE.items() if sub in line]
                if not hits: continue
                try: r = json.loads(line)
                except ValueError: continue
                if (r.get("timestamp") or "")[:19] < ss or (es and (r.get("timestamp") or "")[:19] >= es): continue   # same window as the tool_use lines
                for k in hits: res[s]["refusal:" + k] += 1
json.dump({k: dict(v) for k, v in res.items()}, open(os.path.join(a.out, "compliance.json"), "w"), indent=1, sort_keys=True)
tot = Counter()
for v in res.values(): tot.update(v)
print(json.dumps(dict(tot), indent=1, sort_keys=True))
