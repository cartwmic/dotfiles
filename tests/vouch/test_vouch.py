#!/usr/bin/env python3
"""Black-box and contract tests for the `vouch` command (dot_local/bin/executable_vouch). The spec is CONTRACT.md beside its code.

    python3 -m unittest discover -s tests/vouch -v
"""
from __future__ import annotations

import ast
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402  (the CLI in this process after one real start)

REPO = Path(__file__).resolve().parents[2]
VOUCH = REPO / "dot_local/bin/executable_vouch"
PKG = REPO / "dot_local/share/vouch/vouch"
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

    def vouch(self, *args, cwd=None, internal=False):
        env = {**self.env, "VOUCH_WORKFLOW_INTERNAL": "1"} if internal else {k: v for k, v in self.env.items() if k != "VOUCH_WORKFLOW_INTERNAL"}
        return inproc.run(VOUCH, *args, env=env, cwd=cwd or self.work, timeout=60, isolated=False)

    def write(self, name, text="a report\n"):
        path = self.work / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def records(self, directory=None):
        path = Path(directory or self.work) / ".vouch/records.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def log_rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def seat_table(self, text):
        path = self.tmp / ".config/agent-harness/seat-models.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def submit(self, f, *more, writer="alice", reviewers=REVIEWERS):
        self.seat_table(json.dumps(dict(reviewers=reviewers)))
        return json.loads(self.vouch("check", f, "--by", writer, "--json", *more, internal=True).stdout)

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
                          env={**self.env, "VOUCH_WORKFLOW_INTERNAL": "1"}, cwd=self.work, isolated=False)

    def old_page(self):
        """A page signed off by an earlier release, with the records that release wrote."""
        old = Path(__file__).parent / "fixtures/two-reader-records.jsonl"
        self.write("facts.md", "Costs 5.\n")
        (self.work / ".vouch").mkdir()
        (self.work / ".vouch/records.jsonl").write_text(old.read_text().replace("@DIR@", str(self.work)))
        return self.write("old.md", "# Costs\nSee facts.md:1\n")

    def signed_off(self, f):
        return json.loads(self.vouch("verify", "--json", f).stdout)["sign_off"]


sys.path.insert(0, str(PKG.parent))
from vouch import vouch_cli  # noqa: E402


class Mechanical(Base):
    def check(self, file, *sources, ok=False):
        args = ["check", file, "--json"]
        if sources:
            args += ["--sources", *sources]
        r = subprocess.run([VOUCH, *args], cwd=self.work, env={**self.env, "VOUCH_WORKFLOW_INTERNAL": "1"}, text=True, capture_output=True, timeout=2)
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


class Reviews(Base):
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
                    *(dict(t="check", kind="judgment", check=c, passed=not found, submission=name, fp=fp, findings=[dict(kind=k) for k in found]) for c in kinds)]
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
        verdict = json.loads(self.vouch("verify", "--json", f).stdout)
        self.assertEqual((verdict["state"], verdict["lacking"]), ("failed", ["recall", "precision"]))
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

    def test_an_unfinished_review_counts_as_not_run(self):
        """So it can neither sign the page off nor be waived: both need every check to have run."""
        from types import SimpleNamespace
        from vouch.vouch_actions import signed_records
        from vouch.vouch_rules import checks_run, fingerprint
        fp, both, risk, unreadable = fingerprint(b"text"), ("precision", "recall"), dict(kind="hidden-risk"), dict(kind="unreadable-reply")
        ports = SimpleNamespace(files=SimpleNamespace(read=lambda path: b"text"))
        def submitted(name, *judged, found=(), late=()):
            return [dict(t="check", kind="mechanical", check="mechanical", passed=True, file="r.md", submission=name, fp=fp, sources={}),
                    *(dict(t="check", kind="judgment", check=c, passed=not found and not late, submission=name, fp=fp, findings=list(found), incomplete=list(late)) for c in judged)]
        held = submitted("a", *both, found=[risk])
        for records, ran in ((submitted("b"), []), (submitted("b", "precision"), ["precision"]), (submitted("b", *both), [*both]),
                             (submitted("b", *both, found=[risk]), [*both]), (submitted("b", *both, found=[dict(kind="note")]), [*both]),
                             (submitted("b", *both, late=["neon"]), []), (submitted("b", *both, found=[risk], late=["neon"]), []),
                             (submitted("b", *both, found=[unreadable]), []), (submitted("b", *both, found=[risk, unreadable]), []),
                             ([*held, *submitted("b")], []), ([*held, *submitted("b", "recall")], ["recall"]), ([*held, *submitted("b", *both, late=["neon"])], []),
                             ([*held, *submitted("b", *both)], [*both]), ([*submitted("a", *both, late=["neon"]), *submitted("b", *both)], [*both])):
            self.assertEqual(checks_run(signed_records(ports, "r.md", records, fp), fp), ["mechanical", *ran], records)

    def test_the_reviewer_list_is_whole_and_names_each_once(self):
        from vouch.vouch_check import reviewer_list
        from vouch.vouch_rules import VouchError
        self.assertEqual(reviewer_list(json.dumps(dict(reviewers=[dict(REVIEWERS[0], seat="x"), REVIEWERS[1]]))), REVIEWERS[:2])
        a = dict(name="a", model="one")
        for bad in ("x", "3", "null", "{}", "[]", *(json.dumps(dict(reviewers=r)) for r in (
                [], ["a"], None, [a], [REVIEWERS[0], dict(REVIEWERS[0], name="other")],
                [dict(name="a")], [dict(model="one")], [dict(a, model=" ")], [dict(a, name=" ")], [dict(a, name=1)], [dict(a, model=None)], [a, a], [a, dict(a, name=" a ")]))):
            with self.assertRaises(VouchError, msg=bad):
                reviewer_list(bad)

    def test_a_submission_needs_every_configured_reviewer_and_a_caller_cannot_name_fewer(self):
        f = self.write("r.md")
        self.assertEqual(self.vouch("check", f, "--by", "alice", internal=True).returncode, 1, "no seat table")
        self.seat_table(json.dumps(dict(reviewers=[])))
        self.assertEqual(self.vouch("check", f, "--by", "alice", internal=True).returncode, 1, "no reviewer in the seat table")
        self.assertFalse((self.work / ".vouch/records.jsonl").exists())
        receipt = self.submit(f)
        self.assertEqual(self.vouch("check", f, "--by", "alice", "--reviewers", json.dumps(REVIEWERS[:1]), internal=True).returncode, 2)
        self.assertNotEqual(self.judge(f, dict(receipt, reviewers=REVIEWERS[:1])).returncode, 0, "one reviewer replied, three are configured")
        self.assertFalse(self.signed_off(f))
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
                review = subprocess.Popen([VOUCH, "judge", f, "--submission", receipt["submission"]], env={**self.env, "VOUCH_WORKFLOW_INTERNAL": "1"}, stdin=said, stdout=subprocess.PIPE, text=True)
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
        f = self.old_page()
        self.assertTrue(self.signed_off(f))
        receipt = self.submit(f, "--sources", str(self.work / "facts.md"))
        self.assertEqual(receipt["cached"], [])
        self.assertEqual(json.loads(self.judge(f, receipt).stdout)["round"], 1)
        self.assertTrue(self.signed_off(f))

    def test_a_page_is_recorded_once_with_its_writer(self):
        f = self.write("r.md")
        self.seat_table(json.dumps(dict(reviewers=REVIEWERS)))
        self.assertEqual(self.vouch("check", f, "--by", " ", internal=True).returncode, 2, "a page needs a writer")
        self.submit(f)
        self.submit(f)
        content, *checks = self.records()
        self.assertEqual([c["check"] for c in checks], ["mechanical"] * 2)
        self.assertEqual(list(content), ["t", "fp", "name", "by", "at", "level"])
        self.assertEqual((content["name"], content["by"], content["level"], len(content["fp"])), ("r.md", "alice", "sign-off", 64))
        self.assertRegex(content["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        first = (self.work / ".vouch/records.jsonl").read_text().splitlines()[0]
        self.assertTrue(first.startswith('{"t":"content","fp":"'), first)

    def test_a_relative_path_uses_the_current_folder(self):
        self.write("r.md")
        self.assertEqual(self.judge("r.md", self.submit("r.md")).returncode, 0)
        self.assertTrue(self.signed_off("r.md"))
        self.assertTrue((self.work / ".vouch/records.jsonl").is_file())

    def test_sign_off_holds_for_the_exact_bytes(self):
        f = self.reviewed()
        text = Path(f).read_text()
        Path(f).write_text(text + "!")
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not recorded (its bytes changed)", r.stderr)
        Path(f).write_text(text)
        self.assertTrue(self.signed_off(f))


class OldRecords(Base):
    """A records file keeps lines of kinds that no longer exist: `lower` lines, lighter levels and shell command checks. They count for nothing."""

    def old(self, f, *rows, level="sign-off"):
        fp = hashlib.sha256(Path(f).read_bytes()).hexdigest()
        path = self.work / ".vouch/records.jsonl"
        path.parent.mkdir(exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for row in (dict(t="content", name=Path(f).name, by="alice", level=level), *rows):
                fh.write(json.dumps(dict(row, fp=fp, at="2026-01-01T00:00:00.000Z")) + "\n")

    LOWER = {"t": "lower", "level": "read-only", "from": "sign-off", "by": "alice", "reason": "could not be checked"}

    def shell(self, check, passed=True):
        return dict(t="check", check=check, passed=passed, by="reader", kind="command", how="true", exit=int(not passed), out="")

    def refused(self, f):
        """What `verify --json` says of a page it does not sign off."""
        r = self.vouch("verify", "--json", f)
        verdict = json.loads(r.stdout)
        self.assertEqual((r.returncode, verdict["sign_off"]), (1, False))
        return verdict["state"], verdict["failed"], verdict["lacking"]

    def test_a_lowered_page_is_not_signed_off(self):
        f = self.write("r.md")
        self.old(f, self.LOWER)
        self.assertEqual(self.refused(f), ("failed", [], ["recall", "precision", "mechanical"]))
        self.assertIn("Not passed; not run: recall, precision, mechanical\nNext: t3 workflow start vouch", self.vouch("verify", f).stderr)

    def test_a_passed_shell_check_does_not_count(self):
        for level in ("sign-off", "answer", "mystery"):
            f = self.write(f"{level}.md", level)
            self.old(f, *(self.shell(check) for check in ("precision", "recall", "mechanical")), level=level)
            self.assertEqual(self.refused(f), ("failed", [], ["recall", "precision", "mechanical"]))

    def test_old_lines_do_not_change_what_a_review_said(self):
        f = self.write("r.md")
        self.old(f, self.LOWER, self.shell("recall", passed=False), level="answer")
        self.assertEqual(self.judge(f, self.submit(f)).returncode, 0)
        self.assertTrue(self.signed_off(f), "a full review signs the page off")
        f = self.write("r.md", "other text\n")
        self.assertEqual(self.judge(f, self.submit(f), neon=RISK).returncode, 0)
        self.old(f, self.shell("recall"), self.LOWER)
        self.assertEqual(self.refused(f), ("failed", ["recall"], []), "a later shell check does not overrule a finding")


class LogFile(Base):
    def test_a_torn_last_line_is_skipped_with_one_warning_and_removed_by_the_next_append(self):
        f = self.reviewed()
        log = self.work / ".vouch/records.jsonl"
        with log.open("a") as fh:
            fh.write('{"t":"content","fp":"abc","na')
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr.count("half-written line"), 1)
        self.submit(f)
        text = log.read_text()
        self.assertNotIn('"fp":"abc"', text)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(len(self.records()), 5)

    def test_a_whole_last_line_without_a_newline_is_kept(self):
        f = self.write("r.md")
        self.submit(f)
        log = self.work / ".vouch/records.jsonl"
        log.write_text(log.read_text().rstrip("\n"))
        self.submit(f)
        self.assertEqual([x["t"] for x in self.records()], ["content", "check", "check"])

    def test_a_bad_line_in_the_middle_is_an_error(self):
        f = self.reviewed()
        log = self.work / ".vouch/records.jsonl"
        log.write_text("not json\n" + log.read_text())
        r = self.vouch("verify", f)
        self.assertEqual(r.returncode, 1)
        self.assertIn("line 1 is not JSON", r.stderr)


class Cli(Base):
    def test_help_unknown_command_and_unknown_option(self):
        for flag in ("--help", "-h"):
            r = self.vouch(flag)
            self.assertEqual(r.returncode, 0)
            for verb in ("check", "verify", "waive"):
                self.assertIn(f"vouch {verb} ", r.stdout)
            self.assertNotIn("vouch judge ", r.stdout)
        r = self.vouch("verify", "--help")
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("vouch waive", r.stdout)
        # 2-astra-4: --help/-h before dispatch prints help and exits 0 without writing records or reading stdin
        f = self.write("help-check.md")
        self.seat_table(json.dumps(dict(reviewers=REVIEWERS)))
        for args in (
            ("check", f, "--by", "alice", "--help"),
            ("check", f, "--by", "alice", "-h"),
            ("judge", f, "--submission", "abc", "--help"),
            ("judge", f, "--submission", "abc", "-h"),
        ):
            r = self.vouch(*args, internal=True)
            self.assertEqual(r.returncode, 0, args)
            self.assertIn("vouch ", r.stdout)
        self.assertFalse((self.work / ".vouch/records.jsonl").exists(), "--help must never write review records")
        for args in (("frob",), ("lower", "r.md", "read-only", "--by", "w", "--reason", "x"), ("add", "r.md", "--by", "w"), ("run", "precision", "r.md", "--", "true")):
            r = self.vouch(*args)
            self.assertEqual(r.returncode, 2)
            self.assertIn(f'unknown command "{args[0]}" (commands: check, verify, waive)', r.stderr)
        self.assertEqual(self.vouch().returncode, 2)
        r = self.vouch("verify", "--nope", "x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("Unknown option '--nope'", r.stderr)
        self.assertEqual(self.vouch("verify").returncode, 2)
        self.assertEqual(self.vouch("verify", "a", "b").returncode, 2)

    def test_internal_commands_require_workflow_env(self):
        # 2-astra-3 & 3-astra-3: read-only `vouch check FILE` (no --by) works directly from CLI;
        # `check --by` and `judge` without VOUCH_WORKFLOW_INTERNAL=1 are refused (exit 2)
        f = self.write("direct.md")
        self.seat_table(json.dumps(dict(reviewers=REVIEWERS)))
        ro = self.vouch("check", f, "--json")
        self.assertEqual(ro.returncode, 0, ro.stderr)
        self.assertFalse((self.work / ".vouch/records.jsonl").exists())
        for args in (("check", f, "--by", "alice", "--json"), ("check", "--scope", "my scope", f, "--by", "alice"), ("judge", f, "--submission", "sub1")):
            r = self.vouch(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("t3 workflow start vouch --key NAME-v1 --input", r.stderr)
            self.assertIn(os.path.abspath(f), r.stderr)
        self.assertFalse((self.work / ".vouch/records.jsonl").exists())
        # With VOUCH_WORKFLOW_INTERNAL=1 (as dot_t3/workflows/vouch.ts sets), check --by and judge succeed
        receipt = self.submit(f)
        self.assertEqual(receipt["verdict"], "pass")
        self.assertEqual(self.judge(f, receipt).returncode, 0)
        self.assertTrue(self.signed_off(f))

    def test_next_line_reuses_what_was_typed(self):
        p = self.write("-odd name.md")
        r = self.vouch("verify", "./-odd name.md")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not recorded\nNext: t3 workflow start vouch --key NAME-v1 --input", r.stderr)
        self.assertIn(os.path.abspath(p), r.stderr)

    def test_every_next_command_can_be_pasted(self):
        p = self.write("-odd name.md")
        for verb in ("verify", "waive"):
            line = vouch_cli.next_line("vouch", verb, ["-odd name.md"]).splitlines()[0]
            _, word, *rest = shlex.split(line)
            self.assertEqual(vouch_cli.scan(rest, vouch_cli.OPTIONS[word], strict=True).positionals, ["./-odd name.md"], line)
        required_keys = {"name", "file", "writer", "project", "bar", "scope", "sources", "instructions"}
        for verb in vouch_cli.INTERNAL_COMMANDS:
            line = vouch_cli.next_line("vouch", verb, [p]).splitlines()[0]
            parts = shlex.split(line)
            self.assertEqual(parts[:7], ["t3", "workflow", "start", "vouch", "--key", "NAME-v1", "--input"], line)
            payload = json.loads(parts[7])
            self.assertEqual(set(payload.keys()), required_keys)
            self.assertEqual(payload["file"], os.path.abspath(p))
            self.assertTrue(payload["project"].startswith("mcp:"))
        [line] = [x for x in self.vouch("verify", "./-odd name.md").stderr.splitlines() if x.startswith("Next: ")]
        parts = shlex.split(line[len("Next: "):])
        self.assertEqual(parts[:7], ["t3", "workflow", "start", "vouch", "--key", "NAME-v1", "--input"])
        payload = json.loads(parts[7])
        self.assertEqual(set(payload.keys()), required_keys)
        self.assertEqual(payload["file"], os.path.abspath(p))
        self.assertTrue(payload["project"].startswith("mcp:"))

    def test_verify_json_answers_when_the_page_or_its_records_cannot_be_read(self):
        gone, page = str(self.work / "gone.md"), self.write("r.md")
        (self.work / ".vouch").mkdir()
        (self.work / ".vouch/records.jsonl").write_text("not json\n{}\n")
        for f, why in ((gone, f"cannot read {gone}: No such file or directory"), (str(self.work), f"cannot read {self.work}: Is a directory"), (page, "records.jsonl line 1 is not JSON")):
            r = self.vouch("verify", "--json", f)
            answer = json.loads(r.stdout)  # one object and nothing else
            self.assertEqual((r.returncode, answer["file"], answer["state"], answer["sign_off"]), (1, f, "unreadable", False))
            self.assertIn(why, answer["reason"])
            self.assertIn(why, r.stderr)
            self.assertEqual((self.log_rows()[-1]["action"], self.log_rows()[-1]["outcome"]), ("verify", "error"))

    def test_every_run_leaves_one_json_line_without_file_text_or_findings(self):
        f = self.write("r.md", "SECRET-TEXT-IN-THE-FILE\n")
        self.judge(f, self.submit(f), neon=dict(findings=[dict(RISK["findings"][0], detail="SECRET-FINDING")]))
        self.vouch("verify", f)
        self.vouch("frob")
        rows = self.log_rows()
        self.assertEqual([(r["action"], r["outcome"], r["exit"]) for r in rows], [
            ("check", "passed", 0), ("judge", "recorded", 0), ("verify", "not-passed", 1), ("usage", "usage-error", 2)])
        for row in rows:
            self.assertRegex(row["utc"], r"^\d{4}-\d\d-\d\dT.*Z$")
            self.assertIsInstance(row["duration_ms"], int)
        self.assertEqual((rows[1]["failed"], rows[1]["name"], len(rows[1]["fp"])), (["recall"], "r.md", 12))
        self.assertEqual((rows[2]["failed"], rows[2]["state"]), (["recall"], "failed"))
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
        self.assertEqual((r.returncode, "signed off by vouch" in r.stdout, r.stderr), (0, True, ""))


class Layering(unittest.TestCase):
    def test_rules_and_actions_do_no_io_and_nothing_imports_agent_check(self):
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
                    self.assertNotIn(module.split(".")[0], {"agent_check"}, f"{py.name} imports {module}")


class IndependentReviewer(Base):
    """The author of a file cannot vouch for it: `judge` refuses a reader that recorded these bytes, and `verify` ignores such a check."""

    def test_every_name_that_recorded_the_bytes_is_a_writer(self):
        f = self.write("r.md")
        receipt = self.submit(f)
        self.submit(self.write("copy.md"), writer="Bob")  # the same bytes under another name
        for who in ("alice", " BOB "):
            r = self.judge(f, receipt, neon=dict(reader=who))
            self.assertEqual(r.returncode, 1, who)
            self.assertIn("the reader thread wrote this file or already read it", r.stderr)
        self.assertFalse(self.signed_off(f))
        self.assertEqual(self.judge(f, receipt, neon=dict(reader="carol")).returncode, 0)
        r = self.vouch("verify", f)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"{f}: signed off by vouch"))

    def test_new_bytes_have_their_own_writers(self):
        self.submit(self.write("r.md"))
        f = self.write("r.md", "repaired\n")
        self.assertEqual(self.judge(f, self.submit(f, writer="bob"), neon=dict(reader="alice")).returncode, 0, "alice did not write these bytes")

    def test_verify_ignores_a_review_by_a_writer_that_is_already_in_the_log(self):
        f = self.old_page()
        self.assertTrue(self.signed_off(f))
        content = dict(self.records()[0], name="copy.md", by=" Thread-Recall ")
        with (self.work / ".vouch/records.jsonl").open("a") as fh:
            fh.write(json.dumps(content) + "\n")
        verdict = json.loads(self.vouch("verify", "--json", f).stdout)
        self.assertEqual((verdict["sign_off"], verdict["lacking"]), (False, ["recall"]))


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
