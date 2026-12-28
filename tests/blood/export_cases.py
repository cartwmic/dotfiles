import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import time
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "qmd"))
from test_export import Fx, SCRIPT, cc_asst, cc_user, cx_meta, cx_msg, jl, t3_db, t3_store, ts_at


@unittest.skipUnless(os.environ.get("QMD_EXPORT_BIN"), "set QMD_EXPORT_BIN to the Blood binary")
class ExportParity(unittest.TestCase):
    def setUp(self):
        self.f = Fx()
        self.addCleanup(self.f.close)
        self.python = self.f.root / "qmd-export"
        shutil.copyfile(SCRIPT, self.python)
        self.binary = Path(os.environ["QMD_EXPORT_BIN"]).resolve()

    def call(self, binary, *args):
        f = self.f
        command = [self.binary] if binary else [sys.executable, self.python]
        env = dict(os.environ, HOME=str(f.root), QMD_CONFIG_DIR=str(f.qmd_cfg),
                   XDG_STATE_HOME=str(f.root / "state"), QMD_EXPORT_T3_DB=str(f.t3db), COLUMNS="80")
        return subprocess.run([*command, "--out", f.out, *args], env=env,
                              capture_output=True, timeout=30)

    @unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
    def test_installed_command_and_python_fallback(self):
        from work_data import WORK_DATA

        repo = SCRIPT.parents[1]
        template = (repo / "dot_local/bin/executable_qmd-export.tmpl").read_text()
        cfg = self.f.root / "chezmoi.yaml"
        cfg.write_text("{}\n")
        for data in ({"profile": "personal"}, {"profile": "personal", "container": {"enabled": True}},
                     {"profile": "axon-work-computer", **WORK_DATA}):
            rendered = subprocess.check_output(
                ["chezmoi", "--source", repo, "--config", cfg, "execute-template", "--override-data", json.dumps(data)],
                input=template, text=True, timeout=30,
            )
            if data != {"profile": "personal"}:
                self.assertEqual(rendered, SCRIPT.read_text())
                continue
            wrapper = self.f.root / "bin/qmd-export"
            wrapper.parent.mkdir()
            wrapper.write_text(rendered)
            wrapper.chmod(0o755)
            expected = self.call(False, "--help")
            native = self.f.root / ".local/share/blood/bin/.native"
            native.mkdir(parents=True)
            (native / "qmd-export").symlink_to(self.binary)
            (native.parent.parent / "expected.txt").write_text("current qmd-export\n")
            for installed in (False, True):
                (native / ".qmd-export.stamp").write_text("current\n" if installed else "old\n")
                env = dict(os.environ, HOME=str(self.f.root), COLUMNS="80",
                           BLOOD_EXEC=str(repo / "dot_local/bin/executable_blood-exec"),
                           BLOOD_INSTALL_NATIVE=str(native), XDG_STATE_HOME=str(self.f.root / "state"),
                           CHEZMOI_SOURCE_DIR=str(self.f.root / "absent" if installed else repo))
                result = subprocess.run([wrapper, "--help"], env=env, capture_output=True, timeout=30)
                self.assertEqual((result.returncode, result.stdout), (0, expected.stdout), result.stderr)
                record = self.f.root / "state/qmd-export/log.jsonl"
                self.assertEqual(record.exists(), installed)
                if installed:
                    row = json.loads(record.read_text())
                    self.assertEqual((row["engine"], row["operation"], row["exit"]), ("native", "help", 0))

    def test_read_only_wal_and_large_message_across_batches(self):
        f = self.f
        f.cc([cc_user("hello")])
        t3_store.add(f.root, "orchestration_events", sequence=1, stream_id="sample")
        f.t3db = f.root / "userdata/statev2.sqlite"
        t3_db(f.t3db, [{"id": "sample", "title": "Title", "claude": "cc1",
                        "messages": [(ts_at(0), "hello", "user"), (ts_at(1), "x" * 200000, "agent"),
                                     (ts_at(2), "tail", "agent")]}])
        db = sqlite3.connect(f.t3db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("UPDATE orchestration_v2_projection_threads SET title='Only in WAL'")
        db.execute("CREATE INDEX lookup ON orchestration_v2_projection_messages(thread_id) WHERE role='user'")
        db.commit()
        for path in f.t3db.parent.glob("statev2.sqlite*"):
            self.addCleanup(path.chmod, 0o600)
            path.chmod(0o444)
        for binary in (False, True):
            results = []
            for _ in range(2):
                result = self.call(binary, "--claude-root", f.claude)
                self.assertEqual(result.returncode, 0, result.stderr)
                files = self.snapshot()
                state = json.loads(files.pop(".qmd-export-state.json"))
                self.assertGreater(state["t3_digests"].pop("full"), 0)
                self.assertEqual(state["t3_digests"]["sequence"], 1)
                self.assertIn(b"Only in WAL", files["claude-sessions/2026-10-20/cc1.md"])
                self.assertIn(b"## ownerturn", files["claude-sessions/2026-10-20/cc1.md"])
                results.append((files, state, result.stdout, result.stderr))
            if binary:
                self.assertEqual(results, reference)
            else:
                reference = results
                f.out.rename(f.root / "reference")

    def test_replace_and_prune_preserve_unrelated_files(self):
        f = self.f
        source = f.sess("first")
        args = ["--sessions-root", f.sessions]
        results = []
        for binary in (False, True):
            f.sess("first")
            self.assertEqual(self.call(binary, *args).returncode, 0)
            dest = f.out / "sessions/2026-10-20/first.md"
            other = f.out / "notes.md"
            other.write_bytes(b"mine")
            note = dest.with_suffix(".txt")
            note.write_bytes(b"also mine")
            extra = dest.with_name("not-generated.md")
            extra.write_bytes(b"unclaimed")
            dest.unlink()
            dest.symlink_to(other)
            os.utime(other, (1, 1))
            replaced = self.call(binary, *args)
            self.assertFalse(dest.is_symlink())
            self.assertFalse(extra.exists())
            self.assertIn(b"1 pruned", replaced.stdout)
            self.assertIn(b"hello world", dest.read_bytes())
            source.unlink()
            removed = self.call(binary, *args)
            self.assertFalse(dest.exists())
            self.assertEqual((other.read_bytes(), note.read_bytes()), (b"mine", b"also mine"))
            self.assertEqual((replaced.returncode, removed.returncode), (0, 0))
            self.assertIn(b"1 pruned", removed.stdout)
            print("native" if binary else "python", "removed unclaimed not-generated.md and deleted source page, preserved notes.md and sibling .txt, replaced symlink without touching target")
            results.append((replaced.stdout, removed.stdout, self.snapshot()))
            f.out.rename(f.root / f"done-{binary}")
        self.assertEqual(*results)

    def test_failed_replacement_cleans_up_and_logs_failure(self):
        f = self.f
        f.sess("first")
        args = ["--sessions-root", f.sessions]
        self.assertEqual(self.call(True, *args).returncode, 0)
        dest = f.out / "sessions/2026-10-20/first.md"
        dest.unlink()
        dest.mkdir()
        (dest / "kept").write_bytes(b"mine")
        os.utime(dest, (1, 1))
        failed = self.call(True, *args)
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual((dest / "kept").read_bytes(), b"mine")
        self.assertEqual(list(dest.parent.iterdir()), [dest])
        log = f.root / "state/qmd-export/log.jsonl"
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(r["engine"], r["exit"]) for r in rows], [("native", 0), ("native", 1)])
        self.assertEqual(rows[-1]["outcome"], "failed")
        self.assertEqual(rows[-1]["operation"], "export sessions")
        self.assertIn("first.md", rows[-1]["path"])
        self.assertNotEqual(rows[0]["action_id"], rows[1]["action_id"])

    def test_alternating_isolated_exports(self):
        f = self.f
        for n in range(100):
            f.sess(str(n), msgs=(("user", "synthetic " * 100), ("assistant", "answer " * 100)))
        timings = {False: [], True: []}
        for pair in range(6):
            for binary in ([True, False] if pair % 2 else [False, True]):
                start = time.perf_counter()
                result = self.call(binary, "--sessions-root", f.sessions)
                timings[binary].append(round((time.perf_counter() - start) * 1000, 2))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(f.files()), 100)
                actual = (result.stdout, result.stderr, self.snapshot())
                if not pair and not binary:
                    expected = actual
                self.assertEqual(expected, actual)
                f.out.rename(f.root / f"sample-{pair}-{binary}")
        for binary, times in timings.items():
            path = self.binary if binary else self.python
            print(path.name, "native" if binary else "python", path.stat().st_size, "bytes",
                  "ms", times, "median", statistics.median(times), "range", min(times), max(times))

    def test_private_requests_and_link_refusal(self):
        f = self.f
        store = f.root / ".t3"
        f.t3db = store / "userdata/statev2.sqlite"
        f.put(f.qmd_cfg / "index.yml", "collections:\n  requests:\n")
        f.put(store / "workflows/decision.ts", 'const MAIN_THREAD_ID = "main";')
        t3_store.add(store, "projection_projects", project_id="p", title="sample")
        t3_store.add(store, "orchestration_v2_projection_threads", thread_id="main", project_id="p",
                     title="Main", updated_at="now", payload_json="{}")
        t3_store.add(store, "orchestration_v2_projection_provider_threads", thread_id="main",
                     driver="codex", payload_json="{}")
        t3_store.add(store, "orchestration_v2_projection_runs", thread_id="main", run_id="turn", status="completed")
        for role, text in (("user", "Find [quote](t3-citation://x?text=hidden&comment=the+guide)"),
                           ("assistant", "See [docs](https://example.org)")):
            t3_store.add(store, "orchestration_v2_projection_messages", message_id=role,
                         created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                         payload_json=json.dumps(dict(createdBy="user", creationSource="web", text=text)),
                         role=role, thread_id="main", run_id="turn", streaming=0)
        t3_store.message_run_index(store)
        results = []
        for binary in (False, True):
            ok = self.call(binary)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            folder = f.out / "requests"
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            body = (folder / "user.md").read_bytes()
            self.assertIn(b"# Find the guide", body)
            self.assertNotIn(b"hidden", body)
            self.assertIn(b"See docs", body)
            saved = f.root / f"saved-{binary}"
            folder.rename(saved)
            folder.symlink_to(saved)
            bad = self.call(binary)
            self.assertEqual(bad.returncode, 1)
            self.assertIn(b"refusing linked request directory", bad.stderr)
            self.assertEqual((saved / "user.md").read_bytes(), body)
            results.append((ok.stdout, ok.stderr, body, bad.stdout, bad.stderr))
            f.out.rename(f.root / f"previous-{binary}")
        self.assertEqual(*results)

    def test_options(self):
        for args, code in [(("--help",), 0), (("-h",), 0), (("--days", "0"), 2),
                           (("--days=1", "-q", "--dry-run"), 0), (("--invalid",), 2)]:
            with self.subTest(args=args):
                ref = self.call(False, *args)
                new = self.call(True, *args)
                self.assertEqual((ref.returncode, new.returncode), (code, code))
                self.assertEqual(ref.stdout, new.stdout)
                if code:
                    for run in (ref, new):
                        self.assertIn(b"qmd-export:", run.stderr)
                        self.assertIn(args[0].encode(), run.stderr)
                self.assertFalse(self.f.out.exists())

    def test_config_controls_implicit_roots_and_codex_matching(self):
        f = self.f
        f.put(f.root / ".codex/sessions/rollout.jsonl", jl(cx_meta(), cx_msg("user", "ask")))
        f.put(f.root / ".cursor/projects/a.jsonl", jl({"role": "user", "message": {"content": "hello"}}))
        f.ag([{"type": "USER_INPUT", "created_at": ts_at(1), "content": "input"}],
             root=f.root / ".gemini/antigravity-cli/brain")
        t3_db(f.t3db, [{"id": "demo", "title": "Thread", "codex": "cx1",
                        "messages": [(ts_at(0), "ask", "user")]}])
        for mode in ("missing", "work", "personal"):
            if mode != "missing":
                sections = "  cursor-sessions:\n  antigravity-sessions:\n" if mode == "personal" else ""
                f.put(f.qmd_cfg / "index.yml", f"collections:\n  sessions:\n{sections}models:\n  cursor-sessions:\n")
            f.out = f.root / mode
            old = self.call(False)
            files = {p: (f.out / p).read_bytes() for p in f.files()}
            f.out.rename(f.root / f"original-{mode}")
            new = self.call(True)
            self.assertEqual((new.returncode, new.stdout, new.stderr), (0, old.stdout, old.stderr))
            self.assertEqual(files, {p: (f.out / p).read_bytes() for p in f.files()})
            self.assertEqual(len(files), 3 if mode == "personal" else 1)
            self.assertEqual(b"## ownerturn" in files["codex-sessions/2026-10-20/cx1.md"], mode == "personal")

    def test_reuse_existing_state_across_implementations(self):
        f = self.f
        f.cc([cc_user("hello")])
        def database(sequence, title, project, author):
            home = f.root / str(sequence)
            t3_store.add(home, "orchestration_events", sequence=sequence, stream_id="test")
            f.t3db = home / "userdata/statev2.sqlite"
            t3_db(f.t3db, [{"id": "test", "claude": "cc1", "title": title,
                            "messages": [(ts_at(0), "hello", author)]}], projects=(("p1", project),))

        database(1, "Test", "widgets", "agent")
        args = ["--claude-root", f.claude]
        self.assertEqual(self.call(False, *args).returncode, 0)
        before = self.snapshot()
        for binary in (True, False):
            result = self.call(binary, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"claude-sessions: 0 written, 1 unchanged", result.stdout)
            self.assertEqual(before, self.snapshot())
        baseline = f.root / "baseline"
        f.out.rename(baseline)
        database(2, "Revised", "New project", "user")
        for binary in (False, True):
            shutil.copytree(baseline, f.out)
            result = self.call(binary, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"claude-sessions: 1 written", result.stdout)
            current = self.snapshot()
            body = current["claude-sessions/2026-10-20/cc1.md"]
            self.assertIn(b"## ownerturn ", body)
            self.assertIn(b't3_title: "Revised"', body)
            self.assertIn(b't3_project: "New project"', body)
            if binary:
                self.assertEqual(current, expected)
            else:
                expected = current
                f.out.rename(f.root / "reference")

    def snapshot(self):
        return {str(p.relative_to(self.f.out)): p.read_bytes() if p.is_file() else None
                for p in self.f.out.rglob("*")}

    def test_every_output_and_repeat(self):
        f = self.f
        f.sess("one", msgs=(("user", "é 🚲" * 1500), ("assistant", "# heading")))
        f.sess("one", sub="other", name="copy.jsonl")
        f.sess("empty", msgs=())
        f.recap("summary")
        f.cc([cc_user("hello"), cc_asst([{"type": "text", "text": "ok"}])])
        f.cx([cx_meta(), cx_msg("user", "question"), cx_msg("assistant", "answer")])
        f.cur([{"role": "user", "message": {"content": "<user_query>ask</user_query>"}}])
        f.ag([{"type": "USER_INPUT", "created_at": ts_at(i), "content": "request " * 600}
              for i in (0, 1)])
        args = ["--sessions-root", f.sessions, "--claude-root", f.claude, "--codex-root", f.codex,
                "--cursor-root", f.cursor, "--antigravity-root", f.antigravity, "--recaps-root", f.recaps]
        for database in (False, True):
            if database:
                t3_db(f.t3db, [{"id": "thread", "title": "Build é 🚲", "claude": "cc1",
                                "messages": [(ts_at(0), "hello", "user")]}])
            ref = self.call(False, *args)
            self.assertEqual(ref.returncode, 0, ref.stderr)
            expected = self.snapshot()
            self.assertEqual(sum(name.endswith(".md") for name in expected), 8)
            f.out.rename(f.root / f"reference-{database}")
            new = self.call(True, *args)
            self.assertEqual((new.returncode, new.stdout, new.stderr), (0, ref.stdout, ref.stderr))
            actual = self.snapshot()
            self.assertEqual(expected.keys(), actual.keys())
            for name in expected:
                if database and name == ".qmd-export-state.json":
                    old, fresh = json.loads(expected[name]), json.loads(actual[name])
                    for state in (old, fresh):
                        self.assertGreater(state["t3_digests"].pop("full"), 0)
                    self.assertEqual(old, fresh)
                else:
                    self.assertEqual(expected[name], actual[name], name)
            repeat = self.call(False, *args)
            again = self.call(True, *args)
            self.assertEqual((again.returncode, again.stdout, again.stderr), (0, repeat.stdout, repeat.stderr))
            self.assertNotIn(b"1 written", again.stdout)
            f.out.rename(f.root / f"candidate-{database}")


if __name__ == "__main__":
    unittest.main()
