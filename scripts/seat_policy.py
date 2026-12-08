"""The seat policy as data: load and check seats.json, and project it for one harness.

dot_local/share/agent-harness/seats/seats.json holds every seat's contract once (playbook, capability class, model and effort, and the
Claude Code skill and tool rules). This module is the kernel: it reads that file, refuses a malformed one, and answers `project(harness, seat)`.
The adapters are thin: .chezmoitemplates/fleet_seat (Claude Code seat files), .chezmoitemplates/pi_settings_desired (Pi), and
scripts/render_seat_models.py (seats/models.json, which the T3 workflows read). Contract: seats/CONTRACT.md. Conformance: tests/seat-policy.

    python3 scripts/seat_policy.py            # check the file and print each seat's projection
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True  # a __pycache__ here would land in a chezmoi-managed folder

REPO = Path(__file__).resolve().parents[1]
SEATS_DIR = REPO / "dot_local/share/agent-harness/seats"
SEATS_JSON = SEATS_DIR / "seats.json"
HARNESSES = ("claude", "antigravity", "pi")
CAPABILITIES = ("read-only", "worker", "lead", "coordinator", "chat")
SIDES = ("personal", "work")


class PolicyError(ValueError):
    """seats.json is malformed (the message says where)."""


def load(path=SEATS_JSON):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _unset(value):
    return isinstance(value, str) and value.startswith("unset:")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def validate(policy, seats_dir=SEATS_DIR):
    """Every problem found, as plain sentences (an empty list means the file is sound)."""
    problems = []
    if policy.get("version") != 1:
        problems.append("version must be 1")
    models = policy.get("models")
    if not isinstance(models, dict) or not models:
        return problems + ["models must be a non-empty object"]
    seen = {}
    for key, m in models.items():
        where = "models.%s" % key
        if m.get("harness") not in HARNESSES:
            problems.append("%s.harness must be one of %s" % (where, ", ".join(HARNESSES)))
        for field in ("label", "model"):
            if not _text(m.get(field)):
                problems.append("%s needs %s" % (where, field))
        opt = m.get("option")
        if opt is not None and not (isinstance(opt, dict) and _text(opt.get("id")) and _text(opt.get("value"))):
            problems.append("%s.option must be {id, value}" % where)
        pair = (m.get("harness"), m.get("model"), json.dumps(opt, sort_keys=True))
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
    ref = lambda where, key: None if key in models else problems.append("%s: %r is not in models" % (where, key))
    pi = policy.get("pi") or {}
    ref("pi.defaultModel", pi.get("defaultModel"))
    for side, key in (pi.get("subagentModel") or {}).items():
        ref("pi.subagentModel.%s" % side, key)
    for side, keys in (pi.get("thinkingLevels") or {}).items():
        if side not in SIDES:
            problems.append("pi.thinkingLevels.%s: side must be personal or work" % side)
        for key in keys:
            ref("pi.thinkingLevels.%s" % side, key)
            if key in models and side not in (models[key].get("pi") or {}).get("providers", {}):
                problems.append("pi.thinkingLevels.%s: %s has no Pi provider for that side" % (side, key))
    seats = policy.get("seats")
    if not isinstance(seats, dict) or not seats:
        return problems + ["seats must be a non-empty object"]
    for name, s in seats.items():
        where = "seats.%s" % name
        if "variant_of" in s:
            if s["variant_of"] not in seats:
                problems.append("%s.variant_of: %r is not a seat" % (where, s["variant_of"]))
            ref(where + ".model", s.get("model"))
            continue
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
            ref(where + ".model", s.get("model"))
        if not _text(s.get("instance")):
            problems.append("%s needs an instance" % where)
        for extra in s.get("extra_reviewers", []):
            ref(where + ".extra_reviewers", extra.get("model"))
            if "instance" in extra:
                problems.append("%s.extra_reviewers %r must not carry an instance: it comes from the model's catalog entry" % (where, extra.get("name")))
            if extra.get("model") in models and models[extra["model"]].get("harness") != "antigravity":
                problems.append("%s.extra_reviewers %r must be a model on the antigravity harness" % (where, extra.get("name")))
        claude = s.get("claude")
        if claude is not None:
            if not isinstance(claude.get("skills_keep"), list) or not isinstance(claude.get("deny_extra"), list):
                problems.append("%s.claude needs skills_keep and deny_extra lists" % where)
            if "advisor_model" in claude:
                ref(where + ".claude.advisor_model", claude["advisor_model"])
            if "seat_default_model" in claude and _unset(s.get("model")):
                problems.append("%s.claude.seat_default_model needs a model" % where)
    return problems


def check(policy=None):
    policy = load() if policy is None else policy
    problems = validate(policy)
    if problems:
        raise PolicyError("; ".join(problems))
    return policy


def _entry(policy, key, instance):
    m = policy["models"][key]
    return {"label": m["label"], "instanceId": instance, "model": m["model"], "options": [dict(m["option"])] if "option" in m else []}


def project(harness, seat, profile="personal", policy=None):
    """What `harness` runs for `seat`: a dict, or the string "unsupported: <reason>".

    claude: {label, instanceId, model, options} for the model the seat's Claude Code instance runs
    antigravity: the same shape, for a model Antigravity runs (the seat's own model, or a cross-reviewer)
    pi: {model} as <provider>/<id> for the profile ("personal" or "work")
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
        if "claude" not in base:
            return "unsupported: no Claude Code seat file"
        return _entry(policy, key, base["instance"])
    if harness == "antigravity":
        if model["harness"] == "antigravity":
            return _entry(policy, key, model["instance"])
        for extra in base.get("extra_reviewers", []):
            if policy["models"][extra["model"]]["harness"] == "antigravity":
                return _entry(policy, extra["model"], policy["models"][extra["model"]]["instance"])
        return "unsupported: the seat runs %s" % model["harness"]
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


def main():
    policy = check()
    for seat in policy["seats"]:
        for harness in HARNESSES:
            print("%-14s %-12s %s" % (seat, harness, json.dumps(project(harness, seat, policy=policy))))


if __name__ == "__main__":
    try:
        main()
    except PolicyError as e:
        print("seat_policy: %s" % e, file=sys.stderr)
        sys.exit(1)
