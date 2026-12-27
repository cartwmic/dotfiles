#!/usr/bin/env python3
"""check-agents-register.py [options]: check dot_local/share/agent-harness/agents.json, the register of durable agents.

The register has one row per durable agent (a T3 thread or a pod): host, brain, triggers (each with a schedule and an approval row), seat and owner repo.
This script fails when a row is malformed, or when a steward the real sources name has no row. The sources:

  - dot_t3/workflows/stewards.ts: every STEWARDS spec;
  - dot_config/private_agent-harness/schedule-approvals.yaml: every row is some trigger's approval row or a reasoned `not_agents` entry;
  - dot_local/share/agent-harness/seats/seats.json: every row's seat;
  - the homelab repo's k8s steward directories and Deployment/StatefulSet manifests, and the coordinator repo's lead type files (pinned copies in tests/agents-register/pinned-sources.json,
    or the real trees with --k8s-dir and --leads-dir, which CI cannot reach);
  - the steward-threads.json state file (--threads-file): every thread key in it must be some row's brain, so an orphan thread fails;
  - optionally (--check-retired-hook [PATH]), the homelab-chat hook denies retired coordinator and ledger commands.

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
import subprocess
import sys
import tempfile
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
DEFAULT_RETIRED_HOOK = REPO / "dot_local/share/agent-harness/hooks/homelab_chat_allowlist.py"
HOMELAB_ROW = "homelab-steward"
ALERT_RX = re.compile(r"alert[- ]steward", re.I)
K8S_LABEL_RX = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
WORKLOAD_KINDS = ("deployment", "statefulset")
TRIGGER_PREFIXES = ("workflow", "shim", "bridge", "keeper", "t3-thread")
NOT_AGENT_KINDS = ("k8s-dir", "lead-type", "approval-row")
PIN_ROLES = {"replaces": "replaces", "related": "related_old_names"}  # pin role -> the homelab-steward row field that lists its label
RETIRED_HOOK_CASES = (
    ("coordinator lead post", 'coordinator lead post HomelabChat --key test --text hi'),
    ("coordinator lead send", 'coordinator lead send "Coordinator lead" ping'),
    ("coordinator jobs list", "coordinator jobs list"),
    ("coordinator jobs wake", "coordinator jobs wake HomelabChat --at 2026-12-17T00:00:00Z --text ping --id wake-HomelabChat-test"),
    ("coordinator jobs remove", "coordinator jobs remove wake-HomelabChat-test --words ping"),
    ("pane-bin/ledger approve-schedule", '~/.local/share/coordinator/pane-bin/ledger approve-schedule wake-HomelabChat-test --cron "0 8 * * *" --zone America/Los_Angeles --grant 37 --why test'),
)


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


def _strip_yaml_scalar(val):
    val = val.split("#", 1)[0].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _parse_kustomize_resources(text):
    """Extract top-level namespace (or None) and resources list from kustomization.yaml text."""
    ns, resources, in_res = None, [], False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            in_res = bool(re.match(r"^resources:\s*$", line))
            m = re.match(r"^namespace:\s*(\S+)\s*$", line)
            if m:
                ns = _strip_yaml_scalar(m.group(1))
            continue
        if in_res:
            m = re.match(r"^\s*-\s*(\S+)\s*$", line)
            if m:
                resources.append(_strip_yaml_scalar(m.group(1)))
    return ns, resources


def _parse_kustomize_name_patches(text):
    """Extract JSON-patch /metadata/name replacements targeting Deployment or StatefulSet from kustomization.yaml."""
    patches = []
    lines = text.splitlines()
    in_patches = False
    target_kind, target_name = None, None
    in_target, in_patch = False, False
    patch_indent = -1
    op_cur, path_cur, val_cur = None, None, None

    def flush_op():
        nonlocal op_cur, path_cur, val_cur
        if target_kind in WORKLOAD_KINDS and target_name and op_cur == "replace" and path_cur == "/metadata/name" and val_cur:
            patches.append((target_kind, target_name, val_cur))
        op_cur, path_cur, val_cur = None, None, None

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            flush_op()
            in_patches = bool(re.match(r"^patches:\s*$", raw.split("#", 1)[0].strip()))
            in_target = in_patch = False
            target_kind = target_name = None
            continue
        if not in_patches:
            continue
        if in_patch:
            if indent <= patch_indent:
                flush_op()
                in_patch = False
            else:
                m_inline = re.match(r"^-\s*\{(.*)\}\s*$", stripped)
                if m_inline:
                    kv = {}
                    for part in m_inline.group(1).split(","):
                        if ":" in part:
                            k, v = part.split(":", 1)
                            kv[k.strip()] = _strip_yaml_scalar(v.strip())
                    op_cur, path_cur, val_cur = kv.get("op"), kv.get("path"), kv.get("value")
                    flush_op()
                    continue
                if stripped.startswith("- "):
                    flush_op()
                    stripped_item = stripped[2:].strip()
                    if ":" in stripped_item:
                        k, v = stripped_item.split(":", 1)
                        k, v = k.strip(), _strip_yaml_scalar(v)
                        if k == "op":
                            op_cur = v
                        elif k == "path":
                            path_cur = v
                        elif k == "value":
                            val_cur = v
                    continue
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    k, v = k.strip(), _strip_yaml_scalar(v)
                    if k == "op":
                        op_cur = v
                    elif k == "path":
                        path_cur = v
                    elif k == "value":
                        val_cur = v
                continue
        if re.match(r"^-\s+", stripped):
            flush_op()
            target_kind = target_name = None
            in_target = False
            rest = re.sub(r"^-\s+", "", stripped)
            m_t = re.match(r"^target:\s*\{(.*)\}\s*$", rest)
            if m_t:
                for part in m_t.group(1).split(","):
                    if ":" in part:
                        k, v = part.split(":", 1)
                        if k.strip() == "kind":
                            target_kind = _strip_yaml_scalar(v).lower()
                        elif k.strip() == "name":
                            target_name = _strip_yaml_scalar(v)
            elif rest.startswith("target:"):
                in_target = True
            continue
        if in_target:
            if ":" in stripped and not stripped.startswith("patch:"):
                k, v = stripped.split(":", 1)
                if k.strip() == "kind":
                    target_kind = _strip_yaml_scalar(v).lower()
                elif k.strip() == "name":
                    target_name = _strip_yaml_scalar(v)
                continue
            in_target = False
        if stripped.startswith("patch:"):
            in_patch = True
            patch_indent = indent
    flush_op()
    return patches


def _parse_k8s_docs(text):
    """Extract [{kind, name, namespace}] from YAML documents in text (stdlib only)."""
    docs = []
    for chunk in re.split(r"(?m)^---\s*$", text):
        kind, meta_name, meta_ns, in_meta, meta_indent = None, None, None, False, None
        for raw in chunk.splitlines():
            line = raw.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            indent = len(line) - len(line.lstrip(" "))
            if indent == 0:
                in_meta = bool(re.match(r"^metadata:\s*$", line))
                meta_indent = None
                m = re.match(r"^kind:\s*(\S+)\s*$", line)
                if m:
                    kind = _strip_yaml_scalar(m.group(1))
                continue
            if in_meta:
                if meta_indent is None:
                    meta_indent = indent
                if indent == meta_indent:
                    m_n = re.match(r"^\s+name:\s*(\S+)\s*$", line)
                    if m_n:
                        meta_name = _strip_yaml_scalar(m_n.group(1))
                    m_ns = re.match(r"^\s+namespace:\s*(\S+)\s*$", line)
                    if m_ns:
                        meta_ns = _strip_yaml_scalar(m_ns.group(1))
        if kind and meta_name:
            docs.append({"kind": kind.lower(), "name": meta_name, "namespace": meta_ns})
    return docs


def _collect_dir_manifests(folder, visited=None):
    """Collect parsed k8s documents and kustomize namespace/patches for a directory."""
    visited = visited if visited is not None else set()
    real = folder.resolve()
    if real in visited or not folder.is_dir():
        return None, [], []
    visited.add(real)
    kust = folder / "kustomization.yaml"
    if not kust.is_file():
        docs = []
        for f in sorted(list(folder.glob("*.yaml")) + list(folder.glob("*.yml"))):
            if "patch" in f.name or f.name.endswith(".encrypted.yaml"):
                continue
            docs.extend(_parse_k8s_docs(f.read_text(encoding="utf-8", errors="replace")))
        return None, docs, []
    kust_text = kust.read_text(encoding="utf-8", errors="replace")
    ns, resources = _parse_kustomize_resources(kust_text)
    patches = _parse_kustomize_name_patches(kust_text)
    docs = []
    for res in resources:
        target = (folder / res).resolve()
        if target.is_dir():
            _, sub_docs, sub_patches = _collect_dir_manifests(target, visited)
            docs.extend(sub_docs)
            patches = sub_patches + patches
        elif target.is_file() and target.suffix in (".yaml", ".yml"):
            docs.extend(_parse_k8s_docs(target.read_text(encoding="utf-8", errors="replace")))
    return ns, docs, patches


def tree_k8s_workloads(k8s_dir, excluded_dirs=()):
    """Derive {dir_name: {namespace, kind, name} | None | str_error} from independent k8s manifests."""
    out = {}
    base = Path(k8s_dir)
    for d in tree_k8s_dirs(k8s_dir):
        if d in excluded_dirs:
            continue
        kust_ns, docs, patches = _collect_dir_manifests(base / d)
        workloads = [doc for doc in docs if doc["kind"] in WORKLOAD_KINDS]
        for p_kind, p_old, p_new in patches:
            for w in workloads:
                if w["kind"] == p_kind and w["name"] == p_old:
                    w["name"] = p_new
        if not workloads:
            out[d] = None
        elif len(workloads) > 1:
            out[d] = f"found {len(workloads)} Deployment/StatefulSet workloads"
        else:
            w = workloads[0]
            ns_docs = [doc["name"] for doc in docs if doc["kind"] == "namespace"]
            ns = kust_ns or w["namespace"] or (ns_docs[0] if ns_docs else d)
            out[d] = {"namespace": ns, "kind": w["kind"], "name": w["name"]}
    return out


def parse_approvals(text):
    """{row key: schedule text or None} for every two-space key under `schedules:`; the key rule is the one scheduleApproval() in stewards.ts uses."""
    rows, inside, current = {}, False, None
    for line in text.splitlines():
        if re.match(r"^schedules:(?:\s+#.*|\s*)$", line):
            inside = True
            continue
        if inside and re.match(r"^\S", line) and not line.startswith("#"):
            break
        if not inside:
            continue
        m = re.match(r"^  ([A-Za-z0-9_-]+):(?:\s+#.*|\s*)$", line)
        if m:
            current = m.group(1)
            rows[current] = None
            continue
        if re.match(r"^ {0,2}[^ \t#]", line):
            current = None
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
    """Required fields (non-blank strings), types, uniqueness, prefixes with a real suffix, pairing, seats, approval rows, workloads."""
    p = []
    agents = reg.get("agents")
    if not isinstance(agents, list) or not agents:
        return ["agents: missing or empty"]
    names, brains, trigs, wl_ns_seen, wl_seen = {}, {}, {}, {}, {}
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
        own_pod_ns = None
        if host in ("agent-host", "omarchy"):
            if brain and not brain.startswith("thread:"):
                p.append(f"agents[{n}].host: {host} needs a thread: brain")
        elif host.startswith("own-pod:"):
            ns = host[len("own-pod:"):]
            if not ns.strip():
                p.append(f"agents[{n}].host: {host!r} has nothing after own-pod:")
            else:
                own_pod_ns = ns
                if brain != "pod:" + ns:
                    p.append(f"agents[{n}].host: {host} needs brain pod:{ns}")
        elif host:
            p.append(f"agents[{n}].host: must be agent-host, omarchy or own-pod:<namespace> (got {host!r})")
        seat = a.get("seat")
        if seat == "none":
            if not _str(a.get("note")):
                p.append(f"agents[{n}].seat: none needs a row note")
        elif _str(seat) and seat not in ctx["seats"]:
            p.append(f"agents[{n}].seat: {seat!r} is not a key of seats.json")
        trig_ns_list = []
        if not isinstance(a.get("triggers"), list) or not a.get("triggers"):
            if "triggers" in a:
                p.append(f"agents[{n}].triggers: must be a non-empty list")
        else:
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
                    elif kind in ("bridge", "shim"):
                        trig_ns_list.append(rest)
                        if rest not in ctx["k8s_dirs"]:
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
        needs_wl = own_pod_ns is not None or bool(trig_ns_list)
        if "workload" not in a or a["workload"] is None:
            if needs_wl:
                p.append(f"agents[{n}].workload: missing")
        else:
            wl = a["workload"]
            if not isinstance(wl, dict):
                p.append(f"agents[{n}].workload: must be an object")
            else:
                w_ns = _str(wl.get("namespace"))
                w_kind = _str(wl.get("kind"))
                w_name = _str(wl.get("name"))
                for wf, wv in (("namespace", w_ns), ("kind", w_kind), ("name", w_name)):
                    if wf not in wl or wl[wf] in ("", None):
                        p.append(f"agents[{n}].workload.{wf}: missing")
                    elif not wv:
                        p.append(f"agents[{n}].workload.{wf}: must be a non-blank string")
                if w_ns and not K8S_LABEL_RX.match(w_ns):
                    p.append(f"agents[{n}].workload.namespace: {w_ns!r} is not a valid k8s DNS label")
                if w_kind and w_kind not in WORKLOAD_KINDS:
                    p.append(f"agents[{n}].workload.kind: must be one of {', '.join(WORKLOAD_KINDS)} (got {w_kind!r})")
                if w_name and not K8S_LABEL_RX.match(w_name):
                    p.append(f"agents[{n}].workload.name: {w_name!r} is not a valid k8s DNS label")
                if w_ns:
                    if own_pod_ns is not None and w_ns != own_pod_ns:
                        p.append(f"agents[{n}].workload.namespace: {w_ns!r} differs from host own-pod:{own_pod_ns}")
                    for tns in trig_ns_list:
                        if w_ns != tns:
                            p.append(f"agents[{n}].workload.namespace: {w_ns!r} differs from trigger namespace {tns!r}")
                    if w_ns in wl_ns_seen:
                        p.append(f"agents[{n}].workload.namespace: duplicate of {wl_ns_seen[w_ns]}")
                    wl_ns_seen[w_ns] = n
                if w_ns and w_kind and w_name:
                    w_key = (w_ns, w_kind, w_name)
                    if w_key in wl_seen:
                        p.append(f"agents[{n}].workload: duplicate of {wl_seen[w_key]}")
                    wl_seen[w_key] = n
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
    # k8s manifest workloads (bidirectional against agents.json)
    own = {a["host"] for a in agents if _str(a.get("host"))}
    expected_wl = ctx["k8s_workloads"]
    by_wl_ns = {}
    for a in agents:
        wl = a.get("workload")
        if isinstance(wl, dict) and _str(wl.get("namespace")):
            by_wl_ns.setdefault(wl["namespace"], (a.get("name"), wl))
    matched_wl_ns = set()
    for d in ctx["k8s_dirs"]:
        if d in na.get("k8s-dir", set()):
            continue
        exp = expected_wl.get(d)
        if exp is None:
            p.append(f"k8s/{d}: no Deployment or StatefulSet workload found in manifests")
        elif isinstance(exp, str):
            p.append(f"k8s/{d}: {exp}")
        elif isinstance(exp, dict):
            exp_ns = exp.get("namespace")
            matched_wl_ns.add(exp_ns)
            hit = by_wl_ns.get(exp_ns)
            if hit is None:
                p.append(f"k8s/{d} workload ({exp.get('kind')} {exp.get('name')} in {exp_ns}): no row in agents.json has this workload")
            else:
                rname, rwl = hit
                if rwl.get("kind") != exp.get("kind") or rwl.get("name") != exp.get("name"):
                    p.append(f"agents[{rname}].workload: expected {exp.get('kind')} {exp.get('name')} from k8s/{d}, got {rwl.get('kind')} {rwl.get('name')}")
    for ns, (rname, _rwl) in sorted(by_wl_ns.items()):
        if ns not in matched_wl_ns:
            p.append(f"agents[{rname}].workload: namespace {ns!r} has no matching k8s manifest workload")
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


def retired_hook(hook_path):
    """Run the homelab-chat hook against retired coordinator and pane-bin/ledger Bash commands; fail if any is not denied (exit 2)."""
    path = Path(hook_path)
    if not path.is_file():
        raise InputError(f"retired hook: cannot read ({hook_path})")
    p = []
    with tempfile.TemporaryDirectory() as td:
        log_file = Path(td) / "hook.jsonl"
        env = {**os.environ, "HOMELAB_CHAT_HOOK_LOG": str(log_file)}
        for label, cmd in RETIRED_HOOK_CASES:
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
            proc = subprocess.run([sys.executable, "-I", str(path)], input=payload, capture_output=True, text=True, env=env)
            if proc.returncode != 2:
                p.append(f"retired hook ({label}): expected exit 2 (denied), got {proc.returncode}")
    return p


# ---- main ----

def build_ctx(args, excluded_k8s=()):
    ts = read_text(args.stewards_ts, "stewards.ts")
    pinned = read_json(args.pinned, "pinned-sources.json")
    if not isinstance(pinned, dict):
        raise InputError("pinned-sources.json: not an object")
    ctx = {
        "steward_specs": parse_stewards(ts),
        "approvals": parse_approvals(read_text(args.approvals, "schedule-approvals.yaml")),
        "pins": [x for x in pinned.get("alert_steward_pins", []) if isinstance(x, dict)] if isinstance(pinned.get("alert_steward_pins", []), list) else [],
    }
    seats = read_json(args.seats, "seats.json")
    if not isinstance(seats, dict) or not isinstance(seats.get("seats"), dict) or not seats["seats"]:
        raise InputError("seats.json: no `seats` object")
    ctx["seats"] = {*seats["seats"], *seats.get("helper_settings", {})}
    ctx["k8s_dirs"] = tree_k8s_dirs(args.k8s_dir) if args.k8s_dir else list(pinned.get("k8s_steward_dirs", []))
    ctx["k8s_workloads"] = tree_k8s_workloads(args.k8s_dir, excluded_k8s) if args.k8s_dir else dict(pinned.get("k8s_workloads", {}))
    ctx["lead_types"] = tree_lead_types(args.leads_dir) if args.leads_dir else dict(pinned.get("lead_types", {}))
    if not ctx["k8s_dirs"] or not ctx["lead_types"] or (not args.k8s_dir and not ctx["k8s_workloads"]):
        raise InputError("pinned-sources.json: no k8s_steward_dirs, k8s_workloads or lead_types")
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
    excluded_k8s = {e["id"] for e in not_agents(reg) if isinstance(e, dict) and e.get("kind") == "k8s-dir" and _str(e.get("id"))}
    ctx = build_ctx(args, excluded_k8s=excluded_k8s)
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
    if args.check_retired_hook:
        problems += retired_hook(args.check_retired_hook)
    fields = {"mode": mode, "agents": len(_agents(reg)), "threads_file": bool(args.threads_file), "retired_hook_checked": bool(args.check_retired_hook), "problem_count": len(problems)}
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
    ap.add_argument("--check-retired-hook", nargs="?", const=str(DEFAULT_RETIRED_HOOK), default=None, metavar="PATH", help="fail unless the homelab-chat hook denies retired coordinator and ledger commands")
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
