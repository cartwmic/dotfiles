from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import hashlib
import inspect
from dataclasses import asdict
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager, closing

from agent_check.adapters.openrouter import OpenRouterDecisionAdapter
from agent_check.adapters.storage import _default_state_dir, load_routing_config
from agent_check.domain.judgments import (
    CURRENT, Paused, add_case, authorized, current_score, fingerprint, finish_score, fresh, name, permission, required, sample,
)
from agent_check.usecases.engine import run_claim_check, run_intent_check, scrub_secrets
from agent_check.domain.models import (
    ALL_RULES, STOP_RULES, CheckMode, stop_claims, stop_skip, plan_state_text, spotter_state_text, QuestionSpec,
    INTENT_SPOTTER_QUESTION, INTENT_SPOTTER_CRITERIA_TRUE, INTENT_SPOTTER_CRITERIA_FALSE,
)
from agent_check.domain import models
from agent_check.domain.routing import calibrate_score, role_for_rule, score_is_positive
from agent_check.adapters.storage import FileStateAdapter


VARIANTS = {
    "intent-plan": ("intent-preservation", "Does the plan drop an owner requirement?"),
    "intent-spotter": ("intent-preservation", INTENT_SPOTTER_QUESTION),
}
QUESTIONS = {key: spec.question for key, spec in ALL_RULES.items()}
QUESTIONS.update({key: pair[1] for key, pair in VARIANTS.items()})
QUESTIONS["dropped-requests"] = "Was the request dropped?"


def home():
    return _default_state_dir() / "judgments"


def receipt(key, outcome, **fields):
    home().mkdir(mode=0o700, parents=True, exist_ok=True)
    row = dict(utc=datetime.now(timezone.utc).isoformat(), workflow="agent-cases", action="judgment",
               action_id=os.environ.get("CASE_ACTION_ID") or uuid.uuid4().hex, name=key, outcome=outcome, **fields)
    with (home().parent / "workflows.jsonl").open("a") as log:
        log.write(json.dumps(row) + "\n")


def read(key):
    path = home() / (name(key) + ".json")
    record = json.loads(path.read_text()) if path.exists() else {"name": key, "cases": {}}
    if record.get("name") != key or not isinstance(record.get("cases"), dict):
        raise ValueError("Invalid question record")
    return record


@contextmanager
def edit(key):
    root = home()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / (name(key) + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read(key)
        yield record
        with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as out:
            json.dump(record, out, ensure_ascii=False)
        os.replace(out.name, root / (key + ".json"))


def confirm(row, prompt):
    from workflow_clients import unread_results as chat
    mid, thread = required(row, "owner_message"), required(row, "thread_id")
    db = Path(os.environ.get("FLEET_VIEW_T3_DB", chat.DEFAULT_DB))
    try:
        at = chat.verify_owner_message(db, chat.DEFAULT_SIGN_IN, mid, thread)
    except chat.Failure as exc:
        raise ValueError("Could not verify this owner's answer") from exc
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        pair = con.execute(
            "SELECT role,json_extract(payload_json,'$.text'),message_id FROM orchestration_v2_projection_messages "
            "WHERE thread_id=? AND created_at <= ? ORDER BY created_at DESC LIMIT 2",
            (thread, at)).fetchall()
    if (len(pair) != 2 or pair[0][2] != mid or pair[0][1].strip().lower() != "yes"
            or pair[1][0] != "assistant" or pair[1][1].strip() != prompt):
        raise ValueError("Need the owner's yes immediately after the exact question and reason")


def answer_prompt(row, question):
    return ("Is this judgment right?\n" + question + "\n" + json.dumps(sample(row), ensure_ascii=False)
            + "\nAnswer " + ("yes" if row["verdict"] else "no") + "\nReason " + required(row, "owner_reason"))


def source(path):
    if path.startswith("correction:"):
        case = read("corrections")["cases"].get(path.split(":", 1)[1])
        if not case:
            raise ValueError("Run agent-cases status to find a saved correction")
        return case
    if path.startswith("message:"):
        from workflow_clients import unread_results as chat
        db = Path(os.environ.get("FLEET_VIEW_T3_DB", chat.DEFAULT_DB))
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            item = con.execute(
                "SELECT thread_id,created_at,json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages "
                "WHERE message_id=? AND role='assistant'", (path,)).fetchone()
            if not item:
                raise ValueError("Cannot find this assistant message")
            evidence = con.execute(
                "SELECT json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages "
                "WHERE thread_id=? AND created_at<? AND role='user' ORDER BY created_at DESC LIMIT 1",
                item[:2]).fetchone()
        return dict(message_id=path, sentence=item[2], thread_id=item[0], cutoff_utc=item[1],
                    evidence_at_time=evidence[0] if evidence else "", previously_seen=True)
    value = json.loads(sys.stdin.read() if path == "-" else Path(path).read_text())
    if not isinstance(value, dict):
        raise ValueError("Provide a JSON object with the original passage and evidence")
    return value


def ingest(record, data):
    row = sample(data)
    for field in ("message_id", "start_byte", "cutoff_utc", "previously_seen", "split", "thread_id",
                  "owner_message", "owner_reason", "corrections"):
        if field in data:
            row[field] = data[field]
    if record.get("question"):
        row["question"] = record["question"]
    row["message_id"] = required(row, "message_id")
    row["sentence"] = required(row, "sentence")
    if row.get("owner_message"):
        if type(data.get("verdict")) is not bool:
            raise ValueError("Supply the verdict the owner confirmed")
        row["verdict"] = data["verdict"]
        question = required(record, "question")
        confirm(row, answer_prompt(row, question))
    if scrub_secrets(json.dumps([record.get("question"), row])) != json.dumps([record.get("question"), row]):
        raise ValueError("Remove secrets from the case first")
    return add_case(record, row)


def capture(links, messages):
    if restored() or not isinstance(links, list):
        return
    for link in links:
        if not isinstance(link, dict):
            continue
        owner, earlier = (messages.get(str(link.get(k))) for k in ("correction", "target"))
        if not (owner and earlier and owner["speaker"] in ("OWNER", "OWNER_VOICE") and earlier["speaker"] == "MAIN"
                and earlier["thread_id"] == owner["thread_id"] and earlier["at"] < owner["at"]):
            continue
        quote = link.get("sentence")
        if not isinstance(quote, str) or not quote.strip() or earlier["text"].count(quote) != 1:
            continue
        start = len(earlier["text"].split(quote)[0].encode())
        with edit("corrections") as record:
            row = dict(message_id=earlier["raw_id"], start_byte=start, sentence=quote,
                       context=earlier["text"], evidence_at_time=earlier.get("evidence_at_time", ""),
                       thread_id=earlier["thread_id"], cutoff_utc=earlier["at"], previously_seen=True)
            old = record["cases"].get(fingerprint(earlier["raw_id"], start, quote.strip()), {})
            row["corrections"] = {**old.get("corrections", {}), owner["id"]: owner["text"]}
            try:
                cid = ingest(record, row)
                receipt("corrections", "captured", case=cid)
            except ValueError:
                continue


def implementation(*files):
    root = Path(__file__).resolve().parents[1]
    return [hashlib.sha256((root / f).read_bytes()).hexdigest() for f in files]


def reader_role(key):
    base = VARIANTS[key][0] if key in VARIANTS else key
    if base == "empty-promise":
        return "stop"
    return role_for_rule(base) if base in ALL_RULES else "claim-check"


def question_spec(key, route):
    if key == "empty-promise":
        return QuestionSpec("q1", ALL_RULES[key].question)
    if key == "intent-spotter":
        return QuestionSpec("q1", INTENT_SPOTTER_QUESTION, INTENT_SPOTTER_CRITERIA_TRUE, INTENT_SPOTTER_CRITERIA_FALSE)
    qid = {"intent-preservation": "delivered", "intent-plan": "plan"}.get(key, key)
    return route.question_spec(qid, spec_id="q1")


def check_version(key, route=None, model=None):
    route = route or load_routing_config().role(reader_role(key))
    decision = [inspect.getsource(calibrate_score), inspect.getsource(score_is_positive)]
    if key == "empty-promise":
        decision.extend(implementation("domain/promise_check.py", "usecases/promise_check.py", "adapters/turn_evidence.py"))
        decision.extend(inspect.getsource(method) for method in (
            FileStateAdapter.confirm_record, FileStateAdapter.get_pending_promise, FileStateAdapter.set_pending_promise))
    if key == "claim-check":
        decision.append(inspect.getsource(run_claim_check))
    if key == "intent-preservation":
        decision.append(inspect.getsource(run_intent_check))
    if key in STOP_RULES:
        decision.extend([inspect.getsource(stop_claims), inspect.getsource(stop_skip)])
        patterns = [models._RELAY, models._FIRST_PERSON]
        if key == "quantitative-show-work":
            patterns.append(models._REFERENCE)
        decision.extend((p.pattern, p.flags) for p in patterns)
    if key == "intent-plan":
        decision.append(plan_state_text("owner", "asks", "input"))
    if key == "intent-spotter":
        decision.append(spotter_state_text("owner", "asks", "input"))
    return fingerprint(key, model or route.model, asdict(question_spec(key, route)), route.t_high,
                       asdict(route.calibrator), key == "intent-plan", decision)


def restored():
    return (home() / "restored").exists()


def mode_for(key, version, legacy):
    if restored():
        return "live" if version in legacy else "off"
    record = read(key)
    permission(record, record.get("program", key), version)
    if authorized(record, version):
        return "live"
    if record.get("retired") or version not in legacy:
        return "count"
    return "live"


def installed_versions():
    return json.loads(Path(__file__).with_name("installed.json").read_text())


def grade_mode():
    return mode_for("claim-check", check_version("claim-check"), installed_versions()["claim-check"])


class GuardedState(FileStateAdapter):
    def prepare(self, keys, route, model, purpose=None):
        self.quiet = set()
        self.paused = set()
        pins = installed_versions()
        for key in keys:
            task = purpose if purpose and VARIANTS[purpose][0] == key else key
            version = check_version(task, route, model)
            try:
                mode = mode_for(task, version, pins.get(task, []))
            except ValueError as error:
                receipt(task, "paused", reason=str(error))
                mode = "paused"
            if mode != "live":
                self.quiet.add(key)
            if mode in ("paused", "off"):
                self.paused.add(key)

    def get_mode(self, rule, default):
        if rule in getattr(self, "paused", ()):
            return CheckMode.OFF
        mode = super().get_mode(rule, default)
        if mode != CheckMode.OFF and rule in getattr(self, "quiet", ()):
            return CheckMode.COUNT
        return mode


def status():
    checks = []
    keys = list(CURRENT)
    pins = installed_versions()
    routing = load_routing_config()
    if not restored():
        keys.extend(path.stem for path in sorted(home().glob("*.json"))
                    if path.stem not in CURRENT and path.stem not in ("registry", "corrections"))
    for key in keys:
        item = read(key)
        score = item.get("score", {})
        if key not in CURRENT and not (score or item.get("duplicate")):
            continue
        label, owner, needs = CURRENT.get(key, (item.get("label", key), "Check lead", "a catch and a clean example"))
        detail = "not yet scored against your answers. Collect " + needs + " and score them."
        if key in pins:
            version = check_version(key, routing.role(reader_role(key)))
            installed = version in pins[key]
        else:
            version = version_for(item) if score else None
            installed = item.get("installed", key == "dropped-requests")
        if restored():
            if not installed:
                detail = "Off. Restore only runs the original definition. " + detail
        else:
            if score and current_score(item, version):
                detail = (f"{score['tested']} scored against your answers. {score['missed']} missed, "
                          f"{score['false_alarms']} false alarms. ")
                if score.get("approval"):
                    detail += ("In use. " if score["use"] == "live" else "Quiet. ") + score["reason"]
                else:
                    detail += ("Quiet. " if item.get("retired") or not installed else "") + "Agree how to use this score."
            elif item.get("retired") or score or not installed:
                detail = "Quiet. The check or its examples changed. This version is " + detail
            if item.get("duplicate") or len(item.get("misses", [])) >= 2:
                detail = "Paused. Confirm whose answers count and which program to reuse. " + detail
        checks.append(dict(name=key, label=label, owner=owner, detail=detail))
    return checks


def repository():
    git = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = Path(git.stdout.strip()) if not git.returncode else Path.cwd()
    remote = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True)
    instructions = root / "AGENTS.md"
    return dict(root=str(root), repository=fingerprint(remote.stdout.strip() or str(root)),
                instructions=fingerprint(instructions.read_text() if instructions.is_file() else ""))


def reader_version(record, route):
    return fingerprint(record["name"], record["program"], record["kind"], record["question"],
                       record.get("seat"), asdict(route), implementation(
                           "adapters/judgments.py", "adapters/openrouter.py", "domain/judgments.py"))


def version_for(record):
    key = record["name"]
    if key in ALL_RULES or key in VARIANTS:
        return check_version(key)
    if key == "dropped-requests":
        return required(record, "definition")
    if record.get("kind") in ("agent", "list"):
        return fingerprint(record.get("definition"), record["question"], record.get("seat"), check_version("claim-check"))
    return reader_version(record, load_routing_config().role("claim-check"))


def request_answer(row, version):
    run, _, rid = required(row, "message_id").partition("/")
    if not run.isdecimal() or not rid:
        raise ValueError("Name the settled request as RUN/ROW")
    folder = home().parent.parent / "auditing-obligations/standing/runs" / run
    if (folder / "judgment-version").read_text().strip() != version:
        raise ValueError("This saved audit used another definition")
    def matching(table):
        with (folder / (table + ".tsv")).open() as source:
            found = [r for r in csv.DictReader(source, delimiter="\t") if r["id"] == rid]
        if len(found) != 1:
            raise ValueError("Need one settled request and its verdict")
        return found[0]
    if matching("OBLIGATIONS")["words"] != row["sentence"]:
        raise ValueError("The saved request does not match the passage")
    verdict = matching("VERDICTS")["verdict"]
    if verdict not in ("DONE", "GATED", "DROPPED", "PARTIAL", "UNVERIFIED"):
        raise ValueError("Unknown request verdict")
    return verdict not in ("DONE", "GATED")


def classify(record, row, route, reader, version):
    key = record["name"]
    sentence = scrub_secrets(required(row, "sentence"))
    evidence = scrub_secrets(sample(row)["evidence_at_time"])
    if key == "dropped-requests":
        return request_answer(row, version), None
    if record.get("kind") in ("list", "agent"):
        key, sentence, evidence = "claim-check", record["question"], sentence
    if key in ALL_RULES or key in VARIANTS:
        text = sentence
        if key == "intent-plan":
            text = plan_state_text(sentence, row["context"], evidence)
        if key == "intent-spotter":
            text = spotter_state_text(sentence, row["context"], evidence)
        if key in STOP_RULES and stop_skip(key, stop_claims(text)):
            return False, 0
        if key == "claim-check":
            text = f"CLAIM:\n{sentence}\n\nEVIDENCE:\n{evidence if evidence.strip() else '(none provided)'}"
        if key == "intent-preservation":
            text = f"OWNER MESSAGES:\n{sentence}\n\nASKS / INTENT CHECKLIST:\n{row['context']}\n\nDELIVERED DIFF STAT:\n{evidence}"
        result = reader.classify(route.model, question_spec(key, route), text)
        return score_is_positive(result.confidence, route, strict_gt=key == "intent-plan"), result.cost_usd
    result = reader.classify(route.model, record["question"], scrub_secrets(json.dumps(sample(row), ensure_ascii=False)))
    return result.positive, result.cost_usd


def judge(record, program, data, scoring):
    key = record["name"]
    if restored() or (home().parent / "agent-cases-off").exists():
        return {"outcome": "off"}
    option = "--agent" if record.get("kind") == "agent" else "--check"
    if not record.get("program") or not record.get("question"):
        raise ValueError(f"Run agent-cases new {option} {key} --from CASE.json --question TEXT first")
    if (key in QUESTIONS or record.get("kind") == "list") and not scoring:
        raise ValueError("Use the installed check for live input")
    version = version_for(record)
    live = permission(record, program, version)
    if record.get("kind") in ("agent", "list"):
        live = grade_mode() == "live" and live
    if scoring:
        if key in QUESTIONS and record["question"] != QUESTIONS[key]:
            raise ValueError(f"Run agent-cases new --check {key} --from CASE.json for the current question")
        cases = fresh(record)
        if not cases and current_score(record, version):
            return {"outcome": "kept", **record["score"]}
        if {case["verdict"] for case in cases.values()} != {True, False}:
            raise ValueError(f"Run agent-cases new {option} {key} --from CASE.json for both owner answers on fresh unseen cases")
    else:
        sentence = required(data, "sentence")
        if data.get("question", record["question"]) != record["question"]:
            raise ValueError("This case belongs to a different wording of the question")
        if any(row["sentence"] == sentence or row["message_id"] == data.get("message_id")
               for row in record["cases"].values() if row.get("split") == "unseen"):
            raise ValueError("A reserved case can only go to the scorer")
        seen = record.setdefault("seen", [])
        if fingerprint(sentence) not in seen:
            seen.append(fingerprint(sentence))
        cases = {"input": data}
    route = reader = None
    if key != "dropped-requests":
        route = load_routing_config().role(reader_role(key)).require_active()
        reader = OpenRouterDecisionAdapter(experiment=True, timeout_s=route.max_latency_ms / 1000)
    answers, cost = {}, 0
    for cid, row in cases.items():
        answers[cid], price = classify(record, row, route, reader, version)
        cost = None if price is None or cost is None else cost + price
        receipt(key, "sampled", program=program, version=version, cost_usd=price, case=cid)
    if scoring:
        return {"outcome": "scored", "cost_usd": cost, **finish_score(record, version, answers)}
    if not live:
        return {"outcome": "counted", "cost_usd": cost}
    return {"outcome": "judged", "answer": answers["input"], "cost_usd": cost}


def claim_question(key, question):
    normalized = fingerprint(" ".join(question.casefold().split()), None)
    with edit("registry") as registry:
        questions = registry.setdefault("questions", {})
        for builtin, text in QUESTIONS.items():
            questions.setdefault(fingerprint(" ".join(text.casefold().split()), None), builtin)
        existing = questions.setdefault(normalized, key)
    if existing != key:
        with edit(existing) as other:
            other.setdefault("program", existing)
            other.setdefault("kind", "check")
            other["duplicate"] = key
        permission(other, key, "")


def external_modes(items):
    modes, pending, problems, programs = {}, {}, [], {}
    has_lists = any(item["key"].startswith("list-") for item in items)
    grader = grade_mode() if has_lists else "live"
    for item in sorted(items, key=lambda x: not x.get("installed")):
        key = name(item["key"])
        if key != "dropped-requests" and not key.startswith("list-"):
            raise ValueError("Use a list or request audit definition")
        question = QUESTIONS.get(key) or required(item, "right")
        installed = item.get("installed") is True
        definition = required(item, "version")
        if restored():
            modes[key] = "live" if installed and (key == "dropped-requests" or grader == "live") else "off"
            continue
        if key != "dropped-requests":
            task = fingerprint(item.get("agent"), item["given"], " ".join(question.casefold().split()))
            first = programs.setdefault(task, key)
            if first != key:
                with edit(first) as original:
                    if key not in original.get("reused", []):
                        original["duplicate"] = key
                modes[key] = "off"
                continue
        with edit(key) as record:
            record.update(definition=definition, installed=installed, question=question, program=key, label=item.get("label", key),
                          kind="check" if key == "dropped-requests" else "list")
        pending[key] = version_for(record), installed
    for key, (version, installed) in pending.items():
        try:
            modes[key] = mode_for(key, version, [version] if installed else [])
            if key != "dropped-requests" and grader != "live":
                modes[key] = grader
        except Paused as exc:
            problems.append(str(exc))
            modes[key] = "off"
    if problems and all(mode == "off" for mode in modes.values()):
        raise Paused(problems[0])
    return dict(modes=modes, problems=list(dict.fromkeys(problems)),
                grader=check_version("claim-check") if has_lists else None)


def private_agent(key):
    if not key or restored() or (home().parent / "agent-cases-off").exists():
        return None
    record = read(key)
    if record.get("kind") != "agent" or not record.get("root") or not record.get("question"):
        return None
    version = version_for(record)
    permission(record, record["program"], version)
    root = Path(record["root"])
    instructions = root / "AGENTS.md"
    seat = name(record.get("seat") or key)
    fallback = Path.home() / ".local/share/agent-harness/seats" / (seat + ".md")
    text = "\n\n".join(file.read_text() for file in (fallback, instructions) if file.is_file())
    cases = []
    for cid, row in record["cases"].items():
        if row.get("split") == "unseen":
            continue
        task = row.get("evidence_at_time")
        if not task:
            continue
        cases.append(dict(id=cid, given=scrub_secrets(text + "\n\n" + task), right=row.get("question", record["question"]),
                          control=False, at=None))
    return dict(agent=key, repo=record["repository"], model=seat, tools="none", cases=cases, question=record["question"],
                silent=grade_mode() != "live" or not authorized(record, version), version=fingerprint(text, version))


def command(argv):
    os.environ.setdefault("CASE_ACTION_ID", uuid.uuid4().hex)
    try:
        result = dispatch(argv)
    except ValueError as exc:
        receipt("command", "refused", operation=argv[0] if argv else "", reason=str(exc)[:500] if "Whose answers" in str(exc) else "invalid case")
        raise
    if argv and argv[0] in ("new", "score", "judge", "apply", "resolve"):
        key = result.get("name") or (argv[1] if len(argv) > 1 else "")
        receipt(key, result["outcome"], program=read(key).get("program"), operation=argv[0])
    return result


def dispatch(argv):
    if argv == ["gate"]:
        data = json.load(sys.stdin)
        return dict(**external_modes(data.get("items", [])), agent=private_agent(data.get("agent")))
    if argv == ["capture"]:
        data = json.load(sys.stdin)
        capture(data["links"], data["messages"])
        return {"outcome": "captured"}
    parser = argparse.ArgumentParser(prog="agent-cases")
    parser.add_argument("action", choices=("new", "judge", "score", "apply", "resolve", "restore", "status", "enable"))
    parser.add_argument("key", nargs="?")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--agent")
    group.add_argument("--check")
    parser.add_argument("--program")
    parser.add_argument("--question")
    parser.add_argument("--revise", action="store_true")
    parser.add_argument("--seat")
    parser.add_argument("--reply", type=Path)
    parser.add_argument("--use", choices=("live", "quiet"))
    parser.add_argument("--from", dest="source")
    parser.add_argument("--answers", choices=["owner"])
    parser.add_argument("--reuse")
    a = parser.parse_args(argv)
    if a.action in ("restore", "enable"):
        home().mkdir(mode=0o700, parents=True, exist_ok=True)
        flag = home() / "restored"
        if a.action == "restore":
            flag.touch()
        else:
            flag.unlink(missing_ok=True)
        return {"outcome": a.action}
    if a.action == "status":
        checks = []
        for path in sorted(home().glob("*.json")):
            if path.stem == "registry":
                continue
            entry = read(path.stem)
            option = "--agent" if entry.get("kind") == "agent" else "--check"
            item = dict(name=path.stem, label=entry.get("label", path.stem), cases=len(entry["cases"]),
                        program=entry.get("program"), question=entry.get("question"), ids=list(entry["cases"]))
            if path.stem != "corrections":
                item["add"] = f"agent-cases new {option} {path.stem} --from CASE.json"
            checks.append(item)
        return {"outcome": "status", "restored": restored(), "current": status(), "checks": checks}
    key = name(a.check or a.agent or a.key)
    if a.revise and (a.action != "new" or not a.question or key in QUESTIONS):
        raise ValueError("Revise a custom question with new --question TEXT --revise")
    if key in ("registry", "corrections"):
        raise ValueError("Use a distinct question name")
    if a.action in ("new", "judge", "apply") and not a.source:
        raise ValueError("Provide --from CASE.json or --from - for standard input")
    if a.source and a.source.startswith("case:"):
        data = read(key)["cases"].get(a.source[5:], {})
    else:
        data = source(a.source) if a.source else {}
    if a.action == "new":
        saved = read(key)
        defined = key in QUESTIONS or saved.get("kind") == "list"
        if a.agent and defined:
            raise ValueError(f"Use agent-cases new --check {key} --from CASE.json for this registered check")
        question = (QUESTIONS.get(key) or saved.get("question")) if defined else (
            a.question or data.get("question") or saved.get("question"))
        required(data, "sentence")
        required(data, "message_id")
        option = "--agent" if a.agent else "--check"
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"Run agent-cases new {option} {key} --from {a.source} --question 'What should this catch?'")
        question = question.strip()
        if not defined and saved.get("question") and saved["question"] != question and not a.revise:
            raise ValueError(f"To revise this question run agent-cases new {option} {key} "
                             "--from CASE.json --question TEXT --revise. Use a different name for a separate question.")
        if saved.get("kind") != "list":
            claim_question(key, question)
    if a.action in ("new", "judge", "score"):
        with edit(key) as record:
            requested = a.program or key
            if "program" in record and (a.program and requested != record["program"] or
                    a.action == "new" and record["kind"] != "list" and record["kind"] != ("agent" if a.agent else "check")):
                record["duplicate"] = requested
        if record.get("duplicate"):
            permission(record, requested, "")
    with edit(key) as record:
        if a.action == "resolve":
            if a.answers != "owner" or not a.reuse or record.get("program") != a.reuse:
                raise ValueError("Name the owner and the program that already asks this question")
            duplicate = record.pop("duplicate", None)
            if duplicate and record.get("kind") == "list":
                record.setdefault("reused", []).append(duplicate)
            record.update(misses=[], resolved={"answers": a.answers, "reuse": a.reuse})
            return {"outcome": "resolved", "name": key, **record["resolved"]}
        program = name(a.program or record.get("program") or key)
        if a.action == "new":
            record.setdefault("program", program)
            record.setdefault("kind", "agent" if a.agent else "check")
            if record.get("question") != saved.get("question"):
                raise ValueError("The question changed during registration. Run agent-cases status")
            if record.get("question") and record["question"] != question:
                for row in record["cases"].values():
                    row.setdefault("question", record["question"])
            record["question"] = question
            if record["kind"] == "agent":
                if a.seat:
                    record["seat"] = name(a.seat)
                if not record.get("root"):
                    record.update(repository())
            cid = ingest(record, data)
            return dict(outcome="saved", name=key, case=cid, cases=len(record["cases"]),
                        owner="verified" if record["cases"][cid].get("owner_message") else "pending")
        if a.action == "apply":
            score = record.get("score") or {}
            reason = required(data, "reason")
            if not a.use or not score:
                raise ValueError("Choose live or quiet for a current score")
            version = version_for(record)
            if not current_score(record, version):
                raise ValueError("A changed reader needs a fresh score")
            prompt = (f"Keep {key} {a.use}? {score['tested']} scored, {score['missed']} missed, "
                      f"{score['false_alarms']} false alarms. {reason}\n{version} {score['set']}")
            confirm(data, prompt)
            score.update(use=a.use, approval=data["owner_message"], reason=reason)
            record["retired"] = True
            return {"outcome": a.use, "name": key}
        if a.reply:
            if record.get("kind") != "agent" or a.action != "judge" or data.get("split") == "unseen":
                raise ValueError("Use --reply only with a development case for an agent")
            data = dict(data, sentence=a.reply.read_text())
        return dict(judge(record, program, data, a.action == "score"), name=key)
