"""Zero-mock table tests for the pure core of `main-audit.py live-hash` (no I/O, no stand-ins).

Two-Lane rule (decision #6271): this is the pure lane; tests/main-audit/test_live_hash_journey.py is the real-caller lane.
"""

import glob
import hashlib
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
_spec = importlib.util.spec_from_file_location("main_audit", os.path.join(REPO, "scripts", "main-audit.py"))
ma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ma)


def h(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def repo_template_map():
    """The repo's files by source path, and .chezmoitemplates files also by bare name (what includeTemplate may name)."""
    tmpl = {}
    for f in glob.glob(os.path.join(REPO, ".chezmoitemplates", "*")):
        with open(f, encoding="utf-8", errors="replace") as fh:
            tmpl[os.path.basename(f)] = fh.read()
    # includeTemplate also names source-tree paths (e.g. "dot_local/.../profile-work.md"): map every file by its path.
    for root, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in (".git", "tests")]
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, REPO).replace(os.sep, "/")
            if rel.startswith(".chezmoitemplates/"):
                continue
            with open(full, encoding="utf-8", errors="replace") as fh:
                tmpl.setdefault(rel, fh.read())
    return tmpl


A, B = h("alpha\n"), h("beta\n")
F = ("file", A, False)
X = ("file", A, True)


class CompareTargets(unittest.TestCase):
    CASES = [
        ("equal", {".a": F}, {".a": F}, []),
        ("differs content", {".a": F}, {".a": ("file", B, False)}, [("differs", ".a")]),
        ("differs exec bit only", {".a": F}, {".a": X}, [("differs", ".a")]),
        ("missing", {".a": F}, {}, [("missing", ".a")]),
        ("type-changed file to link", {".a": F}, {".a": ("symlink", A, False)}, [("type-changed", ".a")]),
        ("type-changed link to file", {".a": ("symlink", A, False)}, {".a": F}, [("type-changed", ".a")]),
        ("type-changed dir at file target", {".a": F}, {".a": ("other", None, False)}, [("type-changed", ".a")]),
        ("symlink with changed target", {".l": ("symlink", A, False)}, {".l": ("symlink", B, False)}, [("differs", ".l")]),
        ("symlink equal", {".l": ("symlink", A, False)}, {".l": ("symlink", A, False)}, []),
        ("expected absent, live absent", {".gone": ("absent", None, False)}, {}, []),
        ("expected absent, live present", {".gone": ("absent", None, False)}, {".gone": F}, [("type-changed", ".gone")]),
        ("extra live file gives no finding", {".a": F}, {".a": F, ".extra": F}, []),
        ("ordering is by path", {".z": F, ".a": F, ".m": F}, {}, [("missing", ".a"), ("missing", ".m"), ("missing", ".z")]),
        ("mixed", {".a": F, ".b": F, ".c": ("symlink", A, False)},
         {".a": ("file", B, False), ".c": ("symlink", A, False)}, [("differs", ".a"), ("missing", ".b")]),
    ]

    def test_table(self):
        for name, expected, live, want in self.CASES:
            with self.subTest(name):
                self.assertEqual(ma.compare_targets(expected, live), want)


class SelectTargets(unittest.TestCase):
    def test_modify_and_create_are_left_out_only_by_basename_prefix(self):
        managed = {
            ".a": {"absolute": "/h/.a", "sourceRelative": "modify_dot_a"},
            ".b": {"absolute": "/h/.b", "sourceRelative": "private_modify_b"},
            ".c": {"absolute": "/h/.c", "sourceRelative": "create_dot_c"},
            ".d": {"absolute": "/h/.d", "sourceRelative": "dot_create_d"},
            ".e": {"absolute": "/h/.e", "sourceRelative": "dot_plain"},
            ".f": {"absolute": "/h/.f", "sourceRelative": "executable_dot_f"},
            ".g": {"absolute": "/h/.g", "sourceRelative": "symlink_dot_g"},
            "sub/modify_x": {"absolute": "/h/sub/x", "sourceRelative": "sub/modify_x"},
        }
        self.assertEqual(ma.select_targets(managed), ["/h/.b", "/h/.d", "/h/.e", "/h/.f", "/h/.g"])


class RunsCommand(unittest.TestCase):
    TRUE = [
        '{{ output "cat" }}', '{{ output $cmd }}', '{{ output (list "a") }}', '{{ $x | onepasswordRead }}',
        '{{ (secretJSON "k").v }}', '{{- output "a" -}}', '{{ outputList "a" }}', '{{ passFields "p" }}',
        '{{ passRaw "p" }}', '{{ keyring "s" "k" }}', '{{ protonPassJSON "p" }}', '{{ decrypt "x" }}',
        '{{ ioreg }}', '{{ gitHubLatestRelease "o" }}', '{{ newFunc "x" }}',
        '{{ pass "p" }}', '{{ passhole "p" }}', '{{ onepassword "x" }}', '{{ secret "x" }}', '{{ bitwarden "x" }}',
        '{{ keepassxc "x" }}', '{{ gopass "x" }}', '{{ vault "x" }}', '{{ lastpass "x" }}', '{{ doppler "x" }}',
        '{{ ejsonDecrypt "x" }}', '{{ hcpVaultSecret "x" }}', '{{ keeper "x" }}', '{{ rbw "x" }}',
        '{{ dashlanePassword "x" }}', '{{ azureKeyVaultSecret "x" }}', '{{ awsSecretsManager "x" }}',
        '{{ includeTemplate $name . }}', '{{ template $n . }}', '{{ includeTemplate (print "a" "b") . }}',
        '{{ includeTemplate .name . }}', '{{ includeTemplate "missing" . }}', '{{ template "missing" }}',
    ]
    TRUE_WITH_TEMPLATES = [
        ("nested", '{{ template "a" }}', {"a": '{{ template "b" }}', "b": '{{ output "x" }}'}),
        ("cycle ends true", '{{ template "a" }}', {"a": '{{ template "b" }}', "b": '{{ template "a" }}{{ output "x" }}'}),
    ]

    def test_true_rows(self):
        for text in self.TRUE:
            with self.subTest(text):
                self.assertTrue(ma.runs_command(text, {}))

    def test_true_rows_with_templates(self):
        for name, text, tmpl in self.TRUE_WITH_TEMPLATES:
            with self.subTest(name):
                self.assertTrue(ma.runs_command(text, tmpl))

    def test_encrypted_source_is_true(self):
        self.assertTrue(ma.runs_command("plain text", {}, basename="encrypted_dot_x.tmpl"))
        self.assertTrue(ma.runs_command("plain text", {}, basename="private_encrypted_dot_x"))

    def test_false_rows(self):
        self.assertFalse(ma.runs_command('"output": 3', {}))
        self.assertFalse(ma.runs_command('{{/* output "x" */}}', {}))
        self.assertFalse(ma.runs_command('{{ default "/run/secrets/x" .k }}', {}))
        self.assertFalse(ma.runs_command("{{ .output }}", {}))
        self.assertFalse(ma.runs_command("{{ $output := 1 }}", {}))
        self.assertFalse(ma.runs_command('{{ "pass" }}', {}))
        self.assertFalse(ma.runs_command('{{ stat "/x" }}', {}))
        self.assertFalse(ma.runs_command('{{ glob "*" }}', {}))
        self.assertFalse(ma.runs_command('{{ include "x" }}', {}))

    def test_real_near_miss_templates_are_false(self):
        tmpl = repo_template_map()
        for name in ("container", "t3_adapter_seats"):
            with self.subTest(name):
                self.assertFalse(ma.runs_command(tmpl[name], tmpl), name)

    def test_safe_template_names_are_false(self):
        tmpl = {"a": "hello {{ .chezmoi.homeDir }}"}
        self.assertFalse(ma.runs_command('{{ includeTemplate "a" . }}', tmpl))
        self.assertFalse(ma.runs_command('{{ define "x" }}ok{{ end }}{{ template "x" }}', {}))

    def test_comment_with_action_inside_is_text(self):
        # A `}}` inside a comment does not end the action (as in Go's lexer); the comment's prose is not code.
        self.assertFalse(ma.runs_command('{{- /* see {{ output "x" }} here */ -}}', {}))

    def test_quoted_delimiter_does_not_end_an_action(self):
        self.assertFalse(ma.runs_command('{{ without .path "{{ env.HOME }}/bin" }}', {}))
        self.assertFalse(ma.runs_command('{{ $_ := unset . "path" }}', {}))
        for literal in ('"}}"', '`}}`'):
            with self.subTest(literal=literal):
                self.assertTrue(ma.runs_command('{{ print ' + literal + ' (output "x") }}', {}))
        self.assertTrue(ma.runs_command('{{ env "HOME" }}', {}))
        self.assertTrue(ma.runs_command('{{ print "}}"', {}))

    def test_repo_templates_are_rendered_or_in_the_expected_skip_list(self):
        """Every template in the repo is rendered or in the expected skipped list, so SAFE cannot miss a
        read-only function a template uses, nor let a new command function through unnoticed."""
        tmpl = repo_template_map()
        skipped = set()
        for rel, text in tmpl.items():
            if not rel.endswith(".tmpl") or rel.startswith(".chezmoitemplates/"):
                continue
            if ma.runs_command(text, tmpl, os.path.basename(rel)):
                skipped.add(rel)
        # Targets only: run_ scripts, modify_ and create_ are not dumped by the check (see select_targets).
        targets = {r for r in skipped if not any(part.startswith(("run_", "modify_", "create_"))
                                                 for part in r.split("/"))}
        # Keep this list in step with docs/main-audit.md ("Expected skipped").
        expected = {
            "dot_pi/private_agent/private_models.json.tmpl",
            "dot_pi/private_agent/private_pi-sub-bar-settings.json.tmpl",
        }
        self.assertEqual(sorted(targets - expected), [], "new template skipped: review it, or name it in the list")
        self.assertTrue(expected <= targets, "an expected skipped template is no longer skipped; update the list")


class ExpectedEntry(unittest.TestCase):
    def test_table(self):
        self.assertEqual(ma.expected_entry({"type": "file", "contents": "x", "perm": 0o755}), ("file", h("x"), True))
        self.assertEqual(ma.expected_entry({"type": "file", "contents": "x", "perm": 0o644}), ("file", h("x"), False))
        self.assertEqual(ma.expected_entry({"type": "symlink", "linkname": "t"}), ("symlink", h("t"), False))
        self.assertEqual(ma.expected_entry({"type": "remove"}), ("absent", None, False))
        self.assertEqual(ma.expected_entry({"type": "dir", "name": "d"}), ma.UNKNOWN)
        self.assertEqual(ma.expected_entry({"type": "script", "name": "s"}), ma.UNKNOWN)
        self.assertEqual(ma.expected_entry({"type": "new-thing"}), ma.UNKNOWN)
        self.assertEqual(ma.expected_entry({"type": "file", "contents": "bad\ufffd", "perm": 0o644}), ma.NEEDS_RAW)


class ResolveOmitted(unittest.TestCase):
    def test_table(self):
        absent = ("absent", None, False)
        self.assertEqual(ma.resolve_omitted(0, b"", "dot_empty.tmpl"), absent)
        self.assertEqual(ma.resolve_omitted(0, b"", "private_dot_x.tmpl"), absent)
        self.assertEqual(ma.resolve_omitted(0, b"", "empty_dot_x"), ma.UNKNOWN)
        self.assertEqual(ma.resolve_omitted(0, b"", "private_empty_dot_x"), ma.UNKNOWN)
        self.assertEqual(ma.resolve_omitted(0, b"not empty", "dot_x.tmpl"), ma.UNKNOWN)
        self.assertEqual(ma.resolve_omitted(0, b"\n", "symlink_dot_x.tmpl"), ma.UNKNOWN)
        self.assertEqual(ma.resolve_omitted(1, b"", "dot_empty.tmpl"), ma.UNKNOWN)


class LiveHashExit(unittest.TestCase):
    E = {".a": F}
    REVIEWED = sorted(ma.EXPECTED_SKIPPED)   # home-relative names, as live_hash_run passes them

    def test_table(self):
        drift = [("differs", ".a")]
        reviewed = self.REVIEWED
        cases = [
            ("empty expected", {}, [], [], [], (2, "empty-expected")),
            ("no drift plus unreadable", self.E, [], ["/h/.a"], [], (2, "unreadable")),
            ("no drift, one unreviewed skipped", self.E, [], [], [".cmd"], (2, "skipped")),
            ("drift plus unreadable", self.E, drift, ["/h/.a"], [], (1, "unreadable")),
            ("drift plus unreviewed skipped", self.E, drift, [], [".cmd"], (1, "skipped")),
            ("drift only", self.E, drift, [], [], (1, None)),
            ("nothing", self.E, [], [], [], (0, None)),
            # The owner ruling: skipped <= EXPECTED_SKIPPED exits 0 when nothing drifted or failed.
            ("exactly the expected set", self.E, [], [], reviewed, (0, None)),
            ("a subset of the expected set", self.E, [], [], reviewed[:1], (0, None)),
            ("expected set plus one extra", self.E, [], [], reviewed + [".cmd"], (2, "skipped")),
            ("expected set plus drift", self.E, drift, [], reviewed, (1, None)),
            ("expected set plus drift and an extra skip", self.E, drift, [], reviewed + [".cmd"], (1, "skipped")),
            ("expected set plus unreadable", self.E, [], ["/h/.a"], reviewed, (2, "unreadable")),
        ]
        for name, expected, findings, unreadable, skipped, want in cases:
            with self.subTest(name):
                code, error = ma.live_hash_exit(expected, findings, unreadable, skipped)
                self.assertEqual(code, want[0])
                self.assertEqual(None if error is None else error["stage"], want[1])

    def test_expected_set_is_the_two_reviewed_targets(self):
        self.assertEqual(ma.EXPECTED_SKIPPED, frozenset({
            ".pi/agent/models.json", ".pi/agent/pi-sub-bar-settings.json",
        }))


class HomeKey(unittest.TestCase):
    def test_table(self):
        self.assertEqual(ma.home_key("/h/.pi/agent/models.json", "/h"), ".pi/agent/models.json")
        self.assertEqual(ma.home_key("/h/.a", "/h/"), ".a")
        self.assertEqual(ma.home_key("/elsewhere/.a", "/h"), "../elsewhere/.a")


class AttrPrefixes(unittest.TestCase):
    def test_table(self):
        self.assertEqual(ma.attr_prefixes("private_empty_dot_x"), ["private_", "empty_"])
        self.assertEqual(ma.attr_prefixes("dot_empty.tmpl"), [])
        self.assertEqual(ma.attr_prefixes("encrypted_private_dot_x"), ["encrypted_", "private_"])


if __name__ == "__main__":
    unittest.main()
