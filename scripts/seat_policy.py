"""The seat policy as data: load and check seats.json, and project it for one harness.

dot_local/share/agent-harness/seats/seats.json holds every seat's contract once, in harness-neutral fields: tool classes, MCP scope, skills, compaction
window, advisor and effort. Per-harness mapping hangs off those fields (the `harnesses` maps, `tool_classes.<k>.harnesses`, `mcp_scopes.<k>.harnesses`).
This module is the kernel: it reads that file, refuses a malformed one, answers `project(harness, seat)`, and holds the conformance matrix (every policy
item x every harness: supported, limit with a doc and test on disk, or todo).
The adapters are thin: .chezmoitemplates/fleet_seat (Claude Code seat files), .chezmoitemplates/pi_settings_desired (Pi), and
scripts/render_seat_models.py (seats/models.json, which the T3 workflows read). Contract: seats/CONTRACT.md. Conformance: tests/seat-policy.

    python3 scripts/seat_policy.py [--policy FILE]   # check the file, print each seat's projection, log the run
"""
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True  # a __pycache__ here would land in a chezmoi-managed folder

REPO = Path(__file__).resolve().parents[1]
SEATS_DIR = REPO / "dot_local/share/agent-harness/seats"
SEATS_JSON = SEATS_DIR / "seats.json"
HARNESSES = ("claude", "antigravity", "pi", "codex", "cursor")
REQUIRED_POLICY_ITEMS = ("tool_classes", "mcp_scope", "skills", "compaction_window", "advisor", "effort")
CELL_STATES = ("supported", "limit", "todo")
CAPABILITIES = ("read-only", "worker", "lead", "coordinator", "chat")
EFFORTS = ("low", "medium", "high", "xhigh")
INSTRUCTIONS = ("full", "worker")
SIDES = ("personal", "work")
SEAT_HARNESS_KEYS = {"claude": frozenset({"seat_file", "seat_default_model"}), "antigravity": frozenset(), "pi": frozenset(),
                     "codex": frozenset(), "cursor": frozenset()}
NO_EFFORT_OPTION = ("codex", "cursor")  # their effort option is not probed yet: null until an adapter probes it


class PolicyError(ValueError):
    """seats.json is malformed (the message says where)."""


def load(path=SEATS_JSON):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _unset(value):
    return isinstance(value, str) and value.startswith("unset:")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _relpath(value):
    return _text(value) and not value.startswith("/") and ".." not in value.split("/")


def _ref(problems, where, key, models):
    if key not in models:
        problems.append("%s: %r is not in models" % (where, key))


def _harnesses(policy, problems):
    table = policy.get("harnesses")
    if not isinstance(table, dict) or set(table) != set(HARNESSES):
        problems.append("harnesses must have exactly the keys %s" % ", ".join(HARNESSES))
        return
    for name, block in table.items():
        option = block.get("effort_option") if isinstance(block, dict) and set(block) == {"effort_option"} else "bad"
        if option == "bad" or (option is None and name not in NO_EFFORT_OPTION) or (option is not None and not _text(option)):
            problems.append("harnesses.%s.effort_option must be a name (null only for %s)" % (name, ", ".join(NO_EFFORT_OPTION)))


def _policy_items(policy, problems):
    items = policy.get("policy_items")
    if not isinstance(items, list) or not all(_text(i) for i in items) or len(set(items)) != len(items) or not set(REQUIRED_POLICY_ITEMS) <= set(items):
        problems.append("policy_items must be unique names that include %s" % ", ".join(REQUIRED_POLICY_ITEMS))
        return []
    return items


def _cell(where, cell, repo_root):
    if not isinstance(cell, dict) or cell.get("state") not in CELL_STATES:
        return ["%s needs a state: one of %s" % (where, ", ".join(CELL_STATES))]
    state = cell["state"]
    if state != "limit":
        return [] if set(cell) == {"state"} else ["%s: %s takes no doc or test" % (where, state)]
    if set(cell) != {"state", "doc", "test"}:
        return ["%s: a limit has exactly state, doc and test" % where]
    problems = []
    for field in ("doc", "test"):
        rel = cell[field]
        if not _relpath(rel):
            problems.append("%s.%s %r must be a relative path inside the repo" % (where, field, rel))
        elif repo_root is not None and not (Path(repo_root) / rel).is_file():
            problems.append("%s.%s: %s does not exist" % (where, field, rel))
    return problems


def _conformance(policy, items, repo_root, problems):
    table = policy.get("conformance")
    if not isinstance(table, dict) or set(table) != set(HARNESSES):
        problems.append("conformance must have exactly the harnesses %s" % ", ".join(HARNESSES))
        return
    for harness in HARNESSES:
        row = table[harness]
        if not isinstance(row, dict):
            problems.append("conformance.%s must be an object of policy items" % harness)
            continue
        for item in items:
            if item not in row:
                problems.append("conformance.%s.%s: missing cell" % (harness, item))
        for item, cell in row.items():
            where = "conformance.%s.%s" % (harness, item)
            if item not in items:
                problems.append("%s: item not listed in policy_items" % where)
            else:
                problems.extend(_cell(where, cell, repo_root))


def _tool_classes(policy, problems):
    classes = policy.get("tool_classes")
    if not isinstance(classes, dict) or not classes:
        problems.append("tool_classes must be a non-empty object")
        return
    for name, c in classes.items():
        where = "tool_classes.%s" % name
        harnesses = c.get("harnesses") if isinstance(c, dict) else None
        if not isinstance(c, dict) or not _text(c.get("description")) or not isinstance(harnesses, dict) or not set(harnesses) <= set(HARNESSES):
            problems.append("%s needs a description and harnesses (only %s)" % (where, ", ".join(HARNESSES)))
            continue
        tools = harnesses.get("claude")
        if not isinstance(tools, list) or not tools or not all(_text(t) for t in tools):
            problems.append("%s.harnesses.claude must be a non-empty list of tool names" % where)


def _mcp_scopes(policy, problems):
    scopes = policy.get("mcp_scopes")
    if not isinstance(scopes, dict) or not scopes:
        problems.append("mcp_scopes must be a non-empty object")
        return
    for name, scope in scopes.items():
        where = "mcp_scopes.%s" % name
        servers = scope.get("servers") if isinstance(scope, dict) else None
        if not isinstance(servers, list) or not all(_text(s) for s in servers) or len(set(servers)) != len(servers):
            problems.append("%s.servers must be unique names" % where)
        claude = (scope.get("harnesses") or {}).get("claude") if isinstance(scope, dict) and isinstance(scope.get("harnesses"), dict) else None
        if not isinstance(claude, dict) or not _text(claude.get("file")):
            problems.append("%s.harnesses.claude needs a file" % where)


def _models(policy, problems):
    models = policy.get("models")
    if not isinstance(models, dict) or not models:
        problems.append("models must be a non-empty object")
        return {}
    seen = {}
    for key, m in models.items():
        where = "models.%s" % key
        if not isinstance(m, dict):
            problems.append("%s must be an object" % where)
            continue
        if "option" in m:
            problems.append("%s.option is replaced by effort (version 2)" % where)
        if m.get("harness") not in HARNESSES:
            problems.append("%s.harness must be one of %s" % (where, ", ".join(HARNESSES)))
        for field in ("label", "model"):
            if not _text(m.get(field)):
                problems.append("%s needs %s" % (where, field))
        if m.get("effort") not in EFFORTS:
            problems.append("%s.effort must be one of %s" % (where, ", ".join(EFFORTS)))
        pair = (m.get("harness"), m.get("model"), m.get("effort"))
        if pair in seen:
            problems.append("%s repeats %s (same harness, model and effort): seats must share one entry" % (where, seen[pair]))
        seen[pair] = key
        if m.get("harness") == "antigravity" and not _text(m.get("instance")):
            problems.append("%s runs on antigravity, so it needs the Antigravity instance it runs under" % where)
        if m.get("harness") != "antigravity" and "instance" in m:
            problems.append("%s.instance is only for an antigravity model" % where)
        providers = (m.get("pi") or {}).get("providers", {})
        if "pi" in m and not (providers and set(providers) <= set(SIDES) and all(_text(v) for v in providers.values())):
            problems.append("%s.pi.providers must name a provider for personal and/or work" % where)
    return models


def _pi(policy, models, problems):
    pi = policy.get("pi") or {}
    _ref(problems, "pi.defaultModel", pi.get("defaultModel"), models)
    for side, key in (pi.get("subagentModel") or {}).items():
        _ref(problems, "pi.subagentModel.%s" % side, key, models)
    for side, keys in (pi.get("thinkingLevels") or {}).items():
        if side not in SIDES:
            problems.append("pi.thinkingLevels.%s: side must be personal or work" % side)
        for key in keys:
            _ref(problems, "pi.thinkingLevels.%s" % side, key, models)
            if key in models and side not in (models[key].get("pi") or {}).get("providers", {}):
                problems.append("pi.thinkingLevels.%s: %s has no Pi provider for that side" % (side, key))


def _seat_harnesses(where, block, claude_seat_model_unset, problems):
    if not isinstance(block, dict) or not set(block) <= set(HARNESSES):
        problems.append("%s.harnesses must be an object keyed by harness (only %s)" % (where, ", ".join(HARNESSES)))
        return
    for harness, keys in block.items():
        if not isinstance(keys, dict) or not set(keys) <= SEAT_HARNESS_KEYS[harness] or not all(isinstance(v, bool) for v in keys.values()):
            problems.append("%s.harnesses.%s takes only %s, as booleans" % (where, harness, ", ".join(sorted(SEAT_HARNESS_KEYS[harness])) or "no keys"))
        elif keys.get("seat_default_model") and claude_seat_model_unset:
            problems.append("%s.harnesses.claude.seat_default_model needs a model" % where)


def _seat(where, s, seats_dir, seats, models, policy, problems):
    if "claude" in s:
        problems.append("%s.claude is replaced by the neutral seat fields (version 2)" % where)
    if "variant_of" in s:
        if s["variant_of"] not in seats:
            problems.append("%s.variant_of: %r is not a seat" % (where, s["variant_of"]))
        _ref(problems, where + ".model", s.get("model"), models)
        return
    if s.get("capability") not in CAPABILITIES:
        problems.append("%s.capability must be one of %s" % (where, ", ".join(CAPABILITIES)))
    playbook = s.get("playbook", "")
    if not _text(playbook):
        problems.append("%s needs a playbook (a path, or none: and the reason)" % where)
    elif not playbook.startswith("none:") and not (Path(seats_dir) / playbook).is_file():
        problems.append("%s.playbook %s does not exist" % (where, playbook))
    if _unset(s.get("model")):
        if len(s["model"].split(":", 1)[1].strip()) < 5:
            problems.append("%s.model: unset: needs a reason" % where)
    else:
        _ref(problems, where + ".model", s.get("model"), models)
    if not _text(s.get("instance")):
        problems.append("%s needs an instance" % where)
    for extra in s.get("extra_reviewers", []):
        _ref(problems, where + ".extra_reviewers", extra.get("model"), models)
        if "instance" in extra:
            problems.append("%s.extra_reviewers %r must not carry an instance: it comes from the model's catalog entry" % (where, extra.get("name")))
        if extra.get("model") in models and models[extra["model"]].get("harness") != "antigravity":
            problems.append("%s.extra_reviewers %r must be a model on the antigravity harness" % (where, extra.get("name")))
    if s.get("instructions") not in INSTRUCTIONS:
        problems.append("%s.instructions must be one of %s" % (where, ", ".join(INSTRUCTIONS)))
    classes = policy.get("tool_classes") if isinstance(policy.get("tool_classes"), dict) else {}
    deny = s.get("deny_tool_classes")
    if not isinstance(deny, list) or len(set(deny)) != len(deny) or not all(c in classes for c in deny):
        problems.append("%s.deny_tool_classes must be unique keys of tool_classes" % where)
    if s.get("mcp_scope") not in (policy.get("mcp_scopes") or {}):
        problems.append("%s.mcp_scope must be a key of mcp_scopes" % where)
    skills = s.get("skills")
    if not isinstance(skills, dict) or set(skills) != {"keep"} or not isinstance(skills["keep"], list) \
            or not all(_text(k) for k in skills["keep"]) or len(set(skills["keep"])) != len(skills["keep"]):
        problems.append("%s.skills must be {keep: [unique names]}" % where)
    window = s.get("compaction_window")
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        problems.append("%s.compaction_window must be a positive integer" % where)
    advisor = s.get("advisor")
    if not isinstance(advisor, dict) or not isinstance(advisor.get("enabled"), bool) or not set(advisor) <= {"enabled", "model"}:
        problems.append("%s.advisor must be {enabled: true|false} with an optional model" % where)
    elif "model" in advisor:
        _ref(problems, where + ".advisor.model", advisor["model"], models)
        if advisor["enabled"] is not True:
            problems.append("%s.advisor.model needs enabled: true" % where)
    if "harnesses" in s:
        _seat_harnesses(where, s["harnesses"], _unset(s.get("model")), problems)


def validate(policy, seats_dir=SEATS_DIR, repo_root=REPO):
    """Every problem found, as plain sentences (an empty list means the file is sound).

    repo_root: when given, every `limit` doc and test must exist under it. The repo's checks pass the checkout; a deployed copy passes None."""
    if not isinstance(policy, dict):
        return ["seats.json must be a JSON object"]
    problems = []
    if policy.get("version") != 2:
        problems.append("version must be 2")
    _harnesses(policy, problems)
    items = _policy_items(policy, problems)
    _conformance(policy, items, repo_root, problems)
    _tool_classes(policy, problems)
    _mcp_scopes(policy, problems)
    models = _models(policy, problems)
    _pi(policy, models, problems)
    seats = policy.get("seats")
    if not isinstance(seats, dict) or not seats:
        return problems + ["seats must be a non-empty object"]
    for name, s in seats.items():
        if not isinstance(s, dict):
            problems.append("seats.%s must be an object" % name)
            continue
        _seat("seats.%s" % name, s, seats_dir, seats, models, policy, problems)
    return problems


def check(policy=None):
    policy = load() if policy is None else policy
    problems = validate(policy)
    if problems:
        raise PolicyError("; ".join(problems))
    return policy


def has_claude_seat_file(seat_def):
    """A seat has a Claude Code seat file unless it is a variant of another seat or says `harnesses.claude.seat_file: false`."""
    if "variant_of" in seat_def:
        return False
    return bool(((seat_def.get("harnesses") or {}).get("claude") or {}).get("seat_file", True))


def claude_seats(policy):
    return [name for name, d in policy["seats"].items() if has_claude_seat_file(d)]


def claude_deny(policy, seat):
    """The Claude Code tool names a seat denies: the tool classes it lists, in its order."""
    return [tool for cls in policy["seats"][seat]["deny_tool_classes"] for tool in policy["tool_classes"][cls]["harnesses"]["claude"]]


def conformance_summary(policy):
    """Cells by state and by harness, for the logs. Tolerant of a broken policy: a failure is logged too."""
    table = policy.get("conformance") if isinstance(policy, dict) else None
    table = table if isinstance(table, dict) else {}
    by_state = {state: 0 for state in CELL_STATES}
    by_harness, total = {}, 0
    for harness, row in table.items():
        cells = row.values() if isinstance(row, dict) else []
        by_harness[harness] = len(cells)
        total += len(cells)
        for cell in cells:
            state = cell.get("state") if isinstance(cell, dict) else None
            if state in by_state:
                by_state[state] += 1
    return {"total_cells": total, "cells_by_state": by_state, "cells_by_harness": by_harness}


def _entry(policy, key, instance):
    m = policy["models"][key]
    return {"label": m["label"], "instanceId": instance, "model": m["model"], "options": [{"id": policy["harnesses"][m["harness"]]["effort_option"], "value": m["effort"]}]}


def project(harness, seat, profile="personal", policy=None):
    """What `harness` runs for `seat`: a dict, or the string "unsupported: <reason>".

    claude: {label, instanceId, model, options} for the model the seat's Claude Code instance runs
    antigravity: the same shape, for a model Antigravity runs (the seat's own model, or a cross-reviewer)
    pi: {model} as <provider>/<id> for the profile ("personal" or "work")
    codex, cursor: {label, model, effort}, with options only when the harness has an effort option (none is probed yet)
    """
    policy = check() if policy is None else policy
    if harness not in HARNESSES:
        raise PolicyError("unknown harness %r" % harness)
    if profile not in ("personal", "axon-work-computer", *SIDES):
        raise PolicyError("unknown profile %r" % profile)
    side = "personal" if profile == "personal" else "work"
    seats = policy["seats"]
    if seat not in seats:
        raise PolicyError("unknown seat %r" % seat)
    s = seats[seat]
    base = seats[s["variant_of"]] if "variant_of" in s else s
    key = s["model"]
    if _unset(key):
        return "unsupported: " + key.split(":", 1)[1].strip()
    model = policy["models"][key]
    if harness == "claude":
        if model["harness"] != "claude":
            return "unsupported: the seat runs %s" % model["harness"]
        if not has_claude_seat_file(base):
            return "unsupported: no Claude Code seat file"
        return _entry(policy, key, base["instance"])
    if harness == "antigravity":
        if model["harness"] == "antigravity":
            return _entry(policy, key, model["instance"])
        for extra in base.get("extra_reviewers", []):
            if policy["models"][extra["model"]]["harness"] == "antigravity":
                return _entry(policy, extra["model"], policy["models"][extra["model"]]["instance"])
        return "unsupported: the seat runs %s" % model["harness"]
    if harness in ("codex", "cursor"):
        if model["harness"] != harness:
            return "unsupported: the seat runs %s" % model["harness"]
        out = {"label": model["label"], "model": model["model"], "effort": model["effort"]}
        option = policy["harnesses"][harness]["effort_option"]
        if _text(option):
            out["options"] = [{"id": option, "value": model["effort"]}]
        return out
    provider = (model.get("pi") or {}).get("providers", {}).get(side)
    if not provider:
        return "unsupported: %s has no Pi provider on the %s profile" % (key, side)
    return {"model": "%s/%s" % (provider, model["model"])}


def _run_harness(policy, seat):
    """The harness (claude or antigravity) a seat's own model runs on; a PolicyError if it is unset or runs elsewhere, so models.json never holds a stray string."""
    s = policy["seats"][seat]
    key = s["model"]
    if _unset(key):
        raise PolicyError("seat %s has no model to put in models.json: %s" % (seat, key))
    harness = policy["models"][key]["harness"]
    if harness not in ("claude", "antigravity"):
        raise PolicyError("seat %s runs %s, which models.json cannot launch (only claude or antigravity)" % (seat, harness))
    return harness


def seat_models(policy=None):
    """The seats/models.json document (the shape load-seat-models.ts reads): coordinator, lead, planner, builder, builder_small, scout, reviewers.

    Each seat is projected through the harness its own model runs on (Claude Code or Antigravity)."""
    policy = check() if policy is None else policy
    out = {"version": 1}
    for seat in ("coordinator", "lead", "planner", "builder", "builder_small", "scout"):
        out[seat] = project(_run_harness(policy, seat), seat, policy=policy)
    reviewer = policy["seats"]["reviewer"]
    out["reviewers"] = [{"name": reviewer["reviewer_name"], **project("claude", "reviewer", policy=policy)}]
    for extra in reviewer.get("extra_reviewers", []):
        out["reviewers"].append({"name": extra["name"], **_entry(policy, extra["model"], policy["models"][extra["model"]]["instance"])})
    return out


def log_path():
    return Path(os.environ.get("SEAT_POLICY_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "agent-harness", "seat-policy.jsonl"))


def _log_run(started, outcome, exit_code, policy_path, summary=None, problems=None):
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": str(uuid.uuid4()), "script": "seat_policy.py", "action": "project",
              "outcome": outcome, "exit_code": exit_code, "duration_ms": round((time.monotonic() - started) * 1000), "policy_path": str(policy_path),
              "cells_by_state": (summary or {}).get("cells_by_state"), "problems": problems or []}
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        pass  # a log that cannot be written never changes the exit code


USAGE = "usage: python3 scripts/seat_policy.py [--policy FILE]"


def main(argv=None):
    started = time.monotonic()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == []:
        path = SEATS_JSON
    elif len(argv) == 2 and argv[0] == "--policy":
        path = Path(argv[1])
    else:
        _log_run(started, "refused", 2, "", problems=[USAGE])
        print(USAGE, file=sys.stderr)
        return 2
    try:
        policy = load(path)
        problems = validate(policy)
        if problems:
            raise PolicyError("; ".join(problems))
    except (PolicyError, OSError, ValueError) as e:
        _log_run(started, "refused", 1, path, problems=[str(e)])
        print("seat_policy: %s" % e, file=sys.stderr)
        return 1
    for seat in policy["seats"]:
        for harness in HARNESSES:
            print("%-14s %-12s %s" % (seat, harness, json.dumps(project(harness, seat, policy=policy))))
    _log_run(started, "ok", 0, path, summary=conformance_summary(policy))
    return 0


if __name__ == "__main__":
    sys.exit(main())
