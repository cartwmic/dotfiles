#!/usr/bin/env python3
"""Black-box and contract tests for the standalone `vouch` command (dot_local/bin/executable_vouch, F1.1, dotfiles#1140).

The spec is the agent kit's own `vouch` (same records file, commands and exit codes): the kit is run against the same files in both
directions and through its own store conformance suite. Those cases skip when the kit is not installed.

    python3 -m unittest discover -s tests/vouch -v
"""
from __future__ import annotations

import ast
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402
import inproc  # noqa: E402  (the CLI in this process after one real start)

REPO = Path(__file__).resolve().parents[2]
VOUCH = REPO / "dot_local/bin/executable_vouch"
PKG = REPO / "dot_local/share/vouch/vouch"
KIT = Path.home() / ".local/share/agent-kit/node_modules/@cartwmic/agent-kit/dist/vouch"
FAKE_CHECK = "sh -c 'exit 0'"
REVIEWERS = [dict(name="opus", model="claude-opus-5-5"), dict(name="neon", model="gemini-4-neon"), dict(name="astra", model="gpt-6.3-astra")]


RISK = dict(findings=[dict(kind="hidden-risk", section="1", detail="No undo", misleads="Thinks it can be undone")])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "state" / "vouch.jsonl"
        self.env = {**os.environ, "VOUCH_LOG": str(self.log), "HOME": str(self.tmp)}
        self.work = self.tmp / "work"
        self.work.mkdir()

    def vouch(self, *args, cwd=None):
        return inproc.run(VOUCH, *args, env=self.env, cwd=cwd or self.work, timeout=60, isolated=False)

    def write(self, name, text="a report\n"):
        path = self.work / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def records(self, directory=None):
        path = Path(directory or self.work) / ".vouch/records.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def submit(self, f, *more, writer="alice", reviewers=REVIEWERS):
        return json.loads(self.vouch("check", f, "--by", writer, "--reviewers", json.dumps(reviewers), "--json", *more).stdout)

    def reviewed(self, writer="writer"):
        f = self.write("r.md")
        self.assertEqual(self.judge(f, self.submit(f, writer=writer)).returncode, 0)
        return f

    def judge(self, f, receipt, drop=None, **changed):
        """Every reviewer in the receipt replies once with no findings, except what `changed` says under its name: fields of the reply,
        a `model` or `reader`, or its whole list of `tries`."""
        sent = {}
        for name, model in [(r["name"], r["model"]) for r in receipt["reviewers"] if r["name"] != drop] + [(n, "x") for n in changed if n == "extra"]:
            said = {**dict(file_sha256=receipt["sha256"], unread=[], findings=[]), **changed.get(name, {})}
            model, reader, tries = (said.pop(k, d) for k, d in (("model", model), ("reader", "thread-" + name), ("tries", None)))
            sent[name] = dict(model=model, tries=tries or [dict(reader=reader, reply=said)])
        return inproc.run(VOUCH, "judge", f, "--submission", receipt["submission"], input=json.dumps(sent),
                          env=self.env, cwd=self.work, isolated=False)

    def signed_off(self, f):
        return json.loads(self.vouch("verify", "--json", f).stdout)["sign_off"]

    def legacy_checks(self, name="r.md", checks=("recall", "precision", "facts")):
        f = self.write(name)
        self.assertEqual(self.vouch("add", f, "--by", "writer", "--level", "sign-off").returncode, 0)
        for check in checks:
            self.assertEqual(self.vouch("run", check, f, "--by", f"reader-{check}", "--", "true").returncode, 0)
        return f


sys.path.insert(0, str(PKG.parent))


class Mechanical(Base):
    def check(self, file, *sources, ok=False):
        args = ["check", file, "--json"]
        if sources:
            args += ["--sources", *sources]
        r = subprocess.run([VOUCH, *args], cwd=self.work, env=self.env, text=True, capture_output=True, timeout=2)
        self.assertEqual(r.returncode, 0 if ok else 1, r.stderr)
        return json.loads(r.stdout)

    def test_intent_review_at_merge(self):
        real = "workflow_clients/tier0-preflight.py"
        (self.work / "workflow_clients").mkdir()
        self.write(real, "check first\nnever merge on red\n")
        bad = 'scripts/tier0-preflight.py:1\n%s:3\n“merge on green” (%s:2)\n' % (real, real)
        doc = self.write("intent-review-at-merge.md", bad)
        errors = self.check(doc)["errors"]
        self.assertEqual([(e["line"], e["kind"]) for e in errors],
                         [(1, "missing-path"), (2, "line-bounds"), (3, "quote")])
        self.assertEqual(Path(doc).read_text(), bad)
        Path(doc).write_text(f'“never merge on red” ({real}:2)\n')
        self.assertEqual(self.check(doc, ok=True)["errors"], [])

    def test_ci_speed_findings(self):
        bad = """<table>
<tr><th>Job</th><th>Setup</th><th>Run</th><th>Total</th></tr>
<tr><td>CI</td><td>32 s</td><td>360.8 s</td><td>393 s</td></tr>
<tr><td>Local</td><td>10 s</td><td>63.8 s</td><td>73.8 s</td></tr>
<tr><th>Whole step</th><td>42 s</td><td>424.5 s</td><td>466.6 s</td></tr>
</table>
<p>32 + 360.8 = 393</p>"""
        doc = self.write("ci-speed-findings.html", bad)
        errors = self.check(doc)["errors"]
        self.assertTrue({(3, "row-sum"), (5, "column-sum"), (7, "arithmetic")} <=
                        {(e["line"], e["kind"]) for e in errors}, errors)
        Path(doc).write_text(bad.replace("393", "392.8").replace("424.5", "424.6"))
        self.check(doc, ok=True)

    def test_markdown_totals_and_breakdown(self):
        from vouch.vouch_check import arithmetic
        self.assertEqual(arithmetic("392.8 / 73.8 = 5.3 and 2 * 3 = 6"), [])
        self.assertEqual(len(arithmetic("392.8 / 73.8 = 5.2 and 7 - 2 = 3")), 2)
        bad = "| Job | A | B | Total |\n|---|---|---|---|\n|CI|1|2|4|\n|Local|1|1|2|\n|**Total**|2|4|5|\n55 missing (22 homelab, 27 dotfiles)"
        self.assertEqual({e["kind"] for e in arithmetic(bad)}, {"column-sum", "row-sum", "arithmetic"})
        self.assertEqual(arithmetic(bad.replace("2|4|5", "2|3|5").replace("1|2|4", "1|2|3").replace("55", "49")), [])

    def test_intent_22a(self):
        a, b = self.write("ask.md", "tasks end at 16:00Z"), self.write("PLAN-2.2.md", "Only the owner approves renewal")
        doc = self.write("intent-2.2a.md", 'ask.md:1 "tasks end at 16:00Z"\n')
        self.assertEqual(self.check(doc, a, b)["errors"][0]["kind"], "source-omitted")
        with open(doc, "a") as f:
            f.write("## Excluded\nPLAN-2.2.md — renewal requires separate owner approval\n")
        first = self.check(doc, a, b, ok=True)
        Path(b).write_text("No renewal allowed")
        self.assertNotEqual(first["sources"], self.check(doc, a, b, ok=True)["sources"])

    def test_quote_and_citation_locations(self):
        from vouch.vouch_check import inspect_document, references
        text = 'Live state read at: 2030-01-01T12:00:00Z\nStrict "Case" (a.md:1-2)\n'
        self.assertEqual(references(text), {"a.md"})
        result = inspect_document(text.encode(), ["/a.md"], {"a.md": "/a.md"}, {"/a.md": "case\nexample"}, "/")
        self.assertEqual([(e["line"], e["column"], e["kind"]) for e in result["errors"]], [(2, 9, "quote")])

    def test_ports_ids_and_code_are_not_citations_but_declared_names_are(self):
        text = """localhost:8080 ssh omarchy:22 exit:0 mcp:73124055-1da6-47da-9589-ff7a241ee7fa
See `demo.py:12` and ``"quoted" test.md:8``
```json
{"path": "scripts/demo.py:123", "answer": "2 + 3 = 6"}
```
~~~sh
echo "example" > ./missing:12
~~~
README:2
"""
        source = self.write("README", "one\n")
        doc = self.write("report.md", text)
        errors = self.check(doc, source)["errors"]
        self.assertEqual([(e["line"], e["kind"]) for e in errors], [(9, "line-bounds")])
        Path(doc).write_text(text.replace("README:2", "README:1"))
        self.check(doc, source, ok=True)

    def test_backtick_spans_cannot_hide_later_findings(self):
        doc = self.write("report.md", '```example```\n"invented quote"\n2 + 3 * 4 = 12\nmissing.md:1\n')
        self.assertEqual([(e["line"], e["kind"]) for e in self.check(doc)["errors"]],
                         [(2, "quote"), (3, "arithmetic"), (4, "missing-path")])
        Path(doc).write_text('  ````missing.md:1```` and 2 + 3 * 4 = 14\n')
        self.check(doc, ok=True)

    def test_ipv4_port_is_a_citation_only_for_a_declared_file(self):
        doc = self.write("report.md", "Connect to 127.0.0.1:8080\n")
        self.check(doc, ok=True)
        source = self.write("127.0.0.1", "one line\n")
        self.assertEqual([e["kind"] for e in self.check(doc, source)["errors"]], ["line-bounds"])

    def test_unsubstantiated_quotes_fail_even_without_a_same_line_citation(self):
        source = self.write("input.md", "actual quote")
        doc = self.write("report.md", 'input.md:1\n“invented quote”')
        for inputs in ([], [source]):
            self.assertEqual([(e["line"], e["kind"]) for e in self.check(doc, *inputs)["errors"]], [(2, "quote")])
        Path(doc).write_text('"invented quote"')
        self.assertEqual(self.check(doc)["errors"][0]["kind"], "quote")
        Path(doc).write_text('input.md:1\n“actual quote”')
        self.check(doc, ok=True)

    def test_equations_use_all_terms_and_operator_precedence(self):
        from vouch.vouch_check import arithmetic
        self.assertEqual(arithmetic("2 + 3 * 4 = 14\n10 - 2 - 3 = 5\n10 - 2 + 3 = 11\n8 ÷ 2 × 3 = 12"), [])
        errors = arithmetic("2 + 3 * 4 = 12\n10 - 2 + 3 = 5\n2 + 1 / 0 = 3")
        self.assertEqual([(e["line"], e["column"]) for e in errors], [(1, 13), (2, 14), (3, 9)])
        self.assertIn("Expected 14", errors[0]["detail"])

    def test_part_sums_require_a_total_or_matching_units(self):
        from vouch.vouch_check import arithmetic
        self.assertEqual(arithmetic("PR 2049 (12 files, 4 tests)\nWave 2 (3 tracks, 2 PRs)"), [])
        errors = arithmetic("Total: 9 (3 files, 4 tests)\n8 tests (2 tests, 3 tests)\n"
                            "Of the 108 misses, 55 have no entry in this machine's logs (22 homelab, 27 dotfiles)")
        self.assertEqual([e["line"] for e in errors], [1, 2, 3])

    def test_html_styles_and_attributes_are_not_citations(self):
        (self.work / "out").mkdir()
        self.write("out/run.md", "first run")
        report = '<style>\np {font-weight:600; margin:0}\n</style>\n<p style="width:50%">run.md:1 "first run"</p>'
        doc = self.write("out/report.html", report)
        self.check(doc, "out/run.md", ok=True)
        Path(doc).write_text(report.replace("run.md:1", "run.md:2"))
        self.assertEqual([(e["line"], e["kind"]) for e in self.check(doc, "out/run.md")["errors"]],
                         [(4, "line-bounds")])

    def test_a_section_found_misleading_is_not_reused(self):
        text = lambda third: self.write("r.md", f"# One\nx\n# Two\ny\n# Three\n{third}\n")
        risk = lambda section: dict(findings=[dict(kind="hidden-risk", section=section, detail="No undo", misleads="Thinks it can be undone")])
        clumsy = dict(findings=[dict(kind="note", section="1", detail="Clumsy")])
        for n, (more, reviewers, found, cached) in enumerate((
                (("--scope", "other"), REVIEWERS, "3", []), ((), REVIEWERS[:2], "3", []), ((), REVIEWERS, "3", ["1"]), ((), REVIEWERS, "global", []))):
            f = text(f"first {n}")
            self.assertEqual(self.judge(f, self.submit(f), neon=risk(found), opus=clumsy).returncode, 0)
            self.assertEqual(self.submit(text(f"second {n}"), *more, reviewers=reviewers)["cached"], cached, (more, found))

    def test_only_sections_nobody_found_misleading_are_reused(self):
        from vouch.vouch_check import cached_sections
        previous = dict(scope="A", sources={"file": "old"}, sections={"1": "same", "2": "changed", "3": "same"})
        judged = {"precision": {"cleared": ["1", "2"]}, "recall": {"cleared": ["1", "2", "3"]}}
        current = dict(previous, sections={"1": "same", "2": "new", "3": "same"})
        self.assertEqual(cached_sections(current, previous, judged), ["1"])
        for receipt, before, records in ((dict(current, scope="B"), previous, judged), (dict(current, sources={"file": "new"}), previous, judged),
                                         (current, None, judged), (current, previous, {"recall": judged["recall"]})):
            self.assertEqual(cached_sections(receipt, before, records), [])

    def test_replies_become_one_record_per_question(self):
        from vouch.vouch_check import judge_replies
        receipt = dict(sha256="fp", submission="sub", reviewers=REVIEWERS, sections={"1": "a", "3": "b"})
        def sent(*findings, tries=None, **neon):
            said = {r["name"]: dict(model=r["model"], tries=[dict(reader="Thread-" + r["name"], reply=dict(file_sha256="fp", unread=[], findings=[]))])
                    for r in REVIEWERS}
            said["neon"]["tries"][0]["reply"]["findings"] = list(findings)
            said["neon"].update(neon, **({} if tries is None else dict(tries=tries)))
            return said
        def judged(replies):
            rows = judge_replies(receipt, replies, ["alice"])
            self.assertEqual([r["check"] for r in rows], ["precision", "recall"])
            for key in ("findings", "incomplete", "retried", "readers"):
                self.assertEqual(rows[0][key], rows[1][key])
            return [r["passed"] for r in rows], [r["cleared"] for r in rows], rows[0]
        note = dict(kind="note", section="1", detail="Clumsy")
        false = dict(kind="false-claim", section="3", detail="It costs 9", misleads="Thinks it costs 5")
        risk = dict(kind="hidden-risk", section="global", detail="No undo", misleads="Thinks it can be undone")
        both = ["1", "3"]
        for findings, passed, cleared in (([], [True, True], [both, both]), ([note], [True, True], [both, both]), ([dict(note, section="9")], [True, True], [both, both]),
                                          ([note, false], [False, True], [["1"], both]), ([risk], [True, False], [both, []]),
                                          ([dict(risk, section="9")], [True, False], [both, []])):
            row = judged(sent(*findings))
            self.assertEqual(row[:2], (passed, cleared))
            self.assertEqual([row[2][k] for k in ("findings", "incomplete", "retried")], [[dict(f, reviewer="neon") for f in findings], [], []])
        good, cut = sent()["neon"]["tries"][0], dict(reader="t1", failed="cut short", refused=False)
        lost = dict(reviewer="neon", thread="t1", reason="cut short")
        for tries, passed, incomplete, retried in (
                ([cut, good], True, [], [lost]), ([cut, dict(cut, reader="t2")], False, [dict(lost, thread="t2")], [lost]),
                ([dict(cut, reader="", failed="")], False, [dict(lost, thread="", reason="it gave no reason")], [])):
            row = judged(sent(tries=tries))
            self.assertEqual((row[0], row[2]["findings"], row[2]["incomplete"], row[2]["retried"]), ([passed] * 2, [], incomplete, retried))
            self.assertEqual(row[1], [both, both] if passed else [[], []], "an incomplete review clears nothing")
        for part in (dict(unread=["a.md"]), dict(file_sha256="old")):
            row = judged(sent(tries=[dict(good, reply=dict(good["reply"], findings=[note, risk], **part))]))
            self.assertEqual((row[0], len(row[2]["findings"]), [i["reviewer"] for i in row[2]["incomplete"]]), ([False] * 2, 2, ["neon"]), "what it found is kept")
        for last, kept in ((dict(good, reply=dict(note, more="No undo")), "No undo"), (dict(cut, refused=True), "thread t1")):
            row = judged(sent(tries=[last]))
            self.assertEqual((row[:2], row[2]["incomplete"]), (([False] * 2, [[], []]), []), "a reply nobody can read fails both")
            self.assertEqual([(f["kind"], f["reviewer"], kept in f["detail"]) for f in row[2]["findings"]], [("unreadable-reply", "neon", True)])
        missing = sent()
        del missing["opus"]
        for bad in (missing, [], sent(model="other"), *(sent(tries=[dict(good, reader=who)]) for who in ("Alice", "thread-OPUS", " ")),
                    *(sent(tries=t) for t in ([], [good, good], [good, cut], [dict(cut, refused=True), dict(good, reader="t2")]))):
            with self.assertRaises(ValueError, msg=bad):
                judge_replies(receipt, bad, ["alice"])

    def test_a_reply_is_read_only_in_its_exact_form(self):
        from vouch.vouch_check import shape_fault, unfinished
        note = dict(kind="note", section="1", detail="Clumsy")
        risk = dict(kind="hidden-risk", section="global", detail="No undo", misleads="Thinks it can be undone")
        good = dict(file_sha256="fp", unread=[], findings=[note, risk, dict(risk, kind="false-claim")])
        partial = [dict(good, file_sha256="old"), dict(good, unread=["a.md"])]
        self.assertEqual([shape_fault(r) for r in (good, dict(good, findings=[]), *partial)], [""] * 4)
        self.assertEqual([bool(unfinished(dict(sha256="fp"), r)) for r in (good, *partial)], [False, True, True])
        drop = lambda d, key: {k: v for k, v in d.items() if k != key}
        for bad in (None, "", json.dumps(good), [good], {}, *(drop(good, k) for k in good), dict(good, risks=[risk]),
                    *(dict(good, unread=u) for u in ("nothing", None, [1])), *(dict(good, findings=f) for f in (risk, None, "[]", {})),
                    *(dict(good, findings=[note, f]) for f in (
                        None, "No undo", {}, [risk], drop(risk, "misleads"), drop(note, "kind"), drop(note, "section"), dict(note, kind="style"), dict(note, kind="Note"),
                        dict(note, kind=["note"]), dict(note, misleads="x"), dict(note, more=risk), dict(risk, misleads=" "), dict(risk, detail=""), dict(note, section=1)))):
            self.assertNotEqual(shape_fault(bad), "", bad)

class AddRunVerify(Base):
    def test_only_a_misleading_page_fails(self):
        note = dict(kind="note", section="1", detail="Clumsy sentence")
        false = dict(kind="false-claim", section="1", detail="It costs 9, not 5", misleads="Thinks it costs 5")
        risk = dict(kind="hidden-risk", section="global", detail="No undo", misleads="Thinks it can be undone")
        for finding, failed in ((note, []), (false, ["precision"]), (risk, ["recall"])):
            f = self.write("r.md", finding["kind"])
            self.assertEqual(self.judge(f, self.submit(f), astra=dict(findings=[finding])).returncode, 0)
            verdict = json.loads(self.vouch("verify", "--json", f).stdout)
            self.assertEqual((verdict["sign_off"], verdict["failed"], verdict["lacking"]), (not failed, failed, []))
            for row in self.records()[-2:]:
                self.assertEqual(row["findings"], [dict(finding, reviewer="astra")])
                self.assertEqual(row["readers"], [dict(r, thread="thread-" + r["name"]) for r in REVIEWERS])

    def test_every_reviewer_must_reply_from_its_own_thread(self):
        f = self.write("r.md")
        receipt = self.submit(f)
        for sent, changed in ((dict(receipt, submission="unknown"), {}), (receipt, dict(drop="neon")), (receipt, dict(extra=dict(reader="thread-x"))),
                              (receipt, dict(neon=dict(reader="ALICE"))), (receipt, dict(neon=dict(reader="Thread-Opus"))),
                              (receipt, dict(neon=dict(reader=" "))), (receipt, dict(neon=dict(model="gpt-6.3-astra")))):
            self.assertEqual(self.judge(f, sent, **changed).returncode, 1, changed)
        self.assertFalse(self.signed_off(f))
        self.assertEqual(self.judge(f, receipt).returncode, 0)
        self.assertTrue(self.signed_off(f))
        self.assertEqual(self.judge(f, receipt).returncode, 1, "a submission is judged once")

    def resubmit(self, f, *more):
        """Submit again and return the kinds of the errors that stop it."""
        before = len(self.records())
        receipt = self.submit(f, *more)
        self.assertEqual("submission" in receipt, not receipt["errors"])
        if receipt["errors"]:
            self.assertEqual(len(self.records()), before, "a refused submission leaves the records alone")
        return [e["kind"] for e in receipt["errors"]]

    def test_a_finding_holds_until_the_text_or_its_evidence_changes(self):
        text, facts = "It costs 5 (facts.md:1).\n", "Costs 5.\n"
        self.write("facts.md", facts)
        f = self.write("r.md", text)
        early, late = self.submit(f), self.submit(f)
        self.assertEqual(self.judge(f, late).returncode, 0)
        self.assertTrue(self.signed_off(f))
        self.assertEqual(json.loads(self.judge(f, early, neon=RISK).stdout)["findings"], [dict(RISK["findings"][0], reviewer="neon")])
        self.assertFalse(self.signed_off(f), "a clean review next to it does not overrule it")
        refused = self.submit(f)["errors"]
        self.assertEqual([(e["kind"], "neon" in e["detail"], "No undo" in e["detail"]) for e in refused], [("already-failed", True, True)])
        self.assertEqual(self.resubmit(f), ["already-failed"])
        self.assertEqual(self.resubmit(self.write("copy.md", text)), ["already-failed"], "the same text under another name")
        (self.work / "elsewhere").mkdir()
        self.write("elsewhere/facts.md", facts)
        self.assertEqual(self.resubmit(f, "--root", str(self.work / "elsewhere")), ["already-failed"], "the same evidence in another folder")
        self.write("facts.md", facts + "There is no undo.\n")
        self.assertEqual(self.judge(f, self.submit(f)).returncode, 0)
        self.assertTrue(self.signed_off(f), "other evidence")
        self.write("facts.md", facts)
        self.assertEqual(self.resubmit(f), ["already-failed"], "the old evidence again")
        self.write("r.md", "There is no undo\n")
        self.assertEqual(self.judge(f, self.submit(f)).returncode, 0)
        self.assertTrue(self.signed_off(f), "other text")
        self.write("r.md", text)
        self.assertEqual(self.resubmit(f), ["already-failed"], "the old text again")

    def test_which_findings_stand_and_who_may_sign(self):
        from types import SimpleNamespace
        from vouch.vouch_actions import signed_records
        from vouch.vouch_rules import fingerprint, misleading, standing
        kinds = {"precision": "false-claim", "recall": "hidden-risk"}
        for check in kinds:
            for kind in ("note", "unreadable-reply", *kinds.values()):
                found = dict(kind=kind)
                self.assertEqual(misleading(dict(check=check, findings=[found])), [found] if kind == kinds[check] else [], (check, kind))
        self.assertEqual(misleading(dict(check="recall")), [], "a record from before findings had kinds")
        text, facts = b"text", b"facts"
        def review(name, *found, fp=fingerprint(text), sources=None, file="r.md"):
            sources = {"a/facts.md": fingerprint(facts)} if sources is None else sources
            return [dict(t="check", kind="mechanical", check="mechanical", passed=True, file=file, submission=name, fp=fp, sources=sources),
                    *(dict(t="check", kind="judgment", check=c, passed=not found, submission=name, findings=[dict(kind=k) for k in found]) for c in kinds)]
        clean = review("clean")
        for before, stands in ((review("x"), False), (review("x", "note"), False), (review("x", "unreadable-reply"), False), (review("x", "hidden-risk"), True),
                               (review("x", "false-claim"), True), (review("x", "unreadable-reply", "hidden-risk"), True), (review("x", "hidden-risk", fp="other"), False),
                               (review("x", "hidden-risk", sources={"a/facts.md": "other"}), False), (review("x", "hidden-risk", sources={}), False),
                               (review("x", "hidden-risk", sources={"b/facts.md": fingerprint(facts)}), True),
                               (review("x", "hidden-risk", sources={"a/facts.md": fingerprint(facts), "a/../a/facts.md": fingerprint(facts)}), True), (review("x", "hidden-risk", file="copy.md"), True)):
            records = [*before, *clean]
            held = standing(records, fingerprint(text), {"a/facts.md": fingerprint(facts)})
            self.assertEqual([r["submission"] for r in held], ["x"] * stands, before)
            for now, passes in ((facts, not stands), (b"changed", False)):
                ports = SimpleNamespace(files=SimpleNamespace(read=lambda path: text if path == "r.md" else now))
                latest = {r["check"]: r["passed"] for r in signed_records(ports, "r.md", records, fingerprint(text))}
                self.assertEqual(all(latest.get(c) for c in ("mechanical", *kinds)), passes, (before, now))

    def test_a_reply_nobody_can_read_blocks_until_the_page_is_read_again(self):
        f = self.write("r.md")
        judged = json.loads(self.judge(f, self.submit(f), neon=dict(findings="No undo")).stdout)
        self.assertEqual((judged["round"], [x["kind"] for x in judged["findings"]], judged["incomplete"]), (1, ["unreadable-reply"], []))
        self.assertIn("No undo", judged["findings"][0]["detail"])
        self.assertEqual(json.loads(self.vouch("verify", "--json", f).stdout)["failed"], ["recall", "precision"])
        again = self.submit(f)
        self.assertEqual((again["errors"], again["cached"]), ([], []), "the same text goes to every reviewer again, in full")
        self.assertFalse(self.signed_off(f), "asking again clears nothing by itself")
        self.assertEqual(json.loads(self.judge(f, again).stdout)["round"], 2)
        self.assertTrue(self.signed_off(f), "a readable review without a finding clears it")

    def test_reading_again_never_removes_a_finding(self):
        unreadable = dict(findings="No undo")
        for text, reviews in (("found next to it\n", [dict(neon=unreadable, opus=RISK)]), ("found the second time\n", [dict(neon=unreadable), dict(neon=unreadable), dict(neon=RISK)])):
            f = self.write("r.md", text)
            for said in reviews:
                self.assertEqual(self.judge(f, self.submit(f), **said).returncode, 0)
                self.assertFalse(self.signed_off(f))
            refused = self.submit(f)["errors"]
            self.assertEqual([(e["kind"], "hidden-risk" in e["detail"]) for e in refused], [("already-failed", True)], "only the finding is named")

    def test_an_incomplete_review_never_signs_and_keeps_what_it_found(self):
        f = self.write("r.md")
        judged = json.loads(self.judge(f, self.submit(f), neon=dict(unread=["facts.md"])).stdout)
        self.assertEqual((judged["round"], judged["findings"], len(judged["incomplete"])), (0, [], 1))
        self.assertIn("facts.md", judged["incomplete"][0]["reason"])
        self.assertFalse(self.signed_off(f))
        self.assertEqual(self.resubmit(f), [], "nobody found anything, so the same text may go again")
        judged = json.loads(self.judge(f, self.submit(f), neon=dict(RISK, unread=["facts.md"])).stdout)
        self.assertEqual((judged["round"], len(judged["findings"])), (1, 1))
        self.assertEqual(self.resubmit(f), ["already-failed"])

    def test_a_finding_is_kept_when_the_page_changed_during_the_review(self):
        for found, errors, rounds, change in (({}, [], 0, "changed\n"), ({}, [], 0, None), (RISK, ["already-failed"], 1, None), (RISK, ["already-failed"], 1, "changed\n")):
            if errors:
                (self.work / ".vouch/records.jsonl").unlink()
            f = self.write("r.md")
            receipt = self.submit(f)
            if change is None:
                Path(f).unlink()
            else:
                self.write("r.md", change)
            judged = self.judge(f, receipt, neon=found)
            self.assertEqual((judged.returncode, json.loads(judged.stdout)["round"]), (1, rounds))
            self.assertIn("changed during review", judged.stderr)
            self.write("r.md")
            self.assertFalse(self.signed_off(f), "it cannot sign the page off")
            self.assertEqual(self.resubmit(f), errors)

    def test_only_a_review_every_reviewer_finished_may_be_waived(self):
        from vouch.vouch_actions import unfinished
        names = ["opus", "neon"]
        def submitted(name, *judged, passed=True, **more):
            yield dict(t="check", kind="mechanical", check="mechanical", passed=passed, file="r.md", submission=name, fp="fp", sources={}, reviewers=[dict(name=n) for n in names])
            yield from (dict(more, t="check", kind="judgment", check=c, passed=False, submission=name) for c in judged)
        both, late, found = ("precision", "recall"), [dict(reviewer="neon")], [dict(kind="false-claim", reviewer="opus")]
        for records, waiting in ((submitted("a", passed=False), names), (submitted("a"), names), (submitted("a", "precision"), names), (submitted("a", *both), []),
                                 (submitted("a", *both, findings=found), []), (submitted("a", *both, incomplete=late), ["neon"]),
                                 (submitted("a", *both, incomplete=late, findings=found), ["neon"]),
                                 (submitted("a", *both, findings=[*found, dict(kind="unreadable-reply", reviewer="neon")]), ["neon"]),
                                 ([*submitted("a", *both, findings=found), *submitted("b")], names), ([*submitted("a"), *submitted("b", *both)], [])):
            records = list(records)
            self.assertEqual(unfinished(records, "r.md"), waiting, records)
            self.assertEqual(unfinished(records, "other.md"), ["every reviewer"])
        self.assertIn("changed during the review", *unfinished([*submitted("a", *both, incomplete=[dict(reviewer="")])], "r.md"))

    def test_a_refused_waiver_names_who_has_not_finished_and_what_to_do(self):
        f = self.write("r.md")
        waive = ("waive", f, "--by", "owner", "--decision", "1", "--reason", "known")
        for said in (dict(neon=dict(unread=["facts.md"])), dict(neon=dict(unread=["facts.md"]), opus=RISK)):
            self.judge(f, self.submit(f), **said)
            before, refused = self.records(), self.vouch(*waive)
            self.assertEqual((refused.returncode, self.records()), (1, before))
            for says in ("evidence: neon. Send the page through the check again", "vouch check"):
                self.assertIn(says, refused.stderr)
        self.write("r.md", "There is an undo\n")
        self.judge(f, self.submit(f), opus=RISK)
        self.assertNotIn("not finished", self.vouch(*waive).stderr, "now only the owner's answer is missing")

    def waiving(self, f, meanwhile):
        """The waiver and the sign-off check of f in this process; `meanwhile` runs while the owner's answer is read."""
        from types import SimpleNamespace
        from vouch import vouch_actions as u
        from vouch.vouch_disk import FileStore
        from vouch.vouch_rules import fingerprint
        answer = u.AskRow(id="1", state="answered", answered_at="now", answered_by="michael", answer="waive " + fingerprint(b"a report\n"))
        ports = SimpleNamespace(store=FileStore(str(self.work)), files=SimpleNamespace(read=lambda path: Path(path).read_bytes()), clock=SimpleNamespace(now=lambda: "now"),
                                ledger=SimpleNamespace(ask=lambda decision: meanwhile() or answer))
        return lambda: u.waive_file(ports, f, "owner", "1", "known"), lambda: u.verify_file(ports, f)

    def test_a_finding_saved_while_the_waiver_is_made_refuses_it(self):
        from vouch.vouch_rules import WaiveRefused
        f, late = self.write("r.md"), []
        slow, latest = self.submit(f), self.submit(f)
        self.judge(f, latest, neon=RISK)
        waive, verify = self.waiving(f, lambda: late and self.judge(f, late.pop(), opus=RISK) and None)
        late.append(slow)
        with self.assertRaisesRegex(WaiveRefused, "recorded about this page while"):
            waive()
        self.assertEqual(verify().state, "failed")
        waive()
        self.assertEqual(verify().state, "waived", "saved before the waiver, the finding is covered by it")

    def test_a_finding_saved_after_the_waiver_is_not_covered_by_it(self):
        f = self.write("r.md")
        early, slow, latest = self.submit(f), self.submit(f), self.submit(f)
        waive, verify = self.waiving(f, lambda: None)
        self.judge(f, latest, neon=RISK)
        self.judge(f, early, opus=RISK)
        waive()
        self.assertEqual(verify().state, "waived", "saved before the waiver, both findings are covered by it")
        self.judge(f, slow, astra=RISK)
        self.assertEqual((verify().state, verify().waive_fault), ("failed", "new-finding"))
        waive()
        self.assertEqual(verify().state, "waived", "the owner answered again")

    def test_the_reviewer_list_is_whole_and_names_each_once(self):
        from vouch.vouch_check import reviewer_list
        from vouch.vouch_rules import Usage
        self.assertEqual(reviewer_list(json.dumps([dict(REVIEWERS[0], seat="x"), REVIEWERS[1]])), REVIEWERS[:2])
        a = dict(name="a", model="one")
        for bad in ("x", "3", "null", "{}", "[]", '["a"]', *(json.dumps(r) for r in (
                [dict(name="a")], [dict(model="one")], [dict(a, model=" ")], [dict(a, name=" ")], [dict(a, name=1)], [dict(a, model=None)], [a, a], [a, dict(a, name=" a ")]))):
            with self.assertRaises(Usage, msg=bad):
                reviewer_list(bad)

    def test_a_submission_names_its_writer_and_reviewers(self):
        f = self.write("r.md")
        for args in (["--by", "alice"], ["--reviewers", json.dumps(REVIEWERS)],
                     *(["--by", "alice", "--reviewers", bad] for bad in
                       ("[]", "x", "{}", '["opus"]', '[{"name":"a"}]', '[{"name":"a","model":" "}]',
                        json.dumps(REVIEWERS + REVIEWERS[:1])))):
            self.assertEqual(self.vouch("check", f, *args).returncode, 2, args)
        self.assertFalse((self.work / ".vouch/records.jsonl").exists())
        self.assertEqual(self.submit(f, writer="opus")["reviewers"], REVIEWERS, "a reviewer's seat may have written the page")

    def test_rounds_count_recorded_reviews_since_the_last_sign_off(self):
        rounds = []
        for i, changed in enumerate((dict(neon=RISK), dict(neon=RISK), {}, dict(neon=RISK), {})):
            f = self.write("r.md", f"text {i}\n")
            self.submit(f)  # a submission nobody judged is not a round
            rounds.append(json.loads(self.judge(f, self.submit(f), **changed).stdout)["round"])
        self.assertEqual(rounds, [1, 2, 3, 1, 2])
        other = self.write("other.md")
        self.assertEqual(json.loads(self.judge(other, self.submit(other)).stdout), {"round": 1, "findings": [], "incomplete": [], "retried": []})

    def test_the_next_round_follows_the_last_saved_number(self):
        from vouch.vouch_actions import next_round
        sent = [dict(kind="mechanical", file=file, submission=name) for file, name in (("r.md", "a"), ("r.md", "b"), ("other.md", "c"))]
        saved = lambda name, n, signed=False: dict(t="check", kind="judgment", submission=name, round=n, signed=signed)
        old, waived = dict(t="check", kind="judgment", submission="a"), dict(t="waive", submission="a")
        for records, number in (((), 1), ((old, old), 1), ((saved("a", 1),), 2), ((saved("b", 2), saved("a", 3)), 4), ((saved("a", 3, True),), 1), ((saved("a", 3), waived), 1),
                                ((waived, saved("b", 1)), 2), ((saved("a", 1), saved("c", 7)), 2), ((saved("a", 1), dict(waived, submission="c")), 2), ((saved("a", 1), old), 2)):
            self.assertEqual(next_round([*sent, *records], "r.md"), number, records)

    def rounds(self, f, *reviews):
        """The numbers these reviews get, saved in this order. A str is a new text, submitted once and found clean."""
        out = []
        for review in reviews:
            if isinstance(review, str):
                self.write(Path(f).name, review)
                review = (self.submit(f), {})
            out.append(json.loads(self.judge(f, review[0], **review[1]).stdout)["round"])
        return out

    def test_overlapping_reviews_are_numbered_in_the_order_they_finish(self):
        found = dict(neon=RISK)
        for i, (order, numbers) in enumerate((
                (((1, {}), (2, found), (0, {})), [1, 1, 2, 3]),  # the page signs off, then a finding and a late clean review
                (((0, {}), (1, {}), (2, {})), [1, 2, 3, 1]), (((2, {}), (1, {}), (0, {})), [1, 1, 1, 1]),
                (((0, found), (2, {})), [1, 2, 3]), (((2, {}), (0, found)), [1, 1, 2]))):
            f = self.write(f"r{i}.md", f"text {i}\n")
            sent = [self.submit(f) for _ in range(3)] if i else [self.submit(f), self.submit(f)]
            if not i:  # the second one finishes before the third is submitted
                first = self.rounds(f, (sent[1], {}))
                self.assertEqual([*first, *self.rounds(f, (self.submit(f), found), (sent[0], {}), "edited\n")], numbers)
                continue
            self.assertEqual(self.rounds(f, *((sent[n], said) for n, said in order), f"edited {i}\n"), numbers, order)

    def test_two_reviews_saved_at_the_same_moment_both_count(self):
        f, facts, records = self.write("r.md", "It costs 5 (facts.md:1).\n"), self.write("facts.md", "Costs 5.\n"), self.work / ".vouch/records.jsonl"
        sent = [self.submit(f, "--sources", facts) for _ in range(2)]
        self.assertEqual([r["errors"] for r in sent], [[], []])
        def judge(receipt):
            replies = self.write("replies.json", json.dumps({r["name"]: dict(model=r["model"], tries=[dict(
                reader=r["name"], reply=dict(RISK, file_sha256=receipt["sha256"], unread=[]))]) for r in REVIEWERS}))
            with open(replies) as said:
                review = subprocess.Popen([VOUCH, "judge", f, "--submission", receipt["submission"]], env=self.env, stdin=said, stdout=subprocess.PIPE, text=True)
            self.addCleanup(review.kill)
            return review
        real = os.rename(facts, facts + ".real") or facts + ".real"
        os.mkfifo(facts)
        first = judge(sent[0])
        # A review that dies before it reads its evidence must fail this test, not leave it waiting.
        threading.Thread(target=lambda: first.wait() and os.close(os.open(facts, os.O_RDONLY | os.O_NONBLOCK)), daemon=True).start()
        with open(facts, "w") as pipe:  # opens when the first review reads its evidence: it knows the last number and has not saved its own
            pipe.write("Costs 5.\n")
            os.replace(real, facts)
            with open(records, "ab") as other, self.assertRaises(BlockingIOError, msg="another review could take the same number now"):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            second = judge(sent[1])
        self.assertEqual([json.loads(review.communicate(timeout=60)[0])["round"] for review in (first, second)], [1, 2])
        self.assertEqual(sorted(r["submission"] for r in self.records() if r.get("kind") == "judgment"), sorted(2 * [r["submission"] for r in sent]), "no record is lost")

    def test_reviews_saved_before_rounds_were_stored_count_as_nothing(self):
        f = self.write("r.md")
        self.assertEqual(self.rounds(f, (self.submit(f), dict(neon=dict(findings="?"))), (self.submit(f), dict(neon=RISK))), [1, 2])
        path = self.work / ".vouch/records.jsonl"
        path.write_text("".join(json.dumps({k: v for k, v in r.items() if k not in ("round", "signed")}) + "\n" for r in self.records()))
        self.assertEqual(self.rounds(f, "edited\n"), [1])

    def test_a_save_that_is_cut_off_keeps_the_finding_or_nothing(self):
        for kind in ("hidden-risk", "false-claim"):
            f = self.write(f"{kind}.md", kind)
            self.assertEqual(self.judge(f, self.submit(f), neon=dict(findings=[dict(RISK["findings"][0], kind=kind)])).returncode, 0)
            path = self.work / ".vouch/records.jsonl"
            path.write_text("".join(path.read_text().splitlines(True)[:-1]) + '{"t":"che')
            self.assertEqual([e["kind"] for e in self.submit(f)["errors"]], ["already-failed"], kind)
        f = self.write("both.md")
        both = [dict(RISK["findings"][0], kind=kind, detail=kind) for kind in ("hidden-risk", "false-claim")]
        self.judge(f, self.submit(f), neon=dict(findings=both))
        path.write_text("".join(path.read_text().splitlines(True)[:-1]))
        shown = " ".join(e["detail"] for e in self.submit(f)["errors"])
        self.assertTrue("hidden-risk" in shown and "false-claim" in shown, "one saved record is enough to show both findings")

    def test_a_review_cut_off_between_its_two_records_is_not_a_round(self):
        f = self.write("r.md")
        self.assertEqual(json.loads(self.judge(f, self.submit(f), neon=RISK).stdout)["round"], 1)
        self.write("r.md", "There is no undo\n")
        self.assertEqual(self.judge(f, self.submit(f)).returncode, 0)
        path = self.work / ".vouch/records.jsonl"
        path.write_text("".join(path.read_text().splitlines(True)[:-1]))
        self.assertFalse(self.signed_off(f))
        self.assertEqual(json.loads(self.judge(f, self.submit(f)).stdout)["round"], 2)

    def test_a_page_signed_by_two_readers_before_this_release_stays_signed(self):
        old = Path(__file__).parent / "fixtures/two-reader-records.jsonl"
        f, source = self.write("old.md", "# Costs\nSee facts.md:1\n"), self.write("facts.md", "Costs 5.\n")
        (self.work / ".vouch").mkdir()
        (self.work / ".vouch/records.jsonl").write_text(old.read_text().replace("@DIR@", str(self.work)))
        self.assertTrue(self.signed_off(f))
        receipt = self.submit(f, "--sources", source)
        self.assertEqual(receipt["cached"], [])
        self.assertEqual(json.loads(self.judge(f, receipt).stdout)["round"], 1)
        self.assertTrue(self.signed_off(f))

    def test_exit_zero_commands_cannot_create_sign_off(self):
        f = self.legacy_checks(checks=("recall", "precision"))
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Not passed (level sign-off)", r.stderr)
        self.assertIn("mechanical", r.stderr)
        self.assertIn("Next: vouch check", r.stderr)
        self.assertEqual(self.vouch("run", "facts", f, "--by", "r3", "--", "true").returncode, 0)
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.vouch("run", "mechanical", f, "--", "true").returncode, 0)
        self.assertFalse(json.loads(self.vouch("verify", "--json", f).stdout)["sign_off"])
        # one changed byte: nothing recorded for the new bytes, and `run` refuses to record a check for them
        Path(f).write_text("a report!\n")
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not recorded (its bytes changed)", r.stderr)
        r = self.vouch("run", "recall", f, "--", "true")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not recorded (its bytes changed)", r.stderr)
        self.assertIn("Next: vouch add", r.stderr)
        self.assertEqual(len(self.records()), 5)  # nothing was written for the new bytes

    def test_record_shapes_and_key_order_match_the_kit(self):
        f = self.legacy_checks(checks=("recall",))
        content, check = self.records()
        self.assertEqual(list(content), ["t", "fp", "name", "by", "at", "level"])
        self.assertEqual(list(check), ["t", "fp", "check", "passed", "by", "at", "kind", "how", "exit", "out"])
        self.assertEqual((content["name"], content["by"], content["level"]), ("r.md", "writer", "sign-off"))
        self.assertRegex(content["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(len(content["fp"]), 64)
        self.assertEqual((check["check"], check["passed"], check["kind"], check["how"], check["exit"]), ("recall", True, "command", "true", 0))
        first = (self.work / ".vouch/records.jsonl").read_text().splitlines()[0]
        self.assertTrue(first.startswith('{"t":"content","fp":"'), first)  # compact separators, as JSON.stringify writes

    def test_add_is_recorded_once_and_refuses_what_cannot_be_chosen(self):
        f = self.write("r.md")
        self.assertIn("recorded by w at level answer", self.vouch("add", f, "--by", "w", "--level", "answer").stdout)
        again = self.vouch("add", f, "--by", "w", "--level", "sign-off")
        self.assertIn("already recorded at level answer", again.stdout)  # the level is recorded once
        self.assertEqual(len(self.records()), 1)
        for level, words in (("read-only", "cannot be chosen"), ("", "name a level"), ("bogus", "cannot be chosen")):
            r = self.vouch("add", f, "--by", "w", "--level", level)
            self.assertEqual(r.returncode, 2, level)
            self.assertIn(words, r.stderr)
        self.assertEqual(self.vouch("add", f, "--level", "answer").returncode, 2)  # no --by
        self.assertEqual(self.vouch("add", f, "--by", "  ", "--level", "answer").returncode, 2)
        self.assertEqual(self.vouch("add", str(self.work / "nope.md"), "--by", "w", "--level", "answer").returncode, 1)

    def test_a_failed_check_is_the_latest_word_and_a_later_pass_replaces_it(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        r = self.vouch("run", "precision", f, "--", "sh", "-c", "echo found a fault; exit 3")
        self.assertEqual(r.returncode, 0)  # `run` records; `verify` decides
        self.assertIn("precision failed (command exited 3: found a fault)", r.stdout)
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed: precision (command exited 3)", r.stderr)
        self.assertIn("Next: vouch run precision", r.stderr)
        self.vouch("run", "precision", f, "--", "true")
        self.assertEqual(self.vouch("verify", f).returncode, 0)

    def test_file_placeholder_and_the_tail_of_long_output_are_kept(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        self.vouch("run", "precision", f, "--", "sh", "-c", "wc -c < '{file}' >&2; head -c 20000 /dev/zero | tr '\\0' x; echo END")
        out = self.records()[-1]["out"]
        self.assertTrue(out.startswith("[vouch: the first "), out[:80])
        self.assertTrue(out.endswith("END\n"))
        self.assertEqual(len(out.encode()) - len(out.split("\n", 1)[0].encode()) - 1, 16384)

    def test_residual_lines_a_passing_check_prints_stay_on_the_record_and_verify_passes(self):
        # A successful command can still emit diagnostics.
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        r = self.vouch("run", "precision", f, "--", "sh", "-c", "echo 'precision: PASS (severity gate: only 2 trivial finding(s), left unfixed)'; echo 'residuals: 2'; echo 'residual: L3 tense'; echo 'prior r1 precision L9: wording'")
        self.assertIn("precision passed", r.stdout)
        last = self.records()[-1]
        self.assertTrue(last["passed"])
        self.assertIn("residual: L3 tense", last["out"])
        self.assertIn("prior r1 precision L9: wording", last["out"])
        self.assertEqual(self.vouch("verify", f).returncode, 0)

    def test_a_file_that_changes_while_its_check_runs_gets_no_result(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        r = self.vouch("run", "precision", f, "--", "sh", "-c", "echo more >> '{file}'")
        self.assertEqual(r.returncode, 1)
        self.assertIn("changed while the command ran, so no result was recorded", r.stderr)
        self.assertEqual([x["t"] for x in self.records()], ["content"])

    def test_a_command_that_cannot_start_or_dies_by_signal_is_a_failed_check(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        self.vouch("run", "precision", f, "--", "/no/such/program")
        self.assertEqual(self.records()[-1]["exit"], 127)
        self.vouch("run", "facts", f, "--", "sh", "-c", "kill -9 $$")
        last = self.records()[-1]
        self.assertEqual((last["exit"], last["passed"]), (137, False))

    def test_run_usage_errors(self):
        f = self.legacy_checks(checks=())
        for args, words in (
            (("run", "recall", f), "run needs -- before the command"),
            (("run", "recall", f, "--"), "no command given after --"),
            (("run", "recall", "--", "true"), "run needs a check name and a file before --"),
            (("run", "recall", f, "extra", "--", "true"), "run takes one check name and one file before --, got 3 words"),
        ):
            r = self.vouch(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(words, r.stderr)
            self.assertIn("Next: vouch run", r.stderr)

    def test_dir_keeps_the_log_apart_from_the_file(self):
        f = self.write("r.md")
        logs = self.tmp / "elsewhere"
        self.assertEqual(self.vouch("add", f, "--by", "w", "--level", "answer", f"--dir={logs}").returncode, 0)
        self.assertTrue((logs / ".vouch/records.jsonl").is_file())
        self.assertFalse((self.work / ".vouch").exists())
        self.assertEqual(self.vouch("verify", f).returncode, 1)  # the default folder holds nothing
        self.vouch("run", "precision", f, "--dir", str(logs), "--", "true")
        self.assertEqual(self.vouch("verify", f, "--dir", str(logs)).returncode, 0)

    def test_a_relative_path_uses_the_current_folder(self):
        self.write("r.md")
        self.assertEqual(self.vouch("add", "r.md", "--by", "w", "--level", "answer").returncode, 0)
        self.assertTrue((self.work / ".vouch/records.jsonl").is_file())

    def test_same_name_in_one_log_keeps_old_bytes_valid(self):
        f = self.reviewed()
        old = Path(f).read_text()
        Path(f).write_text("second version\n")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        self.assertEqual(self.vouch("verify", f).returncode, 1)  # answer needs precision for the new bytes
        Path(f).write_text(old)
        self.assertEqual(self.vouch("verify", f).returncode, 0)  # the first bytes are still recorded and passed


class Lower(Base):
    def test_lowering_is_refused_after_a_failed_check_and_for_levels_that_are_not_lighter(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "sign-off")
        r = self.vouch("lower", f, "sign-off", "--by", "w", "--reason", "x")
        self.assertEqual(r.returncode, 1)
        self.assertIn('level "sign-off" is not lighter than "sign-off" (lighter levels: answer, read-only)', r.stderr)
        r = self.vouch("lower", f, "answer", "--by", "w")
        self.assertEqual(r.returncode, 2)
        self.assertIn("a reason is required to lower a level", r.stderr)
        self.vouch("run", "recall", f, "--", "false")
        r = self.vouch("lower", f, "answer", "--by", "w", "--reason", "no time")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a check ran and found faults (recall)", r.stderr)
        self.assertIn("the failed check goes to the file's owner to fix", r.stderr)
        self.assertEqual([x["t"] for x in self.records()], ["content", "check"])

    def test_a_lowered_file_passes_with_its_reason_and_read_only_only_by_lowering(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "sign-off")
        r = self.vouch("lower", f, "read-only", "--by", "w", "--reason", "could   not\nbe checked")
        self.assertEqual(r.returncode, 0)
        self.assertIn("lowered from level sign-off to read-only by w: could not be checked", r.stdout)
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 0)
        self.assertIn("let out at a lowered level read-only (from sign-off) by w", r.stdout)
        self.assertEqual(self.vouch("lower", f, "read-only", "--by", "w", "--reason", "again").returncode, 1)  # lightest
        # a check that fails after lowering makes it not a pass again
        self.vouch("run", "recall", f, "--", "false")
        self.assertEqual(self.vouch("verify", f).returncode, 1)
        # read-only recorded directly is never a pass, and cannot be chosen
        g = self.write("g.md", "other\n")
        self.assertEqual(self.vouch("add", g, "--by", "w", "--level", "read-only").returncode, 2)
        self.assertEqual(self.vouch("lower", g, "answer", "--by", "w", "--reason", "x").returncode, 1)  # not recorded

    def test_a_record_with_an_unknown_level_does_not_count(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        records = self.records()
        records[0]["level"] = "mystery"
        (self.work / ".vouch/records.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("recorded with no level this release knows", r.stderr)
        again = self.vouch("add", f, "--by", "w", "--level", "answer")  # recording again gives the bytes a level
        self.assertIn("recorded by w at level answer", again.stdout)
        self.assertEqual(self.vouch("run", "precision", f, "--", "true").returncode, 0)
        self.assertEqual(self.vouch("verify", f).returncode, 0)


class LogFile(Base):
    def test_a_torn_last_line_is_skipped_with_one_warning_and_removed_by_the_next_append(self):
        f = self.reviewed()
        log = self.work / ".vouch/records.jsonl"
        with log.open("a") as fh:
            fh.write('{"t":"content","fp":"abc","na')
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr.count("half-written line"), 1)
        self.vouch("run", "recall", f, "--", "true")
        text = log.read_text()
        self.assertNotIn('"fp":"abc"', text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(len(self.records()), 5)

    def test_a_whole_last_line_without_a_newline_is_kept(self):
        f = self.legacy_checks(checks=())
        log = self.work / ".vouch/records.jsonl"
        log.write_text(log.read_text().rstrip("\n"))
        self.assertEqual(self.vouch("run", "recall", f, "--", "true").returncode, 0)
        self.assertEqual([x["t"] for x in self.records()], ["content", "check"])

    def test_a_bad_line_in_the_middle_is_an_error(self):
        f = self.legacy_checks(checks=())
        log = self.work / ".vouch/records.jsonl"
        log.write_text("not json\n" + log.read_text())
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("line 1 is not JSON", r.stderr)


class Cli(Base):
    def test_help_unknown_command_and_unknown_option(self):
        r = self.vouch("--help")
        self.assertEqual(r.returncode, 0)
        for verb in ("add", "lower", "run", "verify"):
            self.assertIn(f"vouch {verb} ", r.stdout)
        r = self.vouch("verify", "--help")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("vouch add", r.stdout)
        r = self.vouch("frob")
        self.assertEqual(r.returncode, 2)
        self.assertIn('unknown command "frob" (commands: check, judge, add, lower, run, verify, waive)', r.stderr)
        self.assertEqual(self.vouch().returncode, 2)
        r = self.vouch("verify", "--nope", "x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Unknown option '--nope'", r.stderr)
        self.assertEqual(self.vouch("verify").returncode, 2)
        self.assertEqual(self.vouch("verify", "a", "b").returncode, 2)

    def test_next_line_reuses_what_was_typed(self):
        f = self.write("-odd name.md")
        r = self.vouch("verify", "./-odd name.md")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Next: vouch add './-odd name.md' --by WHO --level LEVEL", r.stderr)
        r = self.vouch("verify", f, "--dir", "/tmp/x y")
        self.assertIn("--by WHO --level LEVEL --dir '/tmp/x y'", r.stderr)

    def test_every_run_leaves_one_json_line_without_file_text_or_output(self):
        f = self.write("r.md", "SECRET-TEXT-IN-THE-FILE\n")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        self.vouch("run", "precision", f, "--", "sh", "-c", "echo SECRET-COMMAND-OUTPUT; exit 4")
        self.vouch("verify", f)
        self.vouch("frob")
        self.vouch("add", f, "--by", "w", "--level", "read-only")
        rows = self.log_rows()
        self.assertEqual([(r["action"], r["outcome"], r["exit"]) for r in rows], [
            ("add", "recorded", 0), ("run", "check-failed", 0), ("verify", "not-passed", 1), ("usage", "usage-error", 2), ("add", "usage-error", 2)])
        for row in rows:
            self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT.*Z$")
            self.assertIsInstance(row["duration_ms"], int)
        self.assertEqual((rows[1]["check"], rows[1]["command_exit"], rows[1]["name"], len(rows[1]["fp"])), ("precision", 4, "r.md", 12))
        self.assertEqual(rows[2]["failed"], ["precision"])
        raw = self.log.read_text()
        self.assertNotIn("SECRET", raw)
        self.assertNotIn(str(self.work), raw)

    def test_passing_verify_is_logged_and_an_unwritable_log_changes_nothing(self):
        f = self.reviewed()
        self.assertEqual(self.log_rows()[-1]["action"], "judge")
        self.assertEqual(self.vouch("verify", f).returncode, 0)
        self.assertEqual(self.log_rows()[-1]["outcome"], "pass")
        self.env["VOUCH_LOG"] = "/proc/nope/never/vouch.jsonl"
        r = self.vouch("verify", f)
        self.assertEqual((r.returncode, "passed at level" in r.stdout, r.stderr), (0, True, ""))


class Layering(unittest.TestCase):
    def test_rules_and_actions_do_no_io_and_nothing_imports_agent_check_or_the_kit(self):
        # §2/§3/§7: the inner modules import no I/O module and only each other; no module reaches into agent_check
        forbidden = {"urllib", "os", "sys", "subprocess", "pathlib", "json", "shutil", "socket"}
        for name in ("vouch_rules.py", "vouch_actions.py"):
            tree = ast.parse((PKG / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for module in modules:
                    self.assertNotIn(module.split(".")[0], forbidden, f"{name} imports {module}")
                    self.assertFalse(module.startswith(("vouch.vouch_disk", "vouch.vouch_cli")) or module in ("vouch.vouch_disk", "vouch.vouch_cli"), f"{name} imports {module}")
        for py in PKG.glob("*.py"):
            for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
                modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for module in modules:
                    self.assertNotIn(module.split(".")[0], {"agent_check", "agent_kit"}, f"{py.name} imports {module}")


class IndependentReviewer(Base):
    """The author of a file cannot vouch for it: `run` refuses a name that recorded these bytes, and `verify` ignores such a check."""

    def append_record(self, record):
        with open(self.work / ".vouch/records.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")

    def test_the_writer_cannot_vouch_and_nothing_runs_or_is_recorded(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "alice", "--level", "answer")
        ran = self.tmp / "ran"
        r = self.vouch("run", "precision", f, "--by", "alice", "--", "touch", str(ran))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stderr.count("vouch:"), 1, r.stderr)  # one prefix, not "vouch: vouch:"
        self.assertIn(f"vouch: {f}: alice wrote this file and cannot vouch for it", r.stderr)
        nxt = next(line for line in r.stderr.splitlines() if line.startswith("Next:"))
        self.assertIn("vouch run precision", nxt)
        self.assertIn("--by REVIEWER", nxt)
        self.assertFalse(ran.exists())  # the command never started
        self.assertEqual([x["t"] for x in self.records()], ["content"])  # nothing appended
        self.assertEqual(self.vouch("verify", f).returncode, 1)  # the refused run leaves the file not passed
        row = [x for x in self.log_rows() if x["action"] == "run"][-1]
        self.assertEqual((row["outcome"], row["why"], row["exit"], row["check"]), ("refused", "self-vouch", 1, "precision"))
        self.assertEqual(len(row["fp"]), 12)

    def test_case_and_spaces_do_not_make_a_different_person(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "Alice Smith", "--level", "answer")
        for who in ("alice smith", "  ALICE SMITH  ", "Alice Smith"):
            r = self.vouch("run", "precision", f, "--by", who, "--", "true")
            self.assertEqual(r.returncode, 1, who)
            self.assertIn("cannot vouch for it", r.stderr)
        self.assertEqual([x["t"] for x in self.records()], ["content"])

    def test_every_name_that_recorded_the_bytes_is_a_writer(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "alice", "--level", "answer")
        # the same bytes under another file name get a second content record (under the same name `add` changes nothing)
        self.vouch("add", self.write("copy.md"), "--by", "bob", "--level", "answer")
        self.assertEqual([x["by"] for x in self.records()], ["alice", "bob"])
        for who in ("alice", "bob"):
            self.assertEqual(self.vouch("run", "precision", f, "--by", who, "--", "true").returncode, 1, who)
        self.assertEqual(self.vouch("run", "precision", f, "--by", "carol", "--", "true").returncode, 0)
        self.assertEqual(self.vouch("verify", f).returncode, 0)

    def test_an_independent_reviewer_passes_and_verify_agrees(self):
        f = self.reviewed("alice")
        r = self.vouch("verify", f)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"{f}: passed at level sign-off"))

    def test_the_default_reviewer_is_command_and_is_refused_only_for_a_writer_named_command(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "command", "--level", "answer")
        r = self.vouch("run", "precision", f, "--", "true")  # no --by
        self.assertEqual(r.returncode, 1)
        self.assertIn("command wrote this file and cannot vouch for it", r.stderr)
        self.assertEqual(self.vouch("run", "precision", f, "--by", "other", "--", "true").returncode, 0)
        g = self.write("g.md", "another\n")
        self.vouch("add", g, "--by", "alice", "--level", "answer")
        self.assertEqual(self.vouch("run", "precision", g, "--", "true").returncode, 0)  # --by omitted, writer not `command`
        self.assertEqual(self.vouch("verify", g).returncode, 0)

    def test_verify_ignores_a_self_vouch_that_is_already_in_the_log(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "alice", "--level", "answer")
        fp = self.records()[0]["fp"]
        self.append_record({"t": "check", "fp": fp, "check": "precision", "passed": True, "by": " Alice ", "at": "2026-01-01T00:00:00.000Z",
                            "kind": "command", "how": "true", "exit": 0, "out": ""})
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("lacking: precision", r.stderr)
        self.assertEqual(self.vouch("run", "precision", f, "--by", "bob", "--", "true").returncode, 0)
        self.assertEqual(self.vouch("verify", f).returncode, 0)

    def test_a_writers_failed_check_does_not_block_an_independent_pass(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "alice", "--level", "answer")
        fp = self.records()[0]["fp"]
        self.append_record({"t": "check", "fp": fp, "check": "precision", "passed": False, "by": "alice", "at": "2026-01-01T00:00:00.000Z",
                            "kind": "command", "how": "false", "exit": 1, "out": ""})
        self.assertEqual(self.vouch("run", "precision", f, "--by", "bob", "--", "true").returncode, 0)
        self.assertEqual(self.vouch("verify", f).returncode, 0)

    def test_new_bytes_have_their_own_writers(self):
        f = self.write("r.md")
        self.vouch("add", f, "--by", "alice", "--level", "answer")
        Path(f).write_text("repaired\n")
        self.vouch("add", f, "--by", "bob", "--level", "answer")
        self.assertEqual(self.vouch("run", "precision", f, "--by", "alice", "--", "true").returncode, 0)  # alice did not write these bytes
        self.assertEqual(self.vouch("run", "precision", f, "--by", "bob", "--", "true").returncode, 1)


@unittest.skipUnless(shutil.which("node") and (KIT / "cli.js").is_file(), "the agent kit's vouch is not installed")
class KitInterop(Base):
    """The kit does not enforce the writer rule, so every case here names an independent reviewer."""
    def kit(self, *args):
        return subprocess.run(["node", str(KIT / "cli.js"), *args], capture_output=True, text=True, cwd=self.work, timeout=60)

    def test_records_the_command_wrote_pass_the_kits_verify(self):
        f = self.legacy_checks()
        r = self.kit("verify", f)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"{f}: passed at level sign-off"), r.stderr)
        Path(f).write_text("changed\n")
        self.assertEqual(self.kit("verify", f).returncode, 1)

    def test_legacy_kit_checks_cannot_sign_but_lowering_remains_compatible(self):
        f = self.write("k.md", "kit text\nünï\n")
        self.assertEqual(self.kit("add", f, "--by", "w", "--level", "sign-off").returncode, 0)
        states = []
        for check, command in (("recall", ["true"]), ("precision", ["sh", "-c", "echo ünï; exit 3"]), ("precision", ["true"]), ("facts", ["true"])):
            self.assertEqual(self.kit("run", check, f, "--by", "r", "--", *command).returncode, 0)
            states.append((self.kit("verify", f).returncode, self.vouch("verify", f).returncode))
        self.assertEqual(states[:3], [(1, 1)] * 3)
        self.assertEqual(states[-1], (0, 1))
        self.assertEqual(states[1], (1, 1))
        # lower: each one's refusal and success are the other's
        g = self.write("g.md", "lowered\n")
        self.vouch("add", g, "--by", "w", "--level", "answer")
        self.assertEqual(self.kit("lower", g, "read-only", "--by", "w", "--reason", "r").returncode, 0)
        self.assertEqual(self.vouch("verify", g).returncode, 0)

    def test_each_record_type_has_the_kits_keys_in_the_kits_order(self):
        f = self.write("k.md")
        self.kit("add", f, "--by", "w", "--level", "answer")
        self.kit("run", "precision", f, "--by", "r", "--", "echo", "café", "naïve")
        self.kit("lower", f, "read-only", "--by", "w", "--reason", "x")
        kit_rows = self.records()
        shutil.rmtree(self.work / ".vouch")
        self.vouch("add", f, "--by", "w", "--level", "answer")
        self.vouch("run", "precision", f, "--by", "r", "--", "echo", "café", "naïve")
        self.vouch("lower", f, "read-only", "--by", "w", "--reason", "x")
        self.assertEqual([list(r) for r in self.records()], [list(r) for r in kit_rows])
        self.assertEqual(self.records()[1]["how"], "echo 'café' 'naïve'")  # only ASCII word characters are left bare, as in the kit
        self.assertEqual([{k: v for k, v in r.items() if k != "at"} for r in self.records()], [{k: v for k, v in r.items() if k != "at"} for r in kit_rows])

    def test_the_kits_store_conformance_suite_passes_against_this_store(self):
        shim = r"""
const { execFileSync } = require('node:child_process');
const fs = require('node:fs'); const os = require('node:os'); const path = require('node:path');
const [kit, pkg] = process.argv.slice(1);
const PY = `
import sys, json
sys.dont_write_bytecode = True
sys.path.insert(0, ${JSON.stringify('PKG')})
from vouch.vouch_disk import FileStore
store = FileStore(sys.argv[1], lambda m: None)
if sys.argv[2] == 'append': store.append(json.loads(sys.argv[3]))
else: print(json.dumps(store.records()))
`.replace('PKG', pkg);
const py = (...a) => execFileSync('python3', ['-I', '-c', PY, ...a], { encoding: 'utf8' });
const store = (dir) => ({ append: async (r) => { py(dir, 'append', JSON.stringify(r)); }, records: async () => JSON.parse(py(dir, 'records')) });
const subject = { fresh: () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'vouch-conf-'));
  return { store: store(dir), reopen: async () => store(dir),
    tearTail: async () => fs.appendFileSync(path.join(dir, '.vouch', 'records.jsonl'), '{"t":"content","fp":"abc","na') };
} };
import(kit + '/conformance/index.js').then(async (m) => {
  const results = await m.runStoreConformance(subject);
  console.log(JSON.stringify(results));
  process.exit(results.every((r) => r.status === 'pass') ? 0 : 1);
});
"""
        r = subprocess.run(["node", "-e", shim, "--", KIT.as_uri(), str(PKG.parent)], capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        results = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(len(results), 4)
        self.assertEqual({x["status"] for x in results}, {"pass"})


class Bytecode(unittest.TestCase):
    """The deployed vouch folder never gets a __pycache__ beside its source. With a separate bytecode folder (PYTHONPYCACHEPREFIX) the
    bytecode goes there, so a later start reads it instead of compiling every module again."""

    def run_copy(self, prefix):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            shutil.copytree(REPO / "dot_local/share/vouch", root / "share/vouch", ignore=shutil.ignore_patterns("__pycache__"))
            (root / "bin").mkdir()
            shutil.copy(VOUCH, root / "bin/vouch")
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")}
            if prefix:
                env["PYTHONPYCACHEPREFIX"] = str(root / "pyc")
            r = subprocess.run([sys.executable, str(root / "bin/vouch"), "--help"], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            beside = sorted(str(p.relative_to(root)) for p in (root / "share").rglob("__pycache__"))
            cached = sorted(p.name for p in (root / "pyc").rglob("*.pyc")) if prefix else []
            return beside, cached

    def test_no_bytecode_beside_the_source_without_a_bytecode_folder(self):
        self.assertEqual(self.run_copy(prefix=False), ([], []))

    def test_with_a_bytecode_folder_the_modules_are_cached_there_and_not_beside_the_source(self):
        beside, cached = self.run_copy(prefix=True)
        self.assertEqual(beside, [])
        self.assertIn("vouch_cli", " ".join(cached))


if __name__ == "__main__":
    unittest.main()
