"""Delivery and receipt faults. Each sequence starts with two nonempty scratch threads."""

import json
import os
import subprocess
from pathlib import Path
from uuid import UUID

from scratch import append_rows, iso, now_ms

MIN = 60_000
HOUR = 60 * MIN
CAP = 8_000
ALIAS = str(UUID(int=0xA11A, version=4))  # Fixed synthetic destination for the alias check.
BLOCKED = {"semantic-triage", "notify-coordinator-card", "watchdog-alert", "handle-watchdog-choice"}


# ---- one tick's own files: the same formats the old driver wrote ----

def lines_of(path):
    return [line.split() for line in path.read_text().splitlines() if line.strip()]


def events(t):
    return lines_of(t.file("events"))


def sends(t):
    return lines_of(t.file("sends"))


def run_show(t):
    show = json.loads(t.file("run.json").read_text())
    return show if show["run"]["status"] == "completed" and isinstance(show["steps"], list) else {}


def runres(t):
    result = run_show(t).get("run", {}).get("result")
    return result if isinstance(result, dict) else {}


def runout(t):
    return runres(t).get("outcome")


def no_triage_or_card(t):
    steps = run_show(t).get("steps") or []
    return (bool(steps) and not any(step.get("name") in BLOCKED for step in steps)
            and not t.file("question.json").exists() and not t.file("ack.json").exists())


def acknowledged(t):
    """The question, the acknowledgement and the run agree, and the run ended alerted:ack."""
    if not (t.file("ack.json").exists() and t.file("question.json").exists()):
        return False
    ack = json.loads(t.file("ack.json").read_text())
    question = json.loads(t.file("question.json").read_text())
    run_id = run_show(t).get("run", {}).get("runId")
    return (bool(run_id) and ack.get("run") == question.get("runId") == run_id
            and question.get("name") == "watchdog-alert" and ack.get("signal_id") == "watchdog-alert-" + t.prefix.name
            and runout(t) == "alerted:ack")


def deliveries(t):
    return t.saved.get("deliveries") or []


def drow(t, marker):
    found = [d for d in deliveries(t) if marker and d.get("marker") == marker]
    return found[0] if len(found) == 1 else {}


def st_at(t, marker):
    found = [d for d in deliveries(t) if marker and d.get("marker") == marker]
    return found[0].get("outcome", "?") if found else "absent"


def rws(t, action, **want):
    if any(v is None for v in want.values()):
        return []
    return [r for r in t.rows if r.get("action") == action and all(r.get(k) == v for k, v in want.items())]


def srow(t, kind, attempt=None):
    sent = t.sent(kind, attempt)
    return sent[0] if len(sent) == 1 else None


def num(row, key):
    value = row.get(key)
    return value if type(value) is int else None


def flagged(t, item):
    return ("plan-repeat " + item) in json.dumps(t.scan)


def hit(t, kind, orig=None):
    return any(e[0] == kind and len(e) > 2 and e[1] == "hit" and (orig is None or e[2] == orig) for e in events(t))


def hits_of(t, kind, orig, mapped):
    return [e for e in events(t) if len(e) > 3 and e[0] == kind and e[1] == "hit" and e[2] == orig and e[3] == mapped]


def passed_to(t, orig, mapped):
    return any(len(e) > 3 and e[0] == "send" and e[1] == "pass" and e[2] == orig and e[3] == mapped for e in events(t))


def dropped(t):
    total = 0
    for e in events(t):
        if len(e) > 1 and e[0] == "drop-count" and e[1].startswith("dropped="):
            total += int(e[1].partition("=")[2] or 0)
    return total


def captured(t, marker, dest, mapped=None):
    """The one text sent to dest (to its mapped id, when given) that ends with the marker, or None."""
    if not marker:
        return None
    want = dest if mapped is None else mapped
    texts = [Path(e[0]).read_text() for e in sends(t) if len(e) == 3 and e[1] == dest and e[2] == want]
    texts = [text for text in texts if text.endswith(f"[{marker}]")]
    return texts[0] if len(texts) == 1 else None


def norm(text, marker):
    return text.removesuffix(f"[{marker}]")


def absent_from(s, thread, marker):
    """True when the marker is not in the thread. The read goes to the real CLI, not the shim."""
    out = subprocess.run([s.binary, "thread", "show", "--messages", "800", "--json", thread, "--base-dir", s.base],
                         capture_output=True, text=True, timeout=120, check=True)
    return not any(marker in str(m.get("text", "")) for m in json.loads(out.stdout)["messages"])


def ledger_row(name):
    return {"name": name, "status": "active", "state": "constructed, never read", "pane": "", "conversation": "",
            "closed_at": None, "parked_at": None, "parked_why": None, "unparked_at": None}


class Home:
    """One fresh scratch home, ticked on a constructed clock. The clock starts five hours back, so each
    read-back deadline falls on the tick named for it. `passes` also requires a pass-through send on each
    notice-sending tick, as the old B1-faults checks did."""

    def __init__(self, s, ledger=(), passes=False):
        assert s.seam, "the watchdog has no WATCHDOG_NOW seam, so the constructed clock cannot run"
        assert "AGENT_COORDINATOR_THREAD_ID" not in os.environ, "AGENT_COORDINATOR_THREAD_ID is set, so the alias control cannot be trusted"
        for thread in (s.coord, s.main_real):
            s.seed_message(thread)
        s.source("ledger", [ledger_row(name) for name in ledger])
        self.s, self.passes, self.problems = s, passes, []
        self.t0 = now_ms() - 5 * HOUR

    def check(self, cond, msg):
        if not cond:
            self.problems.append(msg)

    def absent(self, label, thread, marker):
        self.check(bool(marker) and absent_from(self.s, thread, marker), f"{label}")

    def real(self, label, thread, marker):
        """The real thread holds the marker once, and its contents match the captured sends."""
        if not marker:
            self.check(False, f"{label}: the marker is missing")
            return
        try:
            self.s.cli_read(thread, 800, marker)
        except AssertionError as err:
            self.check(False, f"{label}: {err}")

    def seed(self, item, prefix, minute):
        """Two plan-failed runs five and four minutes before the tick, so the item is flagged at that tick and not before."""
        seam = self.t0 + minute * MIN
        append_rows(self.s.log, [dict(workflow="change", run=f"{prefix}-{i}", item=item, stage="end",
                                      outcome="plan-failed", utc=iso(seam - back * MIN))
                                 for i, back in enumerate((5, 4))])

    def tick(self, key, minute, fault=""):
        ms = self.t0 + minute * MIN
        self.s.source("obl", {"ok": True, "read_at": iso(ms)[:19] + "Z", "items": []})
        t = self.s.tick(key, ms=ms, fault=fault)
        self.check(all(len(text) <= CAP for text in t.texts), f"{key}: a notice was over {CAP} characters")
        if self.passes and rws(t, "watchdog-delivery", outcome="sent"):
            self.check(any(e[0] == "send" and e[1] == "pass" for e in events(t)),
                       f"{key}: a notice was sent with no pass-through send logged")
        return t

    def done(self):
        assert not self.problems, "; ".join(self.problems)


def read_back_chain(h, tag, ticks, item, fault):
    """Thread-gone or thread-state. At t1 the plan notice and its card each reach the Coordinator once, and both stay
    pending at t2. At t3 both read-backs fail, and each gets one attempt-2 retry with a fresh marker. The failed plan
    read also opens one new first-attempt card. Everything is confirmed at t4 once the reads recover, with no send."""
    t1, t2, t3, t4 = ticks
    coord, c = h.s.coord, h.check
    for t in (t1, t3):
        c(acknowledged(t), f"{tag}: no acknowledged watchdog card on {t.prefix.name}")
    sent1 = rws(t1, "watchdog-delivery", outcome="sent")
    plan1 = [r for r in sent1 if r.get("kind") == "plan-repeat" and r.get("attempt") == 1]
    card1 = [r for r in sent1 if r.get("kind") == "watchdog-alert" and r.get("attempt") == 1]
    c(len(sent1) == 2 and len(plan1) == 1 and len(card1) == 1,
      f"{tag}1: want one plan notice and one card sent, got {len(sent1)} sends")
    pm = plan1[0].get("marker") if len(plan1) == 1 else None
    cm = card1[0].get("marker") if len(card1) == 1 else None
    exp = {m for m in (pm, cm) if m}
    c(len(exp) == 2, f"{tag}1: the plan notice and the card do not both have a marker")
    c(all(r.get("destination") == coord for r in sent1), f"{tag}1: a notice was not sent to the Coordinator")
    c(len(plan1) == 1 and plan1[0].get("items") == [item] and plan1[0].get("anchor") == "anchor",
      f"{tag}1: want the plan notice for {item} with a known anchor")
    c(len(card1) == 1 and card1[0].get("anchor") == "anchor", f"{tag}1: want the card with a known anchor")
    cap_p, cap_c = captured(t1, pm, coord), captured(t1, cm, coord)
    named = [ln.split(";", 1)[0] for ln in (cap_p or "").splitlines() if ln.startswith("- item ")]
    c(named == [f"- item {item}"], f"{tag}1: the captured plan notice does not name {item}")
    c(cap_c is not None and "watchdog-alert" in cap_c, f"{tag}1: the captured card does not carry the watchdog-alert title")
    c(sum(1 for e in events(t1) if len(e) > 2 and e[0] == "send" and e[1] == "pass" and e[2] == coord) == 2,
      f"{tag}1: send passes to the Coordinator are not 2")
    c(st_at(t1, pm) == "pending" and st_at(t1, cm) == "pending",
      f"{tag}1: the plan notice and the card are not both pending ({st_at(t1, pm)}, {st_at(t1, cm)})")
    # t2: both still pending, nothing else pending, nothing sent.
    c(hit(t2, fault, coord), f"{tag}2: no {fault} hit on the read-back")
    pend2 = {d.get("marker") for d in deliveries(t2) if d.get("outcome") == "pending"}
    c(pend2 == exp, f"{tag}2: pending markers are {sorted(str(m) for m in pend2)}, want exactly the two sent at {t1.prefix.name}")
    for m, kind in ((pm, "plan-repeat"), (cm, "watchdog-alert")):
        d = drow(t2, m)
        c(d.get("kind") == kind and d.get("dest") == coord and d.get("attempt") == 1 and d.get("outcome") == "pending",
          f"{tag}2: the {kind} notice is not pending at the Coordinator on attempt 1")
    c(not rws(t2, "watchdog-delivery", outcome="sent"), f"{tag}2: a notice was sent while the reads were refused")
    # t3: the failure rows, the scan counters and the saved originals match the markers sent at t1.
    for k in (t2, t3):
        c(len([e for e in events(k) if e[:4] == [fault, "hit", coord, coord]]) == 2,
          f"{k.prefix.name}: expected a failed read for each pending delivery")
    fails = rws(t3, "watchdog-readback", outcome="readback-failed")
    c(len(fails) == len(exp) and {r.get("marker") for r in fails} == exp,
      f"{tag}3: readback-failed rows are {sorted(str(r.get('marker')) for r in fails)}, want exactly the two sent at {t1.prefix.name}")
    c(all(r.get("destination") == coord and r.get("attempt") == 1
          and r.get("kind") == ("plan-repeat" if r.get("marker") == pm else "watchdog-alert") for r in fails),
      f"{tag}3: a failure row has the wrong kind, destination or attempt")
    s3 = t3.scan
    c(num(s3, "readbackFailures") == len(exp), f"{tag}3: readbackFailures is {s3.get('readbackFailures')}, want {len(exp)}")
    c(num(s3, "cardReadbackFailures") == 1, f"{tag}3: cardReadbackFailures is {s3.get('cardReadbackFailures')}, want 1")
    c(num(s3, "cardNoticeFailures") == 1, f"{tag}3: cardNoticeFailures is {s3.get('cardNoticeFailures')}, want 1")
    for m in (pm, cm):
        c(drow(t3, m).get("outcome") == "readback-failed", f"{tag}3: the saved original {m} is not readback-failed")
    # One attempt-2 retry per failed notice, matched to its original by kind, items and text. The failed plan read opens one new card.
    retries = rws(t3, "watchdog-delivery", outcome="sent", attempt=2)
    rmarks = [r.get("marker") for r in retries]
    c(len(retries) == len(exp) and all(r.get("destination") == coord for r in retries),
      f"{tag}3: want one attempt-2 retry to the Coordinator for each failed notice, got {len(retries)}")
    c(len(set(rmarks)) == len(rmarks) and None not in rmarks and not (set(rmarks) & exp), f"{tag}3: a retry reused a marker")
    for m in (pm, cm):
        o, oc = drow(t3, m), captured(t1, m, coord)
        match = []
        for r in retries:
            rc = captured(t3, r.get("marker"), coord)
            if oc is not None and rc is not None and r.get("kind") == o.get("kind") and r.get("items") == o.get("items") \
                    and norm(rc, r.get("marker")) == norm(oc, m):
                match.append(r)
        c(len(match) == 1, f"{tag}3: the retry of the {o.get('kind')} notice does not match its text, kind and items ({len(match)} matches)")
    news = rws(t3, "watchdog-delivery", outcome="sent", kind="watchdog-alert", attempt=1)
    c(len(news) == 1 and news[0].get("destination") == coord and news[0].get("marker") not in exp
      and news[0].get("marker") not in rmarks,
      f"{tag}3: want one new first-attempt card for the failed plan read, separate from the card retry")
    c(len(rws(t3, "watchdog-delivery", outcome="sent")) == len(retries) + 1,
      f"{tag}3: notices sent were not exactly the retries and the new card")
    # t4: after the reads recover, every retry and the new card are confirmed, and nothing else is sent.
    for r in retries + news:
        marker = r.get("marker")
        c(bool(captured(t3, marker, coord)) and drow(t3, marker).get("outcome") == "pending",
          f"{tag}3: missing capture or pending marker")
        proof = rws(t4, "watchdog-readback", outcome="confirmed", destination=coord, marker=marker,
                    kind=r.get("kind"), attempt=r.get("attempt"))
        c(len(proof) == 1 and drow(t4, marker).get("outcome") == "confirmed",
          f"{tag}4: the {r.get('kind')} notice {marker} was not confirmed after the reads recovered ({st_at(t4, marker)})")
    c(not rws(t4, "watchdog-delivery", outcome="sent"), f"{tag}4: a further send was made")


# ---- B1-faults ----

def coord_send_read(s):
    """bf-t1..t7: a refused send, refused read-backs, and a truncated read-back. Items 1 to 3 share one home: T2's
    exactly-one notice shows the refused T1 notice is not resent, and T6 checks item 2's retry closed at minute 64."""
    h = Home(s, passes=True)
    c = h.check
    h.seed("item-bf-1", "bf1", 0)
    # The repeat send fails first. Lose the scratch destination before the card opens.
    pin = s.ops / "coordinator-thread-id"
    saved = pin.read_bytes()
    try:
        t1 = h.tick("bf-t1", 0, f"send-fail {s.coord} clear-pin")
    finally:
        pin.write_bytes(saved)
    cards = rws(t1, "watchdog-delivery", kind="watchdog-alert")
    c(acknowledged(t1) and not sends(t1), "T1: the card must open without sending to a missing destination")
    c(len(cards) == 1 and cards[0]["destination"] == "" and cards[0]["outcome"] == "not-sent"
      and cards[0]["notifyFailures"] == cards[0]["cardNoticeFailures"] == 1
      and st_at(t1, cards[0]["marker"]) == "not-sent", "T1: missing card failure record or counts")
    c(hit(t1, "send-fail", s.coord), "T1: no send-fail hit on the Coordinator")
    c(len(rws(t1, "watchdog-delivery", kind="plan-repeat", outcome="not-sent")) == 1, "T1: want one not-sent notice")
    c((num(t1.scan, "notifyFailures") or 0) >= 1, "T1: notifyFailures is not counted")
    c(flagged(t1, "item-bf-1"), "T1: item-bf-1 is not still flagged")
    h.seed("item-bf-2", "bf2", 1)
    t2 = h.tick("bf-t2", 1, "read-fail")
    t3 = h.tick("bf-t3", 32, "read-fail")
    m2r = srow(t2, "plan-repeat")
    m2 = m2r.get("marker") if m2r else None
    c(hit(t2, "read-fail"), "T2: no read-fail hit")
    c(m2r is not None and m2r.get("anchor") == "unknown", "T2: want one notice for item-bf-2 with an unknown anchor")
    c(flagged(t2, "item-bf-2"), "T2: item-bf-2 is not flagged")
    c(st_at(t3, m2) == "readback-failed", f"T3: item-bf-2 notice not readback-failed at its deadline ({st_at(t3, m2)})")
    c(len(rws(t3, "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m2)) == 1,
      "T3: want one readback-failed row for the item-bf-2 notice")
    r3 = srow(t3, "plan-repeat", 2)
    c(r3 is not None and r3.get("destination") == s.coord, "T3: want one attempt-2 retry to the Coordinator")
    c((num(t3.scan, "readbackFailures") or 0) >= 1, "T3: readbackFailures below 1")
    c(flagged(t3, "item-bf-2"), "T3: the readback failure cleared item-bf-2")
    m3r = r3.get("marker") if r3 else None
    # T4 to T7: a truncated read-back. Pending before 30 minutes, readback-failed at the deadline, the anchor omitted,
    # every window full through 800, one retry, confirmed on a clean read.
    h.seed("item-bf-3", "bf3", 33)
    trunc = f"read-truncate {s.coord} item item-bf-3;"
    t4 = h.tick("bf-t4", 33, trunc)
    t5 = h.tick("bf-t5", 34, trunc)
    t6 = h.tick("bf-t6", 64, trunc)
    t7 = h.tick("bf-t7", 65)
    s4 = srow(t4, "plan-repeat")
    m4 = s4.get("marker") if s4 else None
    c(s4 is not None and s4.get("anchor") == "anchor", "T4: want one notice for item-bf-3 with a known anchor")
    c(st_at(t5, m4) == "pending", f"T5: item-bf-3 notice not pending before 30 minutes ({st_at(t5, m4)})")
    c(hit(t5, "read-truncate"), "T5: no read-truncate hit on the readback")
    c(st_at(t6, m4) == "readback-failed", f"T6: item-bf-3 notice not readback-failed at its deadline ({st_at(t6, m4)})")
    c(len(rws(t6, "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m4)) == 1,
      "T6: no readback-failed row for item-bf-3")
    r6 = srow(t6, "plan-repeat", 2)
    c(r6 is not None and r6.get("destination") == s.coord, "T6: want one attempt-2 retry for item-bf-3 to the Coordinator")
    m6 = r6.get("marker") if r6 else None
    wins = [e for e in events(t6) if e[0] == "truncate-window"]
    ns = sorted(int(e[1][2:]) for e in wins if len(e) > 1 and e[1].startswith("n="))
    c(ns == [50, 100, 200, 400, 800], f"T6: readback windows were {ns}, want 50 100 200 400 800")
    c(len(wins) == 5 and all("marker=yes" in e for e in wins), "T6: a window omitted the marker or was not read")
    anchor = [(d.get("anchorSha"), d.get("anchorRunId") or "-") for d in deliveries(t4) if m4 and d.get("marker") == m4]
    omitted = [tuple(e[1:]) for e in events(t6) if e[0] == "truncate-omit"]
    c(len(anchor) == 1 and bool(anchor[0][0]) and omitted == anchor * 5, "T6: the known anchor was not omitted in all five truncated reads")
    c(all(("returned=" + e[1][2:]) in e for e in wins if len(e) > 1 and e[1].startswith("n=")),
      "T6: a truncated read did not return its full size")
    c(st_at(t6, m3r) == "readback-failed", "T6: the item-bf-2 retry was not closed at its deadline")
    c(st_at(t7, m6) == "confirmed", f"T7: the item-bf-3 retry was not confirmed on a clean read ({st_at(t7, m6)})")
    h.done()


def coord_malformed(s):
    """bf-t8..t10: malformed read-backs. Unknown anchor, readback-failed at the deadline, one retry, closed with no third send."""
    h = Home(s, passes=True)
    c = h.check
    h.seed("item-bf-4", "bf4", 66)
    t8 = h.tick("bf-t8", 66, "read-garbage")
    t9 = h.tick("bf-t9", 97, "read-garbage")
    t10 = h.tick("bf-t10", 128)
    s8 = srow(t8, "plan-repeat")
    m8 = s8.get("marker") if s8 else None
    c(s8 is not None and s8.get("anchor") == "unknown", "T8: item-bf-4 notice does not have an unknown anchor")
    c(hit(t8, "read-garbage"), "T8: no read-garbage hit on the pre-send read")
    c(st_at(t9, m8) == "readback-failed", f"T9: item-bf-4 notice not readback-failed at its deadline ({st_at(t9, m8)})")
    c(hit(t9, "read-garbage"), "T9: no read-garbage hit on the readback")
    r9 = srow(t9, "plan-repeat", 2)
    m9 = r9.get("marker") if r9 else None
    c(r9 is not None and r9.get("destination") == s.coord, "T9: want one attempt-2 retry for item-bf-4 to the Coordinator")
    c(st_at(t10, m9) == "readback-failed", f"T10: item-bf-4 retry not closed at its deadline ({st_at(t10, m9)})")
    c(not t10.sent("plan-repeat"), "T10: a third send was made for item-bf-4")
    h.done()


def coord_pre_send_alias(s):
    """bf-t11..t15: the pre-send read is refused, then the Coordinator id is aliased and the send is corrected."""
    h = Home(s, passes=True)
    c = h.check
    h.seed("item-bf-5", "bf5", 129)
    t11 = h.tick("bf-t11", 129, "pre-send-read-fail")
    t12 = h.tick("bf-t12", 160)
    t13 = h.tick("bf-t13", 161)
    h.seed("item-bf-6", "bf6", 162)
    # The watchdog reads its Coordinator id from this file. Point it at the alias for T14 only, then put the real id back.
    coord_file = s.ops / "coordinator-thread-id"
    saved = coord_file.read_bytes()
    coord_file.write_text(ALIAS + "\n")
    try:
        t14 = h.tick("bf-t14", 162, f"alias-suggest {ALIAS} {s.coord}")
    finally:
        coord_file.write_bytes(saved)
    t15 = h.tick("bf-t15", 193)
    # T11 to T13: the pre-send read is refused, so the anchor is unknown and the notice never confirms.
    s11 = srow(t11, "plan-repeat")
    m11 = s11.get("marker") if s11 else None
    c(s11 is not None and s11.get("anchor") == "unknown", "T11: item-bf-5 notice does not have an unknown anchor")
    c(hit(t11, "pre-send-read-fail"), "T11: no pre-send-read-fail hit")
    c(st_at(t12, m11) == "readback-failed", f"T12: unknown-anchor notice did not fail at its deadline ({st_at(t12, m11)})")
    r12 = srow(t12, "plan-repeat", 2)
    m12 = r12.get("marker") if r12 else None
    c(r12 is not None and r12.get("anchor") == "anchor", "T12: the retry did not read a known anchor")
    c(st_at(t13, m12) == "confirmed", f"T13: the item-bf-5 retry was not confirmed ({st_at(t13, m12)})")
    # T14 and T15: a constructed alias is refused with a suggestion of the real Coordinator id.
    c(hit(t14, "alias-suggest", ALIAS), "T14: no alias-suggest hit on the constructed alias")
    c(not (s.ops / "coordinator-relay-thread-id").exists(),
      "T14: a coordinator relay thread file exists in scratch, so a send could bypass the alias control")
    c(any(e[0] == "read" and e[1] == "pass" and len(e) > 4 and e[2] == s.coord and e[3] == s.coord and e[4] == "1"
          for e in events(t14)), "T14: the pre-send anchor was not read at the suggested thread")
    c(not any(len(x) > 2 and x[1] == ALIAS for x in sends(t14)), "T14: a send reached the alias")
    s14 = srow(t14, "plan-repeat")
    m14 = s14.get("marker") if s14 else None
    c(s14 is not None and s14.get("destination") == s.coord and s14.get("anchor") == "anchor" and s14.get("route") == "direct"
      and s14.get("attempt") == 1 and s14.get("items") == ["item-bf-6"],
      "T14: the saved destination is not the suggested thread with a known anchor")
    c(len(t14.sent("plan-repeat")) == 1, "T14: more than one notice was sent")
    # Each send to the suggested thread is matched by its own marker. One copy of the plan-repeat notice names item-bf-6.
    # A card opened in the same tick is a separate send to the same thread, accounted for on its own.
    to_coord = [Path(x[0]).read_text() for x in sends(t14) if len(x) > 2 and x[1] == s.coord]
    pr_text = [text for text in to_coord if m14 and f"[{m14}]" in text]
    c(len(pr_text) == 1 and [ln.split(";", 1)[0] for ln in pr_text[0].splitlines() if ln.startswith("- item ")] == ["- item item-bf-6"],
      f"T14: the suggested thread did not receive exactly one plan-repeat notice naming item-bf-6 ({len(pr_text)} copies)")
    cards14 = t14.sent("watchdog-alert")
    card_copies = [text for text in to_coord if any(x.get("marker") and f"[{x.get('marker')}]" in text for x in cards14)]
    c(len(card_copies) == len(cards14) == 1 and cards14[0].get("attempt") == 1 and cards14[0].get("route") == "direct",
      f"T14: {len(cards14)} card send(s) recorded, {len(card_copies)} captured at the suggested thread")
    c(len(to_coord) == 1 + len(cards14), f"T14: {len(to_coord)} sends reached the suggested thread, want the notice and its own card(s) only")
    # Every send to the suggested thread follows its own one-message read of that thread (the pre-send anchor read),
    # and a send after a longer read of the same thread is paired with the expanded history it streams from.
    owed = unpaired = 0
    expanded = False
    for e in events(t14):
        if len(e) > 4 and e[0] == "read" and e[1] == "pass" and e[2] == s.coord and e[3] == s.coord and e[4] == "1":
            owed += 1
            expanded = False
        elif owed and len(e) > 4 and e[:4] == ["read", "pass", s.coord, s.coord] and int(e[4]) > 1:
            expanded = True
        elif len(e) > 2 and e[0] == "send" and e[1] == "pass" and e[2] == s.coord:
            if owed == 0 or not expanded:
                unpaired += 1
            else:
                owed -= 1
    c(unpaired == 0 and len(to_coord) >= 1,
      "T14: a send to the suggested thread lacked the initial read or the expanded history for a streaming reply")
    c(st_at(t15, m14) == "confirmed", f"T15: the alias notice was not confirmed on the suggested thread ({st_at(t15, m14)})")
    c(not t15.sent("plan-repeat"), "T15: a second delivery was made past 30 minutes")
    h.done()


def card_receipt(s):
    """bf-c1..c3: the watchdog card's marker is dropped on its deadline tick, then one retry is confirmed."""
    h = Home(s, ledger=["bf-card"], passes=True)
    c = h.check
    c1 = h.tick("bf-c1", 194)
    cards = c1.sent("watchdog-alert")
    c(len(cards) == 1, "C1: want one watchdog card")
    card_marker = cards[0].get("marker") if len(cards) == 1 else None
    c(isinstance(card_marker, str) and card_marker.startswith("wd-watchdog-alert-"), "C1: the card has no watchdog-alert marker")
    c2 = h.tick("bf-c2", 225, f"drop-marker {s.coord} {card_marker or 'missing-card-marker'}")
    c3 = h.tick("bf-c3", 226)
    c(hit(c2, "drop-marker"), "C2: no drop-marker hit")
    c(len(rws(c2, "watchdog-readback", outcome="readback-failed", kind="watchdog-alert", marker=card_marker)) == 1,
      "C2: the card was not readback-failed at its deadline")
    sc2 = c2.scan
    c(num(sc2, "readbackFailures") == 1, f"C2: readbackFailures is not 1 ({sc2.get('readbackFailures')})")
    c(num(sc2, "cardReadbackFailures") == 1, f"C2: cardReadbackFailures is not 1 ({sc2.get('cardReadbackFailures')})")
    c(sc2.get("outcome") == "receipt-unconfirmed", f"C2: the scan outcome is {sc2.get('outcome')}, want receipt-unconfirmed")
    c(num(sc2, "candidateCount") == 0, "C2: the card tick had other candidates, or candidateCount is missing")
    cr2 = c2.sent("watchdog-alert", 2)
    c(len(cr2) == 1 and cr2[0].get("destination") == s.coord, "C2: want one attempt-2 card retry to the Coordinator")
    c(len(cr2) == 1 and cr2[0].get("anchor") == "anchor", "C2: the retry did not capture a real message boundary")
    c(not c2.sent("watchdog-alert", 1), "C2: a second card was opened")
    # The failed card tick sends no first attempt, asks no choice, and skips triage.
    c(not rws(c2, "watchdog-delivery", outcome="sent", attempt=1), "C2: a first attempt was sent on the failed card tick")
    c(no_triage_or_card(c2), "C2: a choice was asked on the failed card tick")
    c(num(runres(c2), "candidateCount") == 0 and runres(c2).get("triage") == "skipped",
      f"C2: triage did not skip (triage {runres(c2).get('triage')})")
    c(runout(c2) == "receipt-unconfirmed", f"C2: the run's final outcome is {runout(c2)}, want receipt-unconfirmed")
    c(dropped(c2) >= 1, "C2: the drop-marker removed no message")
    mc2 = cr2[0].get("marker") if len(cr2) == 1 else None
    c(st_at(c3, mc2) == "confirmed", f"C3: the card retry was not confirmed ({st_at(c3, mc2)})")
    c(not c3.sent("watchdog-alert"), "C3: another card was sent")
    h.done()


def main_refused(s):
    """bf-m1..m3: the Main escalation due at two hours has its send refused. It stays open, with no duplicate on the next tick."""
    h = Home(s, ledger=["bf-main"], passes=True)
    c = h.check
    m1 = h.tick("bf-m1", 260)
    m2 = h.tick("bf-m2", 381, f"send-fail {s.main}")
    m3 = h.tick("bf-m3", 382)
    cm1 = m1.sent("watchdog-alert")
    c(len(cm1) == 1, "M1: want one card for the ledger item")
    mm1 = cm1[0].get("marker") if len(cm1) == 1 else None
    c(hit(m2, "send-fail", s.main), "M2: no send-fail hit on Main")
    c(all(e[2] == s.main for e in events(m2) if e[0] == "send-fail" and len(e) > 2), "M2: a send-fail reached a thread other than Main")
    c(len(rws(m2, "watchdog-delivery", kind="main-escalation", outcome="not-sent")) == 1, "M2: want one not-sent Main escalation")
    sm2 = m2.scan
    c(num(sm2, "notifyFailures") == 1, f"M2: notifyFailures is not 1 on the same tick ({sm2.get('notifyFailures')})")
    c(sm2.get("outcome") == "notice-unsent", f"M2: the scan outcome is {sm2.get('outcome')}, want notice-unsent")
    c(num(sm2, "candidateCount") == 0, "M2: the tick had candidates, or candidateCount is missing")
    c(not m2.sent("watchdog-alert"), "M2: a card was opened for the failed send")
    c(st_at(m2, mm1) == "confirmed", f"M2: the M1 card was not confirmed on its readback ({st_at(m2, mm1)})")
    c(num(sm2, "readbackFailures") == 0, "M2: a readback failed on a tick with no read fault")
    open_esc = [d for d in deliveries(m2) if d.get("kind") == "main-escalation" and d.get("outcome") == "not-sent"]
    c(len(open_esc) == 1, "M2: the failed escalation is not persisted as an open item")
    # The one delivery row of the tick is the failed Main escalation, and it matches the saved open item.
    mrow = rws(m2, "watchdog-delivery", kind="main-escalation", outcome="not-sent")
    open_row = open_esc[0] if len(open_esc) == 1 else {}
    c(len(mrow) == 1 and bool(open_row) and mrow[0].get("attempt") == 1 and mrow[0].get("destination") == s.main
      and open_row.get("attempt") == 1 and open_row.get("dest") == s.main
      and "ledger:bf-main" in (mrow[0].get("items") or []) and mrow[0].get("items") == open_row.get("items")
      and bool(mrow[0].get("marker")) and mrow[0].get("marker") == open_row.get("marker"),
      "M2: the failed Main escalation in delivery does not match the saved open item")
    c(len(mrow) == 1 and mrow[0].get("items") == ["ledger:bf-main"],
      f"M2: the due list is {mrow[0].get('items') if len(mrow) == 1 else mrow}, want exactly ledger:bf-main")
    c(not rws(m2, "watchdog-delivery", outcome="sent"), "M2: a notice was sent on the failed Main tick")
    c(no_triage_or_card(m2), "M2: a choice was asked on the failed Main tick")
    c(num(runres(m2), "candidateCount") == 0 and runres(m2).get("triage") == "skipped",
      f"M2: triage did not skip (triage {runres(m2).get('triage')})")
    c(runout(m2) == "notice-unsent", f"M2: the run's final outcome is {runout(m2)}, want notice-unsent")
    c(not m3.sent("main-escalation"), "M3: a Main escalation was sent on the following tick")
    c(num(m3.scan, "notifyFailures") == 0, "M3: a notice failed on the following tick, or notifyFailures is missing")
    h.done()


def thread_gone(s):
    """bf-g1..g4: the Coordinator read-backs are refused, so the notice and card never confirm and each is retried once."""
    h = Home(s, passes=True)
    h.seed("item-bf-7", "bf7", 384)
    ticks = [h.tick("bf-g1", 384, f"thread-gone {s.coord}"), h.tick("bf-g2", 400, f"thread-gone {s.coord}"),
             h.tick("bf-g3", 415, f"thread-gone {s.coord}"), h.tick("bf-g4", 416)]
    read_back_chain(h, "G", ticks, "item-bf-7", "read-gone")
    h.done()


def thread_state(s):
    """bf-s1..s4: the Coordinator read-backs answer with no messages, so the notice and card never confirm and each is retried once."""
    h = Home(s, passes=True)
    h.seed("item-bf-8", "bf8", 420)
    ticks = [h.tick("bf-s1", 420, f"thread-state {s.coord}"), h.tick("bf-s2", 440, f"thread-state {s.coord}"),
             h.tick("bf-s3", 451, f"thread-state {s.coord}"), h.tick("bf-s4", 452)]
    read_back_chain(h, "S", ticks, "item-bf-8", "read-state")
    h.done()


def main_escalation(s):
    """bfe-1..7: a liveness flag reaches the Coordinator and its card confirms. A Main escalation is due at two hours.
    Main's read-backs are refused at the deadline, so the escalation is retried once and the card for the failed read confirms."""
    h = Home(s, ledger=["bf-esc"])
    c = h.check
    t1 = h.tick("bfe-1", 700)
    t2 = h.tick("bfe-2", 819)
    t3 = h.tick("bfe-3", 820)
    t4 = h.tick("bfe-4", 849, f"thread-gone {s.main}")
    t5 = h.tick("bfe-5", 850, f"thread-gone {s.main}")
    t6 = h.tick("bfe-6", 851, f"thread-gone {s.main}")
    t7 = h.tick("bfe-7", 852)
    item = "ledger:bf-esc"
    head = (f"Watchdog escalation: flags unresolved for two hours or more: {item} (liveness). "
            "The Coordinator was told when each was first flagged.")
    # t1, t2: flagged on its first scan. One card reaches the Coordinator, its run is acknowledged, and it is confirmed on the next clean read.
    first = srow(t1, "liveness", 1) or {}
    live = first.get("marker")
    c(first.get("items") == [item] and first.get("destination") == s.coord and bool(captured(t1, live, s.coord)),
      "MR1: missing Coordinator liveness notice for the ledger item")
    c(st_at(t2, live) == "confirmed", "MR2: liveness notice not confirmed")
    cards1 = t1.sent("watchdog-alert")
    c(len(cards1) == 1 and cards1[0].get("destination") == s.coord, f"MR1: want one watchdog card to the Coordinator for {item}")
    c(acknowledged(t1), "MR1: the card has no acknowledged run")
    card_a = cards1[0].get("marker") if len(cards1) == 1 else None
    c(st_at(t2, card_a) == "confirmed", f"MR2: the card was not confirmed on a clean read ({st_at(t2, card_a)})")
    c(not rws(t2, "watchdog-delivery", outcome="sent"), "MR2: a notice was sent on the clean tick")
    # t3: due two hours after the flag. The only send is one Main escalation for this item alone, to the Main id.
    sent3 = rws(t3, "watchdog-delivery", outcome="sent")
    c(len(sent3) == 1 and sent3[0].get("kind") == "main-escalation" and sent3[0].get("attempt") == 1,
      "MR3: want one Main escalation (attempt 1) as the only send at two hours")
    e3 = sent3[0] if len(sent3) == 1 else {}
    m3 = e3.get("marker")
    c(e3.get("destination") == s.main and e3.get("items") == [item],
      f"MR3: the escalation is not for {item} alone, sent to the Main id ({e3.get('destination')}, {e3.get('items')})")
    c(drow(t3, m3).get("dest") == s.main and drow(t3, m3).get("outcome") == "pending", "MR3: the saved Main record is not pending at the Main id")
    text3 = captured(t3, m3, s.main, s.main_real)
    c(text3 is not None and text3.startswith(head), f"MR3: the escalation text does not name only {item}")
    c(passed_to(t3, s.main, s.main_real), "MR3: no pass-through send from the Main id to the scratch Main thread")
    # t4: one tick before the deadline, Main's read-backs refused: still pending, nothing sent, no card or triage.
    c(len(hits_of(t4, "read-gone", s.main, s.main_real)) == 1, "MR4: want one refused read-back of the Main id")
    c(st_at(t4, m3) == "pending", f"MR4: the Main escalation was not pending before its deadline ({st_at(t4, m3)})")
    c(not rws(t4, "watchdog-delivery", outcome="sent"), "MR4: a notice was sent before the deadline")
    c(num(t4.scan, "readbackFailures") == 0, "MR4: a read-back failed before the deadline")
    c(num(runres(t4), "candidateCount") == 0 and runres(t4).get("triage") == "skipped" and no_triage_or_card(t4),
      "MR4: a card or triage ran on a tick that only waits")
    # t5: the deadline, Main still refused. One failed read-back, the counts, one attempt-2 retry to Main, and one new card to the Coordinator.
    c(len(hits_of(t5, "read-gone", s.main, s.main_real)) == 1, "MR5: want one refused read-back of the Main id")
    rb5 = rws(t5, "watchdog-readback", outcome="readback-failed")
    c(len(rb5) == 1 and rb5[0].get("marker") == m3 and rb5[0].get("destination") == s.main and rb5[0].get("kind") == "main-escalation"
      and rb5[0].get("attempt") == 1 and rb5[0].get("items") == [item],
      f"MR5: want exactly one readback-failed row for the escalation, at the Main id and for {item}")
    c(drow(t5, m3).get("outcome") == "readback-failed", "MR5: the saved Main record is not readback-failed")
    s5 = t5.scan
    c(num(s5, "readbackFailures") == 1 and num(s5, "cardReadbackFailures") == 0 and num(s5, "cardNoticeFailures") == 0,
      f"MR5: counts are readbackFailures {s5.get('readbackFailures')}, cardReadbackFailures {s5.get('cardReadbackFailures')}, "
      f"cardNoticeFailures {s5.get('cardNoticeFailures')}; want 1, 0, 0")
    retry5 = t5.sent("main-escalation", 2)
    c(len(retry5) == 1 and retry5[0].get("destination") == s.main and retry5[0].get("items") == [item],
      f"MR5: want one attempt-2 retry for {item} to the Main id")
    m_retry = retry5[0].get("marker") if len(retry5) == 1 else None
    c(bool(m_retry) and m_retry != m3, "MR5: retry did not have a fresh marker")
    c(num(s5, "candidateCount") == 1 and num(runres(t5), "candidateCount") == 1, "MR5: expected only the failed Main read as a candidate")
    text_r = captured(t5, m_retry, s.main, s.main_real)
    c(text3 is not None and text_r is not None and norm(text_r, m_retry) == norm(text3, m3),
      "MR5: the retry text is not the first escalation's text")
    c(passed_to(t5, s.main, s.main_real), "MR5: the retry was not passed to the scratch Main thread")
    c(drow(t5, m_retry).get("attempt") == 2 and drow(t5, m_retry).get("dest") == s.main and drow(t5, m_retry).get("outcome") == "pending",
      "MR5: the saved retry is not pending on attempt 2 at the Main id")
    card5 = t5.sent("watchdog-alert", 1)
    c(len(card5) == 1 and card5[0].get("destination") == s.coord, "MR5: want one new first-attempt card to the Coordinator for the failed Main read-back")
    c(acknowledged(t5), "MR5: the card for the failed Main read-back has no acknowledged run")
    m_card = card5[0].get("marker") if len(card5) == 1 else None
    c(bool(captured(t5, m_card, s.coord)) and drow(t5, m_card).get("outcome") == "pending",
      "MR5: the Coordinator card was not delivered and saved pending")
    c(len(rws(t5, "watchdog-delivery", outcome="sent")) == 2, "MR5: sends on the deadline tick are not exactly the retry and the card")
    # t6: Main still refused. The Coordinator card is confirmed on this read; the retry is still pending and nothing is sent.
    c(len(hits_of(t6, "read-gone", s.main, s.main_real)) == 1, "MR6: want one refused read-back of the Main id (the retry)")
    c(st_at(t6, m_card) == "confirmed", f"MR6: the Coordinator card was not confirmed while Main was faulted ({st_at(t6, m_card)})")
    c(len(rws(t6, "watchdog-readback", outcome="confirmed", destination=s.coord, marker=m_card)) == 1,
      "MR6: no confirmed read-back row for the Coordinator card")
    c(st_at(t6, m_retry) == "pending", f"MR6: the Main retry was not pending while Main was faulted ({st_at(t6, m_retry)})")
    c(not rws(t6, "watchdog-delivery", outcome="sent"), "MR6: a notice was sent while Main was faulted")
    c(num(t6.scan, "readbackFailures") == 0, "MR6: a read-back failed before the retry's deadline")
    # t7: the first clean read. The retry is confirmed in Main, and nothing is sent.
    c(len(hits_of(t7, "read-gone", s.main, s.main_real)) == 0, "MR7: a Main read was refused on the clean tick")
    c(st_at(t7, m_retry) == "confirmed", f"MR7: the Main retry was not confirmed on the next clean read ({st_at(t7, m_retry)})")
    c(len(rws(t7, "watchdog-readback", outcome="confirmed", destination=s.main, marker=m_retry, attempt=2)) == 1,
      "MR7: no confirmed read-back row for the Main retry")
    c(not rws(t7, "watchdog-delivery", outcome="sent"), "MR7: a third send was made")
    c(num(t7.scan, "readbackFailures") == 0, "MR7: a read-back failed on the clean tick")
    c(num(runres(t7), "candidateCount") == 0 and no_triage_or_card(t7), "MR7: a card or triage ran on the clean tick")
    # Across the window: exactly two Main escalations, attempt 1 then attempt 2.
    mains = [r for t in (t1, t2, t3, t4, t5, t6, t7) for r in rws(t, "watchdog-delivery", kind="main-escalation")]
    c([r.get("attempt") for r in mains] == [1, 2], f"MR: Main escalations sent were attempts {[r.get('attempt') for r in mains]}, want 1 then 2 only")
    # Real receipts, read without the shim: the escalation and the retry are in scratch Main, the card is in the Coordinator, and the escalation is not.
    h.real("MR: the first Main escalation is not in the scratch Main thread (real read)", s.main_real, m3)
    h.real("MR: the Main retry is not in the scratch Main thread (real read)", s.main_real, m_retry)
    h.real("MR: the Coordinator card is not in the Coordinator thread (real read)", s.coord, m_card)
    h.absent("MR: the Main escalation is also in the Coordinator thread", s.coord, m3)
    h.done()


# ---- B1-wrong-thread ----

def wrong_thread(s):
    """wt-w1..w3: one marked send is rerouted to scratch Main. Its read-back is at the saved Coordinator, and the retry there is confirmed."""
    h = Home(s)
    c = h.check
    h.seed("item-wt-1", "wt1", 500)
    w1 = h.tick("wt-w1", 500, "wrong-thread item item-wt-1;")
    w2 = h.tick("wt-w2", 531)
    w3 = h.tick("wt-w3", 532)
    s1 = srow(w1, "plan-repeat")
    mw = s1.get("marker") if s1 else None
    c(s1 is not None and s1.get("destination") == s.coord, "W1: the notice was not saved against the Coordinator")
    c(any(e[0] == "wrong-thread" and len(e) > 3 and e[1] == "hit" and e[2] == s.coord and e[3] == s.main_real for e in events(w1)),
      "W1: no wrong-thread hit that routed the Coordinator send to Main")
    c(any(len(x) > 2 and x[1] == s.coord and x[2] == s.main_real for x in sends(w1)), "W1: the send log does not show the reroute")
    h.real("W1: the rerouted notice is not in scratch Main (real read)", s.main_real, mw)
    h.absent("W1: the rerouted notice is also in the Coordinator", s.coord, mw)
    c(st_at(w2, mw) == "readback-failed", f"W2: the rerouted notice was not readback-failed at its deadline ({st_at(w2, mw)})")
    rb = rws(w2, "watchdog-readback", outcome="readback-failed", marker=mw)
    c(len(rb) == 1 and rb[0].get("destination") == s.coord, "W2: the readback failure does not name the saved Coordinator")
    c(not rws(w2, "watchdog-readback", outcome="confirmed", marker=mw), "W2: the rerouted notice was confirmed")
    r2 = srow(w2, "plan-repeat", 2)
    c(r2 is not None and r2.get("destination") == s.coord, "W2: want one attempt-2 retry to the saved Coordinator")
    mwr = r2.get("marker") if r2 else None
    c(st_at(w3, mwr) == "confirmed", f"W3: the retry was not confirmed in the Coordinator ({st_at(w3, mwr)})")
    c(not w3.sent("plan-repeat"), "W3: a further send was made")
    h.done()


# ---- B1-retry ----

def retry_first(s):
    """rt-1..4: a first failure, then one retry that is confirmed."""
    h = Home(s)
    c = h.check
    h.seed("item-rt-1", "rt1", 540)
    rt1 = h.tick("rt-1", 540)
    rt2 = h.tick("rt-2", 550, f"drop-marker {s.coord} item item-rt-1;")
    rt3 = h.tick("rt-3", 571, f"drop-marker {s.coord} item item-rt-1;")
    rt4 = h.tick("rt-4", 572)
    s1 = srow(rt1, "plan-repeat")
    m1 = s1.get("marker") if s1 else None
    c(s1 is not None and s1.get("destination") == s.coord, "R1: want one notice for item-rt-1 to the Coordinator")
    c(st_at(rt2, m1) == "pending", f"R2: item-rt-1 notice not pending before 30 minutes ({st_at(rt2, m1)})")
    c(hit(rt2, "drop-marker"), "R2: no drop-marker hit")
    c(st_at(rt3, m1) == "readback-failed", f"R3: item-rt-1 notice not readback-failed at its deadline ({st_at(rt3, m1)})")
    c(len(rws(rt3, "watchdog-readback", outcome="readback-failed", kind="plan-repeat", marker=m1)) == 1,
      "R3: want one readback-failed row for item-rt-1")
    r3 = srow(rt3, "plan-repeat", 2)
    c(r3 is not None and r3.get("destination") == s.coord, "R3: want one attempt-2 retry to the Coordinator")
    c(not rt3.sent("plan-repeat", 1), "R3: a first-attempt notice was sent again")
    c(flagged(rt3, "item-rt-1"), "R3: the readback failure cleared item-rt-1")
    m1r = r3.get("marker") if r3 else None
    c(st_at(rt4, m1r) == "confirmed", f"R4: the retry was not confirmed in the Coordinator ({st_at(rt4, m1r)})")
    c(not rt4.sent("plan-repeat"), "R4: a send was made after the retry was confirmed")
    c(dropped(rt2) >= 1, "R2: the drop-marker removed no message")
    c(dropped(rt3) >= 1, "R3: the drop-marker removed no message")
    h.done()


def retry_second(s):
    """rt-5..8: a first failure, then a second failure with no third send."""
    h = Home(s)
    c = h.check
    h.seed("item-rt-2", "rt2", 580)
    rt5 = h.tick("rt-5", 580)
    s5, = rt5.sent("plan-repeat", 1)
    m2 = s5["marker"]
    c(bool(m2) and s5["destination"] == s.coord, "R5: want one notice for item-rt-2 to the Coordinator")
    rt6 = h.tick("rt-6", 611, f"drop-once {s.coord} {m2}")
    c(st_at(rt6, m2) == "readback-failed", f"R6: item-rt-2 notice not readback-failed at its deadline ({st_at(rt6, m2)})")
    r6, = rt6.sent("plan-repeat", 2)
    m2r = r6["marker"]
    c(bool(m2r) and m2r != m2 and r6["destination"] == s.coord, "R6: want one fresh retry at the Coordinator")
    rt7 = h.tick("rt-7", 642, f"drop-once {s.coord} {m2r}")
    rt8 = h.tick("rt-8", 643)
    for original, later in ((rt5, rt6), (rt6, rt7)):
        c(dropped(later) == 1, "expected exactly one hidden repeat marker per deadline")
        card, = original.sent("watchdog-alert", 1)
        c(st_at(later, card["marker"]) == "confirmed", "the independent card was not confirmed")
        c(num(later.scan, "cardReadbackFailures") == 0, "the fault also affected a card")
    c(st_at(rt7, m2r) == "readback-failed", f"R7: the retry was not readback-failed at its second deadline ({st_at(rt7, m2r)})")
    c(len(rws(rt7, "watchdog-readback", outcome="readback-failed", marker=m2r)) == 1, "R7: no readback-failed row for the second failure")
    c(not rt7.sent("plan-repeat"), "R7: a third send was made")
    c(num(rt7.scan, "readbackFailures") == 1, "R7: readbackFailures is not 1 on the second failure")
    c(flagged(rt7, "item-rt-2"), "R7: item-rt-2 was cleared by a failed receipt")
    c(not rt8.sent("plan-repeat"), "R8: a send was made on the following tick")
    c(st_at(rt8, m2r) == "readback-failed", f"R8: the closed retry was reopened ({st_at(rt8, m2r)})")
    c(flagged(rt8, "item-rt-2"), "R8: item-rt-2 is not still flagged")
    h.done()


GROUPS = {
    "b1-coord-send-read": (("B1-faults",), coord_send_read),
    "b1-coord-malformed": (("B1-faults",), coord_malformed),
    "b1-coord-pre-send-alias": (("B1-faults",), coord_pre_send_alias),
    "b1-card-receipt": (("B1-faults",), card_receipt),
    "b1-main-refused": (("B1-faults",), main_refused),
    "b1-thread-gone": (("B1-faults",), thread_gone),
    "b1-thread-state": (("B1-faults",), thread_state),
    "b1-main-escalation": (("B1-faults",), main_escalation),
    "b1-wrong-thread": (("B1-wrong-thread",), wrong_thread),
    "b1-retry-first": (("B1-retry",), retry_first),
    "b1-retry-second": (("B1-retry",), retry_second),
}
