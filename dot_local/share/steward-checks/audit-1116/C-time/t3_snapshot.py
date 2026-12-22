#!/usr/bin/env python3
"""Stage 1: one short read-only pass over the T3 DB. Writes <out>/t3_snapshot.json.
No time filter on turn_items or nodes (no index); only by (thread_id, run_id)."""
import json, sqlite3, sys, os, time, re

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lead_rule import Seats  # noqa: E402

DB = os.path.expanduser("~/.t3/userdata/statev2.sqlite")


def needs_seat(ran, th, start):
    """Whether a report can name this thread, so the snapshot stores its seat: it ran in the window, has a pull request, or changed since the start.
    Reading the first message of every thread there is takes minutes."""
    return bool(ran or th["prs"] or th["updated"] >= start)


def snapshot(start, end, out):
    t0 = time.time()
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    con.execute("PRAGMA query_only=1")
    snap = {"start": start, "end": end, "threads": {}, "runs": [], "msgs": {}, "subagents": [],
            "rtreq": [], "native": {}, "errors": {}}
    # threads (all: lineage and PR links are needed for old parents too)
    for tid, title, created, archived, deleted, pj in con.execute(
            "select thread_id,title,created_at,archived_at,deleted_at,payload_json from orchestration_v2_projection_threads"):
        p = json.loads(pj)
        ms = p.get("modelSelection") or {}
        lin = p.get("lineage") or {}
        prs = []
        for pr in (p.get("pullRequests") or []):
            sn = pr.get("snapshot") or {}
            prs.append(dict(repo=pr.get("repository"), n=pr.get("number"), source=pr.get("source"),
                            linkedAt=pr.get("linkedAt"), state=sn.get("state"), mergedAt=sn.get("mergedAt"),
                            title=sn.get("title")))
        snap["threads"][tid] = dict(title=title or "", created=created, archived=archived, deleted=deleted,
                                    inst=p.get("providerInstanceId"), model=ms.get("model"),
                                    parent=lin.get("parentThreadId"), rel=lin.get("relationshipToParent"),
                                    root=lin.get("rootThreadId"), createdBy=p.get("createdBy"),
                                    source=p.get("creationSource"), prs=prs,
                                    branch=p.get("branch"), updated=p.get("updatedAt") or "")
    # runs overlapping the window (end padded 15 min: later rows only used to see what the clamp cut)
    pad_end = end  # clamp to --end exactly; we only keep runs that started by end
    for rid, tid, st, req, comp, pj in con.execute(
            "select run_id,thread_id,status,requested_at,completed_at,payload_json from orchestration_v2_projection_runs"
            " where requested_at<=? and (completed_at is null or completed_at>=?)", (pad_end, start)):
        p = json.loads(pj)
        ms = p.get("modelSelection") or {}
        eff = None
        for o in (ms.get("options") or []):
            if o.get("id") == "effort":
                eff = o.get("value")
        snap["runs"].append(dict(rid=rid, tid=tid, ord=p.get("ordinal"), st=st, req=req,
                                 started=p.get("startedAt"), comp=comp, inst=p.get("providerInstanceId"),
                                 model=ms.get("model"), effort=eff, umid=p.get("userMessageId")))
    seats, ran = Seats(con), {r["tid"] for r in snap["runs"]}
    for tid, th in snap["threads"].items():
        if needs_seat(tid in ran, th, start):
            th["seat"] = seats.seat_of(tid, th["inst"])
    snap["thread_updated"] = {}
    # user messages (text head only)
    for mid, tid, rid, created, cb, cs, head in con.execute(
            "select message_id,thread_id,run_id,created_at,json_extract(payload_json,'$.createdBy'),"
            "json_extract(payload_json,'$.creationSource'),substr(json_extract(payload_json,'$.text'),1,300)"
            " from orchestration_v2_projection_messages where role='user' and created_at>=?", (start[:10] + "T00:00",)):
        snap["msgs"][mid] = dict(tid=tid, created=created, by=cb, src=cs, head=head or "")
    # subagents (Agent-tool children)
    for sid, tid, rid, child, origin, st, sa, ca, drv, inst in con.execute(
            "select subagent_id,thread_id,run_id,child_thread_id,origin,status,started_at,completed_at,driver,provider_instance_id"
            " from orchestration_v2_projection_subagents where started_at>=? or completed_at>=?", (start, start)):
        snap["subagents"].append(dict(sid=sid, tid=tid, rid=rid, child=child, origin=origin, st=st, start=sa,
                                      comp=ca, drv=drv, inst=inst))
    for rq in con.execute("select thread_id,kind,status,created_at,resolved_at from orchestration_v2_projection_runtime_requests"
                          " where created_at>=?", (start,)):
        snap["rtreq"].append(dict(tid=rq[0], kind=rq[1], st=rq[2], created=rq[3], resolved=rq[4]))
    for tid, pj in con.execute("select thread_id,payload_json from orchestration_v2_projection_provider_threads"):
        p = json.loads(pj)
        nid = (p.get("nativeThreadRef") or {}).get("nativeId")
        if nid:
            snap["native"][nid] = [tid, p.get("providerInstanceId")]
    # failed runs: error text via the failed-error index (thread_id, run_id, ...)
    failed = [r for r in snap["runs"] if r["st"] == "failed"]
    for r in failed:
        row = con.execute("select payload_json from orchestration_v2_projection_turn_items where thread_id=? and run_id=?"
                          " and type='error' and status='failed' order by updated_at desc limit 1",
                          (r["tid"], r["rid"])).fetchone()
        if row:
            p = json.loads(row[0])
            fl = p.get("failure") or {}
            if isinstance(fl, dict):
                snap["errors"][r["rid"]] = [str(fl.get("class")), str(fl.get("message"))[:300]]
            else:
                snap["errors"][r["rid"]] = ["?", str(fl)[:300]]
    con.close()
    snap["took_s"] = round(time.time() - t0, 1)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "t3_snapshot.json"), "w") as f:
        json.dump(snap, f)
    return snap


if __name__ == "__main__":
    s = snapshot(sys.argv[1], sys.argv[2], sys.argv[3])
    print(len(s["runs"]), "runs", len(s["threads"]), "threads", len(s["msgs"]), "msgs", len(s["errors"]), "errors", s["took_s"], "s")
