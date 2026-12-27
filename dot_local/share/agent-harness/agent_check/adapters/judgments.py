from __future__ import annotations

import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import hashlib
from dataclasses import asdict
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import contextmanager, closing

from agent_check.adapters.openrouter import OpenRouterDecisionAdapter
from agent_check.adapters.storage import _default_state_dir, load_routing_config
from agent_check.domain.judgments import CURRENT, add_case, authorized, fingerprint, finish_score, name, permission, required, reserved, sample
from agent_check.usecases.engine import scrub_secrets
from agent_check.domain.models import ALL_RULES, STOP_RULES, CheckMode, stop_claims, stop_skip
from agent_check.domain.promise_check import DEFAULT_CODEX_MODEL
from agent_check.domain.routing import role_for_rule, score_is_positive
from agent_check.adapters.storage import FileStateAdapter
from agent_check.adapters.codex_judge import CodexPromiseJudgeAdapter


def home():
    return _default_state_dir() / "judgments"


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
    row["message_id"] = required(row, "message_id")
    row["sentence"] = required(row, "sentence")
    if row.get("owner_message"):
        if type(data.get("verdict")) is not bool:
            raise ValueError("Supply the verdict the owner confirmed")
        row["verdict"] = data["verdict"]
        question = required(record, "question")
        confirm(row, answer_prompt(row, question))
        row["question"] = question
    if scrub_secrets(json.dumps([record.get("question"), row])) != json.dumps([record.get("question"), row]):
        raise ValueError("Remove secrets from the case first")
    return add_case(record, row)


def capture(links, messages):
    if (home() / "restored").exists() or not isinstance(links, list):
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
                ingest(record, row)
            except ValueError:
                continue


def implementation(*files):
    root = Path(__file__).resolve().parents[1]
    return [hashlib.sha256((root / f).read_bytes()).hexdigest() for f in files]


def check_version(key, route=None, model=None):
    if key == "empty-promise":
        code = implementation("domain/promise_check.py", "usecases/promise_check.py", "adapters/codex_judge.py",
                              "adapters/turn_evidence.py")
        model = os.environ.get("AGENT_CHECK_CODEX_MODEL") or DEFAULT_CODEX_MODEL
    else:
        code = implementation("usecases/engine.py", "adapters/openrouter.py", "domain/routing.py")
        route = route or load_routing_config().role(role_for_rule(key))
        model = model or route.model
    definition = {}
    if key != "empty-promise":
        definition = asdict(route)
        definition.pop("batch_limit")
        if key in STOP_RULES:
            definition["questions"] = asdict(route.question(key))
    return fingerprint(asdict(ALL_RULES[key]), definition, model, code)


def restored():
    return (home() / "restored").exists()


def mode_for(key, version, legacy):
    if restored():
        return "live"
    record = read(key)
    if authorized(record, version):
        return "live"
    if record.get("retired") or version not in legacy:
        permission(record, record.get("program", key), version)
        return "count"
    return "live"


class GuardedState(FileStateAdapter):
    def prepare(self, keys, route, model):
        self.quiet = set()
        self.paused = set()
        pins = json.loads(Path(__file__).with_name("installed.json").read_text())
        for key in keys:
            version = check_version(key, route, model)
            try:
                mode = mode_for(key, version, pins.get(key, []))
            except ValueError:
                mode = "paused"
            if mode != "live":
                self.quiet.add(key)
            if mode == "paused":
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
    for key, (label, owner, needs) in CURRENT.items():
        item = read(key)
        score = item.get("score", {})
        detail = "not yet scored against your answers. Collect " + needs + " and score them."
        if score.get("tested") and not restored():
            detail = f"{score['tested']} scored against your answers. Agree how to use this score."
        if item.get("retired") and score.get("approval") and not restored():
            active = authorized(item, version_for(item))
            detail = (f"{score['tested']} scored against your answers. {score['missed']} missed, "
                      f"{score['false_alarms']} false alarms. " + ("In use. " if active else "Quiet. ")
                      + score["reason"])
        checks.append(dict(name=key, label=label, owner=owner, detail=detail))
    for path in sorted(home().glob("*.json")):
        if path.stem in CURRENT or path.stem in ("registry", "corrections") or restored():
            continue
        score = read(path.stem).get("score", {})
        if score.get("use") == "quiet" and score.get("approval"):
            checks.append(dict(name=path.stem, label=path.stem, owner="Check lead", detail="Quiet. " + score["reason"]))
    return checks


def repository():
    git = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = Path(git.stdout.strip()) if not git.returncode else Path.cwd()
    remote = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True)
    instructions = root / "AGENTS.md"
    return dict(repository=fingerprint(remote.stdout.strip() or str(root)),
                instructions=fingerprint(instructions.read_text() if instructions.is_file() else ""))


def reader_version(record, route):
    return fingerprint(record["name"], record["program"], record["kind"], record["question"], record.get("repository"),
                       record.get("instructions"), asdict(route), implementation(
                           "adapters/judgments.py", "adapters/openrouter.py", "domain/judgments.py"))


def version_for(record):
    key = record["name"]
    if key in ALL_RULES:
        return check_version(key)
    if key == "dropped-requests":
        return "9ca68f32c470db7a9cc7b07da9d312d70a18b8be8c15b5224f35d348bf6013de"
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
    if key == "empty-promise":
        promise = reader.is_standing_promise(sentence)
        return (promise.answer and (not evidence or not reader.backing_matches(
            sentence, evidence.splitlines(), promise=promise.promise).answer)), None
    if key in ALL_RULES:
        text = sentence
        if key in STOP_RULES and stop_skip(key, stop_claims(text)):
            return False, 0
        if key == "claim-check":
            text = f"CLAIM:\n{sentence}\n\nEVIDENCE:\n{evidence}"
        if key == "intent-preservation":
            text = f"OWNER MESSAGES:\n{sentence}\n\nASKS / INTENT CHECKLIST:\n{row['context']}\n\nDELIVERED DIFF STAT:\n{evidence}"
        spec = route.question_spec("delivered" if key == "intent-preservation" else key, spec_id="q1")
        result = reader.classify(route.model, spec, text)
        return score_is_positive(result.confidence, route), result.cost_usd
    result = reader.classify(route.model, record["question"], scrub_secrets(json.dumps(sample(row), ensure_ascii=False)))
    return result.positive, result.cost_usd


def judge(record, program, data, scoring):
    key = record["name"]
    if (home() / "restored").exists():
        return {"outcome": "off"}
    if not record.get("program") or not record.get("question"):
        raise ValueError(f"Run agent-cases new --check {key} --from CASE.json with a question first")
    if key in CURRENT and not scoring:
        raise ValueError("Use the installed check for live input")
    if key not in CURRENT and any(record.get(field) != value for field, value in repository().items()):
        raise ValueError("Register the changed instructions with agent-cases new before scoring")
    version = version_for(record)
    live = permission(record, program, version)
    if scoring:
        cases = reserved(record)
        if {case["verdict"] for case in cases.values()} != {True, False}:
            raise ValueError(f"Run agent-cases new --check {key} --from CASE.json for both owner answers on unseen cases")
        if record.get("score", {}).get("version") == version and record["score"]["set"] == fingerprint(cases):
            return {"outcome": "kept", **record["score"]}
    else:
        sentence = required(data, "sentence")
        if any(row["sentence"] == sentence or row["message_id"] == data.get("message_id")
               for row in reserved(record).values()):
            raise ValueError("A reserved case can only go to the scorer")
        seen = record.setdefault("seen", [])
        if fingerprint(sentence) not in seen:
            seen.append(fingerprint(sentence))
        cases = {"input": data}
    route = reader = None
    if key == "empty-promise":
        reader = CodexPromiseJudgeAdapter()
    elif key != "dropped-requests":
        route = load_routing_config().role(role_for_rule(key) if key in ALL_RULES else "claim-check").require_active()
        reader = OpenRouterDecisionAdapter(experiment=True, timeout_s=route.max_latency_ms / 1000)
    answers, cost = {}, 0
    for cid, row in cases.items():
        answers[cid], price = classify(record, row, route, reader, version)
        cost = None if price is None or cost is None else cost + price
    if scoring:
        return {"outcome": "scored", "cost_usd": cost, **finish_score(record, version, answers)}
    record["calls"] = record.get("calls", 0) + 1
    if not live:
        return {"outcome": "counted", "cost_usd": cost}
    return {"outcome": "judged", "answer": answers["input"], "cost_usd": cost}


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-cases")
    parser.add_argument("action", choices=("new", "judge", "score", "apply", "resolve", "restore", "status", "enable"))
    parser.add_argument("key", nargs="?")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--agent")
    group.add_argument("--check")
    parser.add_argument("--program")
    parser.add_argument("--question")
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
        return {"outcome": "status", "restored": restored(), "current": status(), "checks": [
            dict(name=p.stem, cases=len(read(p.stem)["cases"]), program=read(p.stem).get("program"),
                 question=read(p.stem).get("question"), ids=list(read(p.stem)["cases"]))
            for p in sorted(home().glob("*.json")) if p.stem != "registry"]}
    key = name(a.check or a.agent or a.key)
    if key in ("registry", "corrections"):
        raise ValueError("Use a distinct question name")
    if a.action in ("new", "judge", "apply") and not a.source:
        raise ValueError("Provide --from CASE.json or --from - for standard input")
    if a.source and a.source.startswith("case:"):
        data = read(key)["cases"].get(a.source[5:], {})
    else:
        data = source(a.source) if a.source else {}
    if a.action == "new":
        question = a.question or data.get("question") or read(key).get("question")
        if key in ALL_RULES:
            question = ALL_RULES[key].question
        if key == "dropped-requests":
            question = "Was the request dropped?"
        required(data, "sentence")
        required(data, "message_id")
        if not isinstance(question, str) or not question.strip():
            raise ValueError(f"Run agent-cases new --{'agent' if a.agent else 'check'} {key} "
                             f"--from {a.source} --question 'What should this catch?'")
        with edit("registry") as registry:
            questions = registry.setdefault("questions", {})
            normalized = fingerprint(" ".join(question.casefold().split()))
            for builtin, spec in ALL_RULES.items():
                questions.setdefault(fingerprint(" ".join(spec.question.casefold().split())), builtin)
            existing = questions.setdefault(normalized, key)
            if existing != key:
                with edit(existing) as other:
                    other.setdefault("program", existing)
                    other.setdefault("kind", "check")
                    other["duplicate"] = key
                permission(other, key, "")
    if a.action in ("new", "judge", "score"):
        with edit(key) as record:
            requested = a.program or key
            if "program" in record and (a.program and requested != record["program"] or
                    a.action == "new" and record["kind"] != ("agent" if a.agent else "check")):
                record["duplicate"] = requested
        if record.get("duplicate"):
            permission(record, requested, "")
    with edit(key) as record:
        if a.action == "resolve":
            if a.answers != "owner" or not a.reuse or record.get("program") != a.reuse:
                raise ValueError("Name the owner and the program that already asks this question")
            record.pop("duplicate", None)
            record.update(misses=[], resolved={"answers": a.answers, "reuse": a.reuse})
            return {"outcome": "resolved", **record["resolved"]}
        program = name(a.program or record.get("program") or key)
        if a.action == "new":
            if "program" in record and program != record["program"]:
                permission(record, program, "")
            record.setdefault("program", program)
            record.setdefault("kind", "agent" if a.agent else "check")
            record["question"] = required({"question": question}, "question")
            record.update(repository())
            cid = ingest(record, data)
            if record.get("current") and not authorized(record, version_for(record)):
                record.pop("current", None)
            return dict(outcome="saved", name=key, case=cid, cases=len(record["cases"]),
                        owner="verified" if record["cases"][cid].get("owner_message") else "pending")
        if a.action == "apply":
            score = record.get("score") or {}
            reason = required(data, "reason")
            if not a.use or not score or score.get("set") != fingerprint(reserved(record)):
                raise ValueError("Choose live or quiet for a current score")
            version = version_for(record)
            if version != score["version"]:
                raise ValueError("A changed reader needs a fresh score")
            prompt = (f"Keep {key} {a.use}? {score['tested']} scored, {score['missed']} missed, "
                      f"{score['false_alarms']} false alarms. {reason}\n{version} {score['set']}")
            confirm(data, prompt)
            score.update(use=a.use, approval=data["owner_message"], reason=reason)
            record["retired"] = True
            record["current"] = version
            return {"outcome": a.use, "name": key}
        if a.reply:
            if record.get("kind") != "agent" or a.action != "judge" or data.get("split") == "unseen":
                raise ValueError("Use --reply only with a development case for an agent")
            data = dict(sample(data), sentence=a.reply.read_text())
        return judge(record, program, data, a.action == "score")
