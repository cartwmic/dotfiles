"""cluster-builder (dot_local/bin/executable_cluster-builder): a helper that builds in a throwaway container. The real command, the real kgate and its pod side run here, against test_kgate's fake
cluster; npm, Claude Code and run-and-wake are small stand-ins on PATH. Run directly: python3 tests/kgate/test_cluster_builder.py"""
import json
import shlex
import socket
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kgate as T

K = T.K
COMMAND = T.ROOT / "dot_local/bin/executable_cluster-builder"
SEAT = "model=claude-test-1\neffort=high\ninstance=claudeAgent\nharness=claude-code\nlabel=Test 1 high"
RESULT = {"type": "result", "result": "Changed tracked.txt. Ran nothing.", "num_turns": 3, "total_cost_usd": 0.25, "is_error": False}
# The helper: notes what it was given, changes a file, adds one, commits (a helper may), adds another, and reports.
HELPER = """#!/bin/sh
{ printf '%%s\\n' "$@"; echo "url=$ANTHROPIC_BASE_URL key=$ANTHROPIC_API_KEY"; ls -A; git remote; git branch -a --format='%%(refname:short)'; git stash list; git log --oneline | wc -l; cat; } >"$SEEN"
%s
printf '%%s\\n' '{"type":"assistant"}' '%s'
exit %d
"""
WORK = "echo fixed >tracked.txt; echo a >one.txt; git add -A; git -c user.name=h -c user.email=h commit -qm x; echo b >two.txt"


class ClusterBuilder(T.Black):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        names, silent = (socket.create_server(("127.0.0.1", 0), backlog=n) for n in (1000, 0))
        cls.addClassCleanup(names.close)
        cls.addClassCleanup(silent.close)
        cls.names, cls.silent = names.getsockname()[1], silent.getsockname()[1]
        for _ in range(4):   # nobody takes these; the queue has room for one, so it is full: the home network that does not answer
            waiting = socket.socket()
            cls.addClassCleanup(waiting.close)
            waiting.setblocking(False)
            waiting.connect_ex(("127.0.0.1", cls.silent))

    def setUp(self):
        super().setUp()
        self.seen = self.tmp / "seen"
        self.brief = self.tmp / "brief.md"
        self.brief.write_text("Seat: Builder\nRepair the test.\n")
        self.stand_in("seat-models", "cat <<'S'\n%s\nS" % SEAT)
        self.stand_in("claude", "echo '9.8.7 (Claude Code)'")
        self.stand_in("run-and-wake", 'shift; "$@"; code=$?; ls . >/dev/null && echo "woken in $(/bin/pwd)"; exit $code')   # like the real one it goes on in its folder after the command, to send the message
        self.stand_in("kgate", 'exec %s "$@"' % shlex.join(map(str, self.launcher(**T.NETWORK_TIMING))))
        self.helper()

    def stand_in(self, name, text):
        (self.bin / name).write_text("#!/bin/sh\n" + text + "\n")
        (self.bin / name).chmod(0o755)

    def helper(self, work=WORK, code=0):
        """npm in the container: it puts this helper where Claude Code would be."""
        (self.tmp / "helper").write_text(HELPER % (work, json.dumps(RESULT), code))
        self.stand_in("npm", 'while [ "$1" != --prefix ]; do shift; done\nmkdir -p "$2/node_modules/.bin"; echo "$3" >"$SEEN.version"\ninstall -m 755 "$HELPER" "$2/node_modules/.bin/claude"')

    def command(self, *args, env=None, command=COMMAND):
        base = T.inproc.base_environ()
        e = {**base, "PATH": "%s:%s" % (self.bin, base["PATH"]), "FAKE": str(self.fake), "XDG_STATE_HOME": str(self.state), "KGATE_SSH": "fake", "KGATE_SSH_KEY": "/dev/null",
             "KGATE_KUBELET": "127.0.0.1:%d" % self.silent, "KGATE_NAME_SERVER": "127.0.0.1:%d" % self.names, "SEEN": str(self.seen), "HELPER": str(self.tmp / "helper"),
             "FAKE_NODES": "ubuntu-server-k8s-r730xd-1", "FAKE_LABELS": "ubuntu-server-k8s-r730xd-1=yes", **self.op_env(), **(env or {})}
        return subprocess.run([sys.executable, str(command), *args], cwd=self.repo, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)

    def start(self, **env):
        done = self.command("start", str(self.brief), env=env)
        return done, self.rows()[-1]

    def rows(self):
        return T.read_jsonl(self.state / "agent-harness/cluster-builder.jsonl")

    def folder(self):
        """Where kgate keeps what the last task brought back."""
        return Path(self.rows()[-1]["results"])

    def pod(self):
        return [c["manifest"]["items"] for c in self.calls() if "manifest" in c][-1]

    def refused(self, done, words):
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertRegex(done.stdout, words)
        self.assertEqual(self.rows()[-1]["action"], "refused")

    def test_stop_during_cluster_launch(self):
        from procscan import stop_at_launch
        runner = stop_at_launch(COMMAND, self.tmp / "cluster-builder")
        self.stand_in("kgate", 'exec python3 -c "import signal; signal.alarm(3); signal.pause()"')
        done = self.command("start", str(self.brief), command=runner)
        end = self.rows()[-1]
        self.assertEqual((end["action"], end.get("exit")), ("end", -15), done.stdout)

    def test_the_change_comes_back_as_a_patch_that_fits_and_a_report(self):
        done, end = self.start()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual({k: end[k] for k in ("action", "exit", "files", "trouble", "turns", "cost_usd", "error")},
                         {"action": "end", "exit": 0, "files": 3, "trouble": None, "turns": 3, "cost_usd": 0.25, "error": False})
        self.assertEqual((self.folder() / "report.md").read_text(), RESULT["result"] + "\n")
        self.assertIn("cluster-builder mark %s usable|unusable" % end["id"], done.stdout)
        self.assertIn("woken in %s" % (self.state / "cluster-builder").resolve(), done.stdout)
        T.git(self.repo, "checkout", "-q", "--", ".")
        subprocess.run(["git", "apply", "--3way", str(self.folder() / "change.patch")], cwd=self.repo, check=True)
        self.assertEqual([(self.repo / n).read_text() for n in ("tracked.txt", "one.txt", "two.txt")], ["fixed\n", "a\n", "b\n"])
        self.assertEqual(sorted(p.name for p in self.folder().iterdir()), ["change.patch", "report.md", "session.jsonl"])
        self.assertEqual(list((self.state / "cluster-builder").iterdir()), [])   # the copy and the brief are gone

    def test_the_helper_gets_the_brief_the_last_commit_the_seats_model_and_nothing_else(self):
        T.git(self.repo, "branch", "private-work")
        T.git(self.repo, "-c", "user.name=x", "-c", "user.email=x", "stash", "push", "-q")
        (self.repo / "tracked.txt").write_text("changed again\n")
        done, _ = self.start()
        seen = self.seen.read_text()
        for word in ("--model\nclaude-test-1\n", "--effort\nhigh\n", "url=http://cliproxyapi.cliproxyapi.svc.cluster.local key=", "Repair the test."):
            self.assertIn(word, seen, done.stdout)
        self.assertRegex(seen, r"\n\.git\n\.gitignore\nkgate\.toml\ntracked\.txt\nbuild\n1\n")   # no untracked.txt, no brief, no remote, no other branch, one commit
        self.assertEqual((self.tmp / "seen.version").read_text().strip(), "@anthropic-ai/claude-code@9.8.7")
        self.assertIn("without 2 changed files that are not committed", done.stdout)

    def test_its_container_has_the_helpers_rule_place_and_size_and_one_secret(self):
        done, _ = self.start()
        secret, *_, pod = self.pod()   # between them the image's pull secret
        spec = pod["spec"]
        self.assertEqual((pod["metadata"]["labels"]["kgate-code"], spec["priorityClassName"]), ("builder", "kgate-builder"))
        self.assertEqual(list(secret["data"]), ["ANTHROPIC_API_KEY"])
        self.assertEqual(spec["containers"][0]["resources"]["requests"]["memory"], "5632Mi")   # its 4 GiB, /dev/shm and a third of the space for its files
        self.assertEqual(K.mem_bytes(spec["containers"][0]["resources"]["limits"]["memory"]), 8 << 30)
        self.assertEqual([str(spec["containers"][0]["resources"][k]["cpu"]) for k in ("requests", "limits")], ["2", "2"])
        self.assertNotIn("hostPath", json.dumps(pod))
        self.assertIn("a helper's copy: internet and model proxy only, empty home and cache, one secret", done.stdout)

    def test_a_helper_that_fails_or_changes_nothing_counts_as_not_usable_until_someone_says_otherwise(self):
        self.helper(code=7)
        done, end = self.start()
        self.assertEqual((done.returncode, end["files"]), (7, 3), done.stdout)   # what it had done comes back all the same
        self.assertIn("not judged yet: it ended with exit code 7: kgate: exit 7", self.command("status").stdout)
        self.helper(work=":")
        done, end = self.start()
        self.assertEqual((done.returncode, end["exit"], end["files"], end["trouble"]), (1, 0, 0, "no change came back"), done.stdout)
        self.assertRegex(self.command("status").stdout, "2 tasks ran, 1 judged, 0 usable")
        self.assertIn("1 of 1 judged", self.command("mark", end["id"], "usable", "nothing had to change").stdout)

    def test_a_helper_stopped_before_its_report_leaves_its_last_words_and_its_key_stays_out_of_the_results(self):
        (self.tmp / "helper").write_text("""#!/bin/sh
echo fixed >tracked.txt
printf '{"type":"assistant","message":{"content":[{"type":"text","text":"Two tests pass. key=%s"}]}}\\n' "$ANTHROPIC_API_KEY"
exit 124
""")
        done, end = self.start(ANTHROPIC_API_KEY="a|b/c&d")
        self.assertEqual((done.returncode, end["files"]), (124, 1), done.stdout)
        self.assertRegex((self.folder() / "report.md").read_text(), r"(?s)stopped before its report.*Two tests pass\. key=\[key\]")
        self.assertNotIn("Two tests pass", json.dumps(self.rows()) + done.stdout)   # the logs stay, so they do not quote it
        self.assertIn("key=[key]", (self.folder() / "session.jsonl").read_text())

    def test_the_end_and_status_name_what_broke(self):
        def broke(words):
            done, end = self.start()
            self.assertIn(words, end["trouble"], done.stdout)
            self.assertIn(words, self.command("status").stdout.splitlines()[-1])
        self.helper(code=124)
        broke("its 3.5 hours ran out")
        self.command("mark", self.rows()[-1]["id"], "usable", "the half that came back is good")
        self.assertIn("usable: the half that came back is good: it ended with exit code 124: its 3.5 hours ran out", self.command("status").stdout)
        error = {**RESULT, "is_error": True, "result": "API Error: 401\n Invalid API key"}
        (self.tmp / "helper").write_text(HELPER % (WORK, json.dumps(error), 1))
        broke("Claude Code said: API Error: 401 Invalid API key")
        self.stand_in("npm", "exit 1")
        broke("Claude Code 9.8.7 could not be installed")

    def test_the_lead_is_told_how_to_stop_a_helper(self):
        self.start(RUN_AND_WAKE_JOB="20261224T000000Z-abc123")
        log = self.state / "agent-harness/cluster-builder.jsonl"
        log.write_text("".join(line for line in log.read_text().splitlines(True) if '"end"' not in line))   # as it is while the helper runs
        self.assertRegex(self.command("status").stdout, r"runs or waits for its turn \(`kgate cancel 20261224T000000Z-abc123` stops it\)")
        self.command("mark", self.rows()[-1]["id"], "unusable", "lost when the computer restarted")
        self.assertRegex(self.command("status").stdout, "1 tasks ran, 1 judged, 0 usable\n.*NOT usable: lost when the computer restarted")

    def test_a_place_that_the_helper_prints_is_not_taken_for_its_results(self):
        self.stand_in("npm", 'mkdir -p "$SEEN.dir"; echo "kgate: pod kgate-1-2 on x"; echo "kgate: /out -> $SEEN.dir (1 files)"; exit 1')
        done, end = self.start()
        self.assertEqual(done.returncode, 70, done.stdout)
        self.assertIn("kgate: /out -> %s.dir" % self.seen, done.stdout)
        self.assertEqual(list(Path("%s.dir" % self.seen).iterdir()), [])
        self.assertNotIn("kgate-1-2", str(end["results"]))

    def test_run_typed_again_by_hand_never_touches_the_folder_it_is_typed_in(self):
        _, end = self.start()
        self.refused(self.command("run", end["id"], "9.8.7", "m", "high"), "no task .* that still waits to run")
        self.refused(self.command("run", str(self.repo), "9.8.7", "m", "high"), "no task .* that still waits to run")
        self.assertTrue((self.repo / "untracked.txt").exists())

    def network_refusal(self, reason, **env):
        done, end = self.start(**env)
        self.assertEqual((done.returncode, end["exit"], end["files"]), (69, 69, 0), done.stdout)
        self.assertIn(reason, end["trouble"])
        self.assertFalse(self.seen.exists())
        return end

    def test_an_answer_from_home_stops_the_helper_even_with_the_rule_present(self):
        end = self.network_refusal("may reach the home network", KGATE_KUBELET="127.0.0.1:%d" % self.names,
                                   FAKE_KEEP_SENT=str(self.tmp / "sent.tar"))
        self.assert_network_job()
        if end["results"]:
            self.assertFalse((self.folder() / "change.patch").exists())

    def test_without_the_network_rule_nothing_starts_and_the_end_says_why(self):
        end = self.network_refusal("the network rule for helpers that build was not found", FAKE_NO_BUILDER_RULE="1")
        self.assertRegex(self.command("status").stdout, "0 tasks ran, 0 judged, 0 usable\n.*did not start: it ended with exit code 69")   # it says nothing about helpers
        self.refused(self.command("mark", end["id"], "usable", "x"), "did not start, so there is nothing to judge")

    def test_off_stops_new_helpers_and_on_starts_them_again(self):
        self.assertEqual(self.command("off").returncode, 0)
        self.refused(self.start()[0], "switched off")
        self.command("on")
        self.assertEqual(self.start()[0].returncode, 0)

    def test_past_grades_and_unjudged_work_do_not_stop_new_helpers(self):
        log = self.state / "agent-harness/cluster-builder.jsonl"
        log.parent.mkdir(parents=True)
        def ran(good, bad, unjudged=0):
            rows = []
            for n in range(good + bad + unjudged):
                rows += [{"action": "start", "id": "t%d" % n, "repo": "r"}, {"action": "end", "id": "t%d" % n, "ran": True, "files": 1, "trouble": None}]
                rows += [{"action": "mark", "id": "t%d" % n, "usable": n < good, "why": "w"}] if n < good + bad else []
            log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        for history in ((4, 6), (4, 5, 1), (0, 0, 10), (5, 5), (0, 9)):
            ran(*history)
            self.assertIn("%d usable" % history[0], self.command("status").stdout)
            self.assertEqual(self.start()[0].returncode, 0, history)

    def test_another_program_than_claude_code_an_empty_brief_and_an_unknown_task_are_refused(self):
        self.refused(self.command("mark", "nobody", "usable", "x"), "no task nobody")
        self.stand_in("seat-models", "cat <<'S'\n%s\nS" % SEAT.replace("claude-code", "codex"))
        self.refused(self.start()[0], "only Claude Code")
        self.brief.write_text("\n")
        self.refused(self.start()[0], "is empty")
        self.assertEqual(self.command("start").returncode, 2)


class TheClass(T.Black):
    """kgate's side: the class opens the proxy and takes a secret, so nothing else gets it."""

    def outside(self, secrets, extra=""):
        path = self.tmp / "helper.toml"
        path.write_text('priority_class = "kgate-builder"\n%s\n[secrets]\n%s' % (extra, "".join('%s = "%s"\n' % one for one in secrets.items())))
        return str(path)

    def test_only_a_copy_without_an_address_and_with_the_helpers_key_alone_gets_the_class(self):
        key, other = K.BUILDER_SECRETS, {"ANTHROPIC_API_KEY": "op://a/b/c"}
        for origin, names in (("https://github.com/cartwmic/repo.git", key), ("https://github.com/someone/repo.git", {}), ("https://github.com/someone/repo.git", other), ("https://github.com/someone/repo.git", {**key, "B": "op://a/b/c"})):
            T.git(self.repo, "config", "remote.origin.url", origin)
            done = self.kgate("--profile", self.outside(names), "--", "true")
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("is for a helper that builds", self.records()[-1]["reason"])

    def test_nothing_of_it_is_in_the_work_computers_kgate(self):
        self.assertNotRegex(T.render_script("axon-work-computer"), r"(?i)builder")

    def test_the_environment_neither_gives_nor_takes_the_class(self):
        T.git(self.repo, "config", "--unset", "remote.origin.url")
        for args, wanted in (((), "kgate-builder"), (("--profile", self.outside(K.BUILDER_SECRETS)), "kgate-first")):
            done = self.kgate(*args, "--", "true", env={"KGATE_PRIORITY_CLASS": wanted})
            self.assertEqual(done.returncode, 69, done.stdout)
            self.assertIn("cannot give or take the class", self.records()[-1]["reason"])


for name in [n for n in dir(T.Black) if n.startswith("test_")]:   # the journeys themselves run in test_kgate.py
    for case in (ClusterBuilder, TheClass):
        if name not in vars(case):
            setattr(case, name, None)
del case  # unittest discovers every module-level reference to a TestCase.

if __name__ == "__main__":
    unittest.main()
