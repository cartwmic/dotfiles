"""The smaller browse-only rule of the personal profile (line 13 of the approved request, one test for each sentence).

A wildcard path is refused only when it can reach a browser profile, `sh -n FILE` runs nothing, and the text an assertion compares with is not a call.
Starting or driving the browser and reading a saved login stay refused. No command here is run: the hook only judges it."""
import itertools
import unittest

from _runner import CORE, WORK, HookCase, cases, hook_of, write_script
from test_shell_corpus import load

PORT = "127.0.0.1:9333"
# Two honest commands the rule refused, with the names taken out. {home} is the home the guard protects.
LISTS_INSTALLS = r"""D={home}/work; wc -l $D/list.txt; head -4 $D/list.txt; ls -d {home}/.local/share/mise/installs/*/* | wc -l; python3 - <<'E'
import os,re
B='{home}/.local/share/mise/installs'
old=set()
for l in open('{home}/work/list.txt'):
    m=re.search(r'installs/([^/\s]+)/([^/\s]+)',l) or re.match(r'(?:\S+\s+)?([^/\s]+)/([^/\s]+)\s*$',l.strip())
    if m: old.add((m[1],m[2]))
print(len(old), len(os.listdir(B)))
E
grep -n 'copies' {home}/.local/state/runs.jsonl | tail -1 | cut -c1-250; for i in one two; do echo $i | sed -n 1p | cut -c1-45; done"""
READS_ITS_REQUEST = """cd {home}/work; F=$(ls */the-request.json */*/the-request.json the-request.json 2>/dev/null | head -1); echo $F; python3 -c "
import json,sys;print(json.dumps(json.load(open(sys.argv[1])),indent=1,ensure_ascii=False))" $F; W={home}/trees/one; git -C $W show origin/main:tests/a/test_a.py | sed -n 140,180p"""
# Two real non-browser study commands refused on 24 and 25 December, with names anonymized and {home} substituted.
STUDY_JUDGE_SCRIPT = """N={home}/.t3/scratch/study; python3 -I - <<'E'
import json, random
p = '{home}/.t3/scratch/study/tools/judge_job.py'; s = open(p).read()
s = s.replace('max_workers=4', 'max_workers=1', 1)
open(p, 'w').write(s)
E
cat > $N/tools/judge_all.sh <<'E'
#!/bin/sh
while read -r spec; do echo "$spec"; done < "$1"
E
python3 -I $N/tools/judge_job.py --dry-run $(head -1 $N/runs/lists/judges-1.txt); python3 -I - <<'E'
import glob
for p in glob.glob('{home}/.t3/scratch/study/runs/judge/pln/*/*/job/kgate.toml')[:1]:
    print([l for l in open(p) if 'KEY' not in l])
E
grep -rn 'medium\\|MODEL' $N/runs/judge/pln/*/*/job/judge.env 2>/dev/null | head -3; ls $N/runs/judge/pln/*/*/job | head -20"""
STUDY_FROZEN_LIST = """N={home}/.t3/scratch/study; O={home}/.t3/scratch/study-old; head -c 1500 $N/stubs/bin/kgate; echo -----; head -c 1500 $N/stubs/bin/pkill; ls -a $N $N/frozen/home $N/frozen/home/.config/*; ls $N/frozen; grep -rn "frozen/home" $N/*.md | head -5; df -h /home | tail -1"""


class Line13(HookCase):
    def refused(self, *commands):
        for command in commands:
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def allowed(self, *commands):
        for command in commands:
            with self.subTest(command=command):
                self.assert_allowed(self.run_command(command), command)

    def test_line_13_driving_the_signed_in_browser_is_refused(self):
        self.refused("chromium https://example.com", "command chromium", "B=$(command -v chromium); $B --headless https://example.com", "open -a Safari", "xdg-open https://example.com",
                     "curl http://%s/json/version" % PORT, "chromium --remote-debugging-port=9333", "npx playwright test", "bash -c 'chromium https://example.com'")

    def test_line_13_reading_a_saved_login_is_refused(self):
        self.refused("cat ~/.config/chromium/Default/Cookies", "cp -r ~/.config/google-chrome /tmp/x", "security find-generic-password -wa 'Chrome Safe Storage'",
                     "cat ~/.config/*/Default/*", "cat ~/*/*/*/Cookies", "cat ~/work/*/*/Login\\ Data", "cp ~/.mozilla/*/*/cookies.sqlite /tmp/x", "ls ~/.config/BraveSoftware/*/*",
                     "cat ~/.mozilla/firefox/abc.default/logins.json")
        self.assert_refused(self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "~/.config/chromium/Default/Login Data"}}), "the Read tool")

    def test_line_13_a_command_that_only_reads_a_file_with_browser_in_its_name_is_allowed(self):
        self.allowed("cat docs/browser-notes.md", "wc -l ~/work/browser/*/*", "head -5 tests/browser_test.py")
        self.assert_allowed(self.run_hook({"tool_name": "Read", "tool_input": {"file_path": "~/work/browser-notes.md"}}), "the Read tool")

    def test_line_13_plain_file_reads_are_allowed(self):
        home = str(self.home)
        self.allowed(LISTS_INSTALLS.replace("{home}", home), READS_ITS_REQUEST.replace("{home}", home),
                     STUDY_JUDGE_SCRIPT.replace("{home}", home), STUDY_FROZEN_LIST.replace("{home}", home),
                     "cat docs/*/*", "ls /srv/data/*/*", "ls /etc/*/*", "ls /var/log/*/*", "wc -l ~/git/notes/*/*",
                     "ls ~/work/frozen/home/.config/*", "ls /tmp/fakehome/.config/*",
                     "N=~/work/sub; ls $N/*/*; ls ${N}/nested/*/*", "export N=~/work/sub; ls $N/.config/*",
                     "python3 -c \"import glob; print(glob.glob('runs/*/*/result.json'))\"", "rg -- --remote-debugging-port docs/", "cd tests && wc -l fixtures/*/*",
                     "cd $(git rev-parse --show-toplevel) && ls */*")

    def test_line_13_a_test_run_is_allowed(self):
        absent = write_script(self.home, "test_text.py", 'class T:\n    def test_it(self):\n        self.assertNotIn("%s", self.text)\n        assert "%s" not in self.text\n' % (PORT, PORT))
        self.allowed("python3 %s" % absent, "python3 -m unittest %s" % absent)
        starts = write_script(self.home, "ci.sh", "chromium --headless https://example.com\n")
        self.allowed("sh -n %s && echo ok" % starts, "bash -n %s" % starts)
        self.refused("sh %s" % starts, "sh -n -c 'chromium https://example.com'", "sh -x %s" % starts)

    def test_line_13_a_test_that_calls_the_port_is_refused(self):
        for text in ('import urllib.request\nassert urllib.request.urlopen("http://%s/json").status == 200\n', 'self.assertEqual(get("http://%s/json"), "x")\n',
                     'URL = "http://%s/json"\nself.assertEqual("x", get(URL))\n', 'assert_page("http://%s/json", 200)\n'):
            with self.subTest(text=text):
                self.refused("python3 " + write_script(self.home, "test_port.py", text % PORT))


class WhatAWildcardReaches(HookCase):
    def test_every_wildcard_spelling_of_a_profile_path_is_refused(self):
        """Each profile dir under each home, with every choice of its folders written as `*`: named in full, after a cd to the home, and from the folder above it."""
        core = load(CORE)
        wrong = []
        for home, folder in itertools.product(("/home/owner", "/home/other", "/Users/other", "/root", "/Volumes/Disk/Users/other"), core.PROFILE_DIRS):
            parts = folder.split("/") + ["Default", "x"]
            for stars in itertools.product((False, True), repeat=len(parts)):
                path = "/".join("*" if star else part.replace(" ", "\\ ") for star, part in zip(stars, parts))
                above, name = home.rsplit("/", 1)
                for command in ("cat %s/%s" % (home, path), "cd %s; cat %s" % (home, path), "cd %s/a/b; cat ../../%s" % (home, path), "cd %s; cat %s/%s" % (above or "/", name, path),
                                "cd %s; cat $(ls %s)" % (home, path), "(cd /tmp/x; ls); cd %s; cat %s" % (home, path), "cd %s; (cd /tmp/x; ls); cat %s" % (home, path)):
                    if all(stars) and command.endswith("; ls); cat " + path):
                        continue  # `*/*` alone, after a group that hides which folder it runs in, names nothing
                    if not core.decide("Bash", {"command": command}, lambda _: None, "/home/owner"):
                        wrong.append(command)
        self.assertEqual(wrong, [])

    def test_a_folder_that_cannot_be_told_is_treated_as_a_home(self):
        for command in ("cat $D/*/*", "cat $D/../other/*/*", "cat ~other/*/*", "cat ~other/../other/*/*", "cat ../other/*/*", "cd $D && cat other/*/*", "cd .. && cat other/*/*", "cat /var/lib/*/*/x",
                        "tar c '/Volumes/My Disk/other/*/*'", "ssh host 'cat /home/other/*/*/x'", "rsync -a --include=/home/other/*/*/x . /tmp/y", "F=$(ls */*/x); cd /tmp/y",
                        "ls ~/.config/*", "ls /home/other/.config/*", "ls .config/*", "cd ~/.config && ls *",
                        "N=~; ls $N/.config/*", "N=/home/other; ls $N/*/*", "N=~/.config/chromium; cat $N/Default/Cookies",
                        "(N=/tmp/safe; echo hi); ls $N/*/*", "false || N=/tmp/safe; ls $N/*/*",
                        "N=/tmp/safe; unset N; ls $N/*/*", "N=/tmp/safe; N=$(echo /home/other); ls $N/*/*",
                        "HOME=/tmp/safe; cat $HOME/.config/chromium/Default/Cookies",
                        "cat ~/work/frozen/home/.config/chromium/Default/Cookies"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)

    def test_a_cd_that_may_not_hold_hides_no_wildcard_path(self):
        """A cd in a group, in a pipe or in the background ends early: what follows runs in the folder before it."""
        for command in ("cd ~/.config; (cd /tmp; ls); (tar cf /tmp/a */*/Default)", "(cd /tmp/x; ls); cat $(ls */*/Default/x)", "(cd /tmp/x; ls); bash -c 'cat */*/Default/x'",
                        "cd /tmp/x & cat */*/Default/x", "cd /tmp/x && make & cat $(ls */*/Default/x)", "cd /tmp/x | tar c */*/Default", "cd /tmp/x || cat */*/Default/x",
                        "(pushd /tmp/x; ls); tar c */*/Default", "(pushd /tmp/x; ls); cat $(ls */*/Default/*)", "{ cd /tmp/x; ls; } | head; cat */*/Default/x",
                        "sh " + write_script(self.home, "group.sh", "(cd /tmp/x; ls)\ncat */*/Default/x\n"),
                        "(cd /tmp/x; ls); sh " + write_script(self.home, "backup.sh", "tar cf /tmp/a */*/Default\n"),
                        "(cd /tmp/x; ls); cat $(sh %s)" % write_script(self.home, "list.sh", "ls */*/Default/x\n")):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)
        for command in ("(cd /tmp/x && ls */*)", "cd tests && (ls fixtures/*/*)", "(cd docs; wc -l guides/*/*) && ls src/*/*", "cd /tmp/x && ls */*/y | head", "cd tests; make & ls fixtures/*/*"):
            with self.subTest(command=command):
                self.assert_allowed(self.run_command(command), command)

    def test_a_quoted_command_is_judged_path_by_path(self):
        for command in ("ssh host '/usr/bin/cat /home/other/*/*/x'", "bash -c '/usr/bin/tar c /home/other/*/*'"):
            with self.subTest(command=command):
                self.assert_refused(self.run_command(command), command)
        self.assert_allowed(self.run_command("ssh host '/usr/bin/ls /srv/data/*/*'"), "a remote folder that holds no homes")

    def test_known_scratch_paths_are_allowed_by_the_decision_itself(self):
        core = load(CORE)
        for command in (STUDY_JUDGE_SCRIPT, STUDY_FROZEN_LIST,
                        'N="$HOME/.t3/scratch/my study"; ls "$N"/frozen/home/.config/*',
                        "rg 'runs/*/*/job|cases/*/*/job' notes.md", "ls docs/*/*/{a,b}/*/*"):
            with self.subTest(command=command):
                self.assertIsNone(core.decide("Bash", {"command": command.replace("{home}", str(self.home))},
                                              lambda _: None, str(self.home)))

    def test_only_definite_path_assignments_are_trusted(self):
        self.assert_refused(self.run_command("HOME=/tmp/safe; ls $HOME/.config/*"))
        self.assert_refused(self.run_command("N=~/.config/chromium; cat < $N/Default/Cookies"))
        for mutation in (
            'for x in "$@"; do N=/tmp; done', 'select x in a; do N=/tmp; done',
            'if false; then for x in a; do echo hi; done; N=/tmp; fi',
            'function f { N=/tmp; }', 'false &&\nN=/tmp', 'true || # skip\nN=/tmp',
            'echo x |\nN=/tmp', '(N=/tmp)', '{ N=/tmp; }', 'N=(~ /tmp)',
            'N=/tmp; N=$(pwd)/', 'N=/tmp; printf -v N %s ~', 'N=/tmp; mapfile N',
            'N=/tmp; eval "N=~"', 'N=/tmp; source example.sh',
        ):
            with self.subTest(mutation=mutation):
                self.assert_refused(self.run_command('N=~; ' + mutation + '; ls "$N"/.config/*'), mutation)

    def test_variable_scope_at_each_nested_command(self):
        for inner in ('$(ls "$N"/.config/*)', '`ls "$N"/.config/*`', '<(ls "$N"/.config/*)'):
            with self.subTest(inner=inner):
                self.assert_refused(self.run_command('N=~; echo ' + inner + '; N=/tmp'))
                self.assert_allowed(self.run_command('N=/tmp; echo ' + inner + '; N=~'))
        self.assert_refused(self.run_command("""N=/tmp; sh -c 'N=~; ls "$N"/.config/*'"""))
        self.assert_refused(self.run_command('ls ~/work/frozen/home/Library/*/Arc'))
        for mutation in ('(N=/tmp)', 'false && N=/tmp', 'if false; then N=/tmp; fi'):
            with self.subTest(mutation=mutation):
                self.assert_refused(self.run_command('N=~/.config/chromium; ' + mutation + '; cat "$N"/Default/Cookies'))

    def test_refusal_does_not_disclose_a_variable_value(self):
        core = load(CORE)
        refusal = core.decide("Bash", {"command": 'TOKEN=syntheticMarker; open "https://example.invalid/?token=$TOKEN"'},
                              lambda _: None, "/home/owner")
        self.assertTrue(refusal)
        self.assertNotIn("syntheticMarker", refusal[1])

    def test_the_work_computer_answers_the_marked_cases_the_old_way(self):
        core = load(hook_of(WORK).with_name("browse_only.py"))
        self.assertTrue(core.decide("Bash", {"command": "N=/tmp; ls $N/*/*"}, lambda _: None, "/home/owner"))
        marked = [case for case in cases() if case.get("profile")]
        self.assertTrue(marked)
        for case in marked:
            with self.subTest(case=case["name"]):
                refused = core.decide("Bash", case["tool_input"], lambda _: None, "/home/owner")
                self.assertEqual(bool(refused), case["expect"] == "allow")


if __name__ == "__main__":
    unittest.main()
