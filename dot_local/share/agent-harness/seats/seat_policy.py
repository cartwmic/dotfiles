"""The seat policy as data: load and check seats.json, and project it for one harness.

seats/seats.json (beside this file) holds every seat's contract once, in harness-neutral fields: tool classes, MCP scope, skills, compaction
window, advisor and effort. Per-harness mapping hangs off those fields (the `harnesses` maps, `tool_classes.<k>.harnesses`, `mcp_scopes.<k>.harnesses`).
This module is the kernel: it reads that file, refuses a malformed one, answers `project(harness, seat)`, and holds the conformance matrix (every policy
item x every harness: supported, limit with a doc and test on disk, or todo).
The adapters are thin: .chezmoitemplates/fleet_seat (Claude Code seat files) and .chezmoitemplates/pi_settings_desired (Pi). Which model
a seat runs is not in this file: it is ~/.config/agent-harness/seat-models.json (`seat-models show`). Contract: seats/CONTRACT.md. Conformance: tests/seat-policy.
It deploys to ~/.local/share/agent-harness/seats/seat_policy.py on the personal profile only. Run from the source tree, `REPO` is the checkout root;
a deployed copy has no checkout, so `REPO` is None and `validate` checks only the path syntax of `limit` cells.

    python3 ~/.local/share/agent-harness/seats/seat_policy.py [--policy FILE]   # check the file, print each seat's projection, log the run
    (from the source tree: python3 dot_local/share/agent-harness/seats/seat_policy.py [--policy FILE])
"""
import json
import os
import sys
import time

# No pathlib, uuid or datetime at import time: the guard runs on every tool call and these add measurable start-up (the warm p95 gate).
sys.dont_write_bytecode = sys.pycache_prefix is None  # bytecode is written only under the hook's -X pycache_prefix (outside the deployed folder)


def _up(path, levels):
    for _ in range(levels):
        path = os.path.dirname(path)
    return path


HERE = os.path.dirname(os.path.realpath(__file__))
# The checkout root, when this file runs from the source tree (dot_local/share/agent-harness/seats). None when deployed.
REPO = _up(HERE, 4) if os.path.basename(_up(HERE, 3)) == "dot_local" else None
SEATS_DIR = HERE
SEATS_JSON = os.path.join(SEATS_DIR, "seats.json")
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
    with open(path, encoding="utf-8") as f:
        return json.loads(f.read())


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
        keys = set(block) if isinstance(block, dict) else set()
        option = block.get("effort_option") if keys <= {"effort_option", "native_deny"} and "effort_option" in keys else "bad"
        if option == "bad" or (option is None and name not in NO_EFFORT_OPTION) or (option is not None and not _text(option)):
            problems.append("harnesses.%s.effort_option must be a name (null only for %s)" % (name, ", ".join(NO_EFFORT_OPTION)))
        if "native_deny" in keys and not isinstance(block["native_deny"], bool):
            problems.append("harnesses.%s.native_deny must be true or false" % name)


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
        elif repo_root is not None and not os.path.isfile(os.path.join(repo_root, rel)):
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
    seen = {}  # (harness, tool name) -> class, to refuse one name in two classes for the same harness
    for name, c in classes.items():
        where = "tool_classes.%s" % name
        harnesses = c.get("harnesses") if isinstance(c, dict) else None
        if not isinstance(c, dict) or not _text(c.get("description")) or not isinstance(harnesses, dict) or not set(harnesses) <= set(HARNESSES):
            problems.append("%s needs a description and harnesses (only %s)" % (where, ", ".join(HARNESSES)))
            continue
        tools = harnesses.get("claude")
        if not isinstance(tools, list) or not tools or not all(_text(t) for t in tools):
            problems.append("%s.harnesses.claude must be a non-empty list of tool names" % where)
        for harness, names in harnesses.items():
            # claude is required above; the other harnesses' lists are optional and read by nothing yet
            if not isinstance(names, list) or not names or not all(_text(t) for t in names) or len(set(names)) != len(names):
                problems.append("%s.harnesses.%s must be a non-empty list of unique tool names" % (where, harness))
                continue
            for tool in names:
                if (harness, tool) in seen:
                    problems.append("%s: %s is in %s and %s for %s" % (where, tool, seen[(harness, tool)], name, harness))
                seen[(harness, tool)] = name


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


def _seat_harnesses(where, block, no_model, problems):
    if not isinstance(block, dict) or not set(block) <= set(HARNESSES):
        problems.append("%s.harnesses must be an object keyed by harness (only %s)" % (where, ", ".join(HARNESSES)))
        return
    for harness, keys in block.items():
        if not isinstance(keys, dict) or not set(keys) <= SEAT_HARNESS_KEYS[harness] or not all(isinstance(v, bool) for v in keys.values()):
            problems.append("%s.harnesses.%s takes only %s, as booleans" % (where, harness, ", ".join(sorted(SEAT_HARNESS_KEYS[harness])) or "no keys"))
        elif keys.get("seat_default_model") and no_model:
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
    elif not playbook.startswith("none:") and not os.path.isfile(os.path.join(seats_dir, playbook)):
        problems.append("%s.playbook %s does not exist" % (where, playbook))
    # The model a seat runs is in the seat models file, not here. A seat names a model in this file only when a template renders from it.
    if "model" in s:
        if _unset(s["model"]):
            if len(s["model"].split(":", 1)[1].strip()) < 5:
                problems.append("%s.model: unset: needs a reason" % where)
        else:
            _ref(problems, where + ".model", s["model"], models)
    if "instance" in s and not _text(s["instance"]):
        problems.append("%s.instance must be text" % where)
    if "model" in s and not _unset(s["model"]) and not _text(s.get("instance")):
        problems.append("%s names a model, so it needs an instance" % where)
    if "extra_reviewers" in s or "reviewer_name" in s:
        problems.append("%s: extra_reviewers and reviewer_name were removed; the reviewers are in the seat models file" % where)
    if s.get("instructions") not in INSTRUCTIONS:
        problems.append("%s.instructions must be one of %s" % (where, ", ".join(INSTRUCTIONS)))
    classes = policy.get("tool_classes") if isinstance(policy.get("tool_classes"), dict) else {}
    deny = s.get("deny_tool_classes")
    if not isinstance(deny, list) or len(set(deny)) != len(deny) or not all(c in classes for c in deny):
        problems.append("%s.deny_tool_classes must be unique keys of tool_classes" % where)
    if "allow_tool_classes" in s:
        allow = s["allow_tool_classes"]
        if not isinstance(allow, list) or not allow or len(set(allow)) != len(allow) or not all(c in classes for c in allow):
            problems.append("%s.allow_tool_classes must be a non-empty list of unique keys of tool_classes" % where)
        elif isinstance(deny, list) and set(allow) & set(deny):
            problems.append("%s.allow_tool_classes and deny_tool_classes overlap" % where)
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
        _seat_harnesses(where, s["harnesses"], "model" not in s or _unset(s["model"]), problems)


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


def resolve_seat(policy, seat):
    """The seat whose contract applies: a variant_of seat resolves to its base (builder_small -> builder). None when the seat is unknown."""
    seats = policy.get("seats") or {}
    if seat not in seats:
        return None
    return seats[seat]["variant_of"] if "variant_of" in seats[seat] else seat


def dedicated_of(policy, instance_id):
    """What a dedicated-shaped instance id is: {harness, seat, route}, or None. Mirrors dedicatedOf in seats/load-seat-models.ts, the one rule
    both readers use. A route is an enabled harness's seat that its `seats` list names. A legacy id (legacy_prefix) is matched too; it is never a route."""
    adapters = policy.get("t3_adapters") if isinstance(policy, dict) else None
    if not isinstance(instance_id, str) or not isinstance(adapters, dict):
        return None
    for harness, a in adapters.items():
        if not isinstance(a, dict):
            continue
        legacy = a.get("legacy_prefix")
        if isinstance(legacy, str) and instance_id.startswith(legacy) and len(instance_id) > len(legacy):
            return {"harness": harness, "seat": instance_id[len(legacy):], "route": False}
        pattern = a.get("instance_pattern")
        parts = pattern.split("{seat}") if isinstance(pattern, str) else []
        if len(parts) != 2:
            continue
        head, tail = parts
        if instance_id.startswith(head) and instance_id.endswith(tail) and len(instance_id) > len(head) + len(tail):
            seat = instance_id[len(head):len(instance_id) - len(tail)]
            return {"harness": harness, "seat": seat, "route": generates(policy, harness, seat)}
    return None


# Hand-made instance ids and their harness (exact match). Mirrors HAND_MADE in seats/load-seat-models.ts; HandMadeAgreementTest (tests/seat-models) holds them equal.
HAND_MADE = {
    "claudeAgent": "claude", "claude-hub": "claude", "coordinator": "claude", "codex": "codex", "codex-hub": "codex",
    "pi": "pi", "antigravity": "antigravity", "cursor": "cursor",
}


def adapters(policy):
    """t3_adapters as a dict, or {} when the policy has none (a missing policy gives no adapters, as readPolicy in the loader)."""
    found = policy.get("t3_adapters") if isinstance(policy, dict) else None
    return found if isinstance(found, dict) else {}


def claude_seat_names(policy):
    """The seats that have a Claude Code seat file: the only names a seat-<name> instance may use. A missing policy gives none."""
    seats = policy.get("seats") if isinstance(policy, dict) else None
    if not isinstance(seats, dict):
        return set()
    return {name for name, d in seats.items() if isinstance(d, dict) and has_claude_seat_file(d)}


def platform_ok(policy, harness):
    """The harness's `os` list names this platform. An empty list names none, so nothing is generated for it (.chezmoitemplates/t3_adapter_seats).
    The platform is sys.platform, the same string as process.platform in the loader (linux, darwin, win32)."""
    a = adapters(policy).get(harness)
    names = a.get("os") if isinstance(a, dict) else None
    return isinstance(names, list) and sys.platform in names


# The seat capabilities the T3 template generates a prefix instance for (.chezmoitemplates/t3_adapter_seats). A variant never gets one.
GENERATED_CAPABILITIES = ("lead", "worker", "read-only")
NOT_A_ROUTE = "which is not a route (retired, its harness is disabled, or its seat is not listed)"


def generated_seat_names(policy):
    """The seats a prefix instance (<prefix><seat>) is generated for: not a variant, a lead, worker or read-only capability, and computer only on
    darwin or linux. Mirrors generatedSeatNames in seats/load-seat-models.ts."""
    seats = policy.get("seats") if isinstance(policy, dict) else None
    if not isinstance(seats, dict):
        return set()
    return {name for name, d in seats.items()
            if isinstance(d, dict) and "variant_of" not in d and d.get("capability") in GENERATED_CAPABILITIES
            and (name != "computer" or sys.platform in ("darwin", "linux"))}


def seat_env_ok(seat_env):
    """The template wants an instance only where seat_env is T3_SEAT, a launch flag (text that starts with --), or a list that names COORDINATOR_SEAT."""
    if seat_env == "T3_SEAT" or (isinstance(seat_env, str) and seat_env.startswith("--")):
        return True
    return isinstance(seat_env, list) and "COORDINATOR_SEAT" in seat_env


def generates(policy, harness, seat):
    """True when the T3 template generates this harness's instance for this seat (.chezmoitemplates/t3_adapter_seats), before the platform check:
    the harness is not claude, is enabled, has a driver and a prefix or instance_pattern, has a non-empty os list and a seat_env the template
    wants, the seat is generated (generated_seat_names), and the seat is in the harness's seats list when it has one. Mirrors generates in
    seats/load-seat-models.ts."""
    a = adapters(policy).get(harness)
    if harness == "claude" or not isinstance(a, dict) or a.get("enabled") is not True or not a.get("driver"):
        return False
    if not isinstance(a.get("prefix"), str) and not isinstance(a.get("instance_pattern"), str):
        return False
    if not isinstance(a.get("os"), list) or not a["os"] or not seat_env_ok(a.get("seat_env")):
        return False
    if seat not in generated_seat_names(policy):
        return False
    return "seats" not in a or (isinstance(a["seats"], list) and seat in a["seats"])


def prefix_route(policy, instance_id):
    """What a prefix-shaped id (antigravity agy-seat-, pi pi-seat-) is: {harness, seat, route}, or None when no adapter's prefix matches. It is a
    route only when the template generates it (generates) and the harness runs on this platform. Mirrors prefixRoute in seats/load-seat-models.ts."""
    if not isinstance(instance_id, str):
        return None
    for harness, a in adapters(policy).items():
        prefix = a.get("prefix") if isinstance(a, dict) else None
        if not isinstance(prefix, str) or not instance_id.startswith(prefix) or len(instance_id) <= len(prefix):
            continue
        seat = instance_id[len(prefix):]
        return {"harness": harness, "seat": seat, "route": generates(policy, harness, seat) and platform_ok(policy, harness)}
    return None


def instance_harness(policy, instance_id):
    """The harness an instance id runs, or None when no rule admits it. A dedicated-shaped id is checked first: only an exact, listed, enabled
    route for this platform reads as its harness. Then seat-<name> (a Claude seat), hand-made ids, and the generated prefix routes. Mirrors harnessOfInstance."""
    dedicated = dedicated_of(policy, instance_id)
    if dedicated is not None:
        return dedicated["harness"] if dedicated["route"] and platform_ok(policy, dedicated["harness"]) else None
    if instance_id.startswith("seat-") and instance_id[len("seat-"):] in claude_seat_names(policy):
        return "claude"
    if instance_id in HAND_MADE:
        return HAND_MADE[instance_id]
    prefixed = prefix_route(policy, instance_id)
    if prefixed is not None:
        return prefixed["harness"] if prefixed["route"] else None
    return None


def instance_problem(policy, instance_id, own_seat):
    """Why an instance id may not sit on a seat, as the words after "<where> points to <id>, ", or None when it may. own_seat is None for a
    reviewer. Mirrors instanceProblem in seats/load-seat-models.ts; the two must give the same text."""
    if instance_id == "cursor" and own_seat != "builder":
        return "the ordinary Cursor instance, which only builder may use"
    dedicated = dedicated_of(policy, instance_id)
    if dedicated is not None:
        if not dedicated["route"]:
            return NOT_A_ROUTE
        if own_seat is None or dedicated["seat"] != own_seat:
            return "the dedicated %s route; only %s may use it" % (dedicated["seat"], dedicated["seat"])
        if not platform_ok(policy, dedicated["harness"]):
            return "which does not run on %s (its harness runs on %s)" % (sys.platform, ", ".join(adapters(policy)[dedicated["harness"]]["os"]))
        return None
    prefixed = prefix_route(policy, instance_id)
    if prefixed is not None and not prefixed["route"]:
        return NOT_A_ROUTE
    if instance_harness(policy, instance_id) is None:
        return "which is not a known instance"
    return None


def stale_model(policy, instance_id, model):
    """True when the id is a Codex route and the model is not one the Codex driver lists. That list is the codex adapter's hidden_models, which
    for codex is the driver's full model list (tests/t3-hub/fixtures/driver-models/codex.json). Mirrors staleModel in seats/load-seat-models.ts."""
    if instance_harness(policy, instance_id) != "codex":
        return False
    codex = adapters(policy).get("codex")
    listed = codex.get("hidden_models") if isinstance(codex, dict) else None
    return not (isinstance(listed, list) and model in listed)


def effort_option(policy, harness):
    """The name of a harness's effort option (effort, thought_level, reasoningEffort, thinking), or None."""
    h = policy.get("harnesses", {}).get(harness) if isinstance(policy, dict) else None
    option = h.get("effort_option") if isinstance(h, dict) else None
    return option if isinstance(option, str) and option.strip() else None


def allowed_efforts(policy, harness, model):
    """(allowed values, label) for a harness's model. A harness with effort_values_by_model allows only the model's entry (a model not in the
    map allows nothing); otherwise its effort_values. The label names the model in a refusal. Mirrors allowedEfforts in the loader."""
    adapter = adapters(policy).get(harness)
    adapter = adapter if isinstance(adapter, dict) else {}
    by_model = adapter.get("effort_values_by_model")
    if isinstance(by_model, dict):
        allowed = by_model.get(model) if model in by_model else []
        return (allowed if isinstance(allowed, list) else []), "%s model %s" % (harness, model)
    values = adapter.get("effort_values")
    return (values if isinstance(values, list) else []), harness


def tool_class(policy, tool):
    """The tool class a Claude Code tool name is in, or None. A bare server prefix (mcp__t3-code) covers only that server's tools (mcp__t3-code__*)."""
    for name, c in policy["tool_classes"].items():
        for entry in c["harnesses"]["claude"]:
            if tool == entry or (entry.startswith("mcp__") and "__" not in entry[5:] and tool.startswith(entry + "__")):
                return name
    return None


def decide(policy, seat, harness, tool):
    """(outcome, class, reason) for one tool call. The reason starts with the rule name (unknown_seat, not_allowed_class, allowed_class, deny_class, default_allow)."""
    base = resolve_seat(policy, seat)
    if base is None:
        return "deny", None, "unknown_seat: %r is not a seat" % seat
    s = policy["seats"][base]
    cls = tool_class(policy, tool)
    if "allow_tool_classes" in s:
        if cls in s["allow_tool_classes"]:
            return "allow", cls, "allowed_class: %s is in %s's allow_tool_classes" % (tool, seat)
        return "deny", cls, "not_allowed_class: %s (%s) is not in %s's allow_tool_classes" % (tool, cls or "no class", seat)
    native = bool(((policy.get("harnesses") or {}).get(harness) or {}).get("native_deny"))
    if cls in s.get("deny_tool_classes", []) and not native:
        return "deny", cls, "deny_class: %s is in %s's deny_tool_classes" % (tool, cls)
    return "allow", cls, "default_allow: %s is not restricted for %s" % (tool, seat)


def policy_sha(path=SEATS_JSON):
    """sha256 of the seats.json bytes: a log line names the file it was decided from."""
    import hashlib  # lazy: only the log needs it
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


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
    if "model" not in s:
        return "unsupported: no model in seats.json (the seat's model is in the seat models file)"
    key = s["model"]
    if _unset(key):
        return "unsupported: " + key.split(":", 1)[1].strip()
    model = policy["models"][key]
    if harness == "claude":
        if model["harness"] != "claude":
            return "unsupported: the seat runs %s" % model["harness"]
        if not has_claude_seat_file(base):
            return "unsupported: no Claude Code seat file"
        if "instance" not in base:
            return "unsupported: no instance in seats.json"
        return _entry(policy, key, base["instance"])
    if harness == "antigravity":
        if model["harness"] == "antigravity":
            return _entry(policy, key, model["instance"])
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


def log_path():
    from pathlib import Path  # lazy: only the CLI's run log uses it
    return Path(os.environ.get("SEAT_POLICY_LOG") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"), "agent-harness", "seat-policy.jsonl"))


def _log_run(started, outcome, exit_code, policy_path, summary=None, problems=None):
    import uuid  # lazy, as with pathlib above
    from datetime import datetime, timezone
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


USAGE = "usage: python3 ~/.local/share/agent-harness/seats/seat_policy.py [--policy FILE]"


def main(argv=None):
    started = time.monotonic()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == []:
        path = SEATS_JSON
    elif len(argv) == 2 and argv[0] == "--policy":
        path = argv[1]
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
