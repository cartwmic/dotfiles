"""No internal value in the committed NAS-backup files (docs/mac-backup.md): not an address, host name, vault or item id, storage path, folder of this machine,
or the NAS login. This tests shapes, never values (this repo is public, so no value may sit in a test either); every shape has a built-in negative control.

Scope: the stack's source files, its four units, the load script, the gate template, the docs, and the `.chezmoiignore` block.
Left out of the classes of dot_local/share/agent-harness/public-text-classes.json.tmpl on purpose:
  - `session folder` matches `.local/share/coordinator`, which the backup legitimately names (it backs that folder up);
  - `ledger or rule id` is for commit and PR text, not files.
It also checks every line of ~/.config/public-text-check/terms against the files when that file exists (never prints a term; skipped otherwise: a bonus, not the proof).
Run: python3 -m unittest discover -s tests/mac-backup
"""
import json
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import public_text_table  # noqa: E402

CLASSES = {c["name"]: re.compile(c["pattern"], re.M) for c in json.loads(public_text_table.render())["classes"]}
USED = ("home path", "private address", "internal host name", "email address or secret reference")
SHAPES = {
    "ipv4 address": re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b"),
    "op:// reference with a literal vault or item": re.compile(r"op://(?![<{])\S"),
    "26-character id": re.compile(r"\b(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{26}\b"),
    "mount or volume path": re.compile(r"/mnt/|/Volumes/"),
    "cluster data path": re.compile(r"\bdata/(?:media|applications|actual-budget)\b"),
}
# per-file rules: a login must be a template expression, never a literal
LINE_RULES = {
    "executable_rustic.toml.tmpl": ("rustic user line is not a template expression", re.compile(r'^user\s*=\s*"(?!\{\{)', re.M)),
    "ssh_config.tmpl": ("ssh User line is not a template expression", re.compile(r"^\s*User\s+(?!\{\{)\S", re.M)),
    "executable_mac_backup.py": ("literal -l <login> in a regex", re.compile(r"-S .*-l [A-Za-z0-9]")),
}


def findings(name, text):
    out = []
    for cname in USED:
        for m in CLASSES[cname].finditer(text):
            out.append((cname, m.start()))
    for sname, rx in SHAPES.items():
        for m in rx.finditer(text):
            out.append((sname, m.start()))
    if name in LINE_RULES:
        label, rx = LINE_RULES[name]
        for m in rx.finditer(text):
            out.append((label, m.start()))
    return out


def stack_files():
    paths = [p for p in (REPO / "dot_local/share/mac-backup").iterdir() if p.is_file()]
    paths += sorted((REPO / "dot_config/systemd/user").glob("mac-backup*"))
    paths += [REPO / "run_onchange_after_95_mac_backup_systemd.sh.tmpl", REPO / ".chezmoitemplates/mac_backup_config"]
    paths += [REPO / "docs/mac-backup.md", *sorted((REPO / "docs/mac-backup").iterdir())]
    return paths


def ignore_block():
    text = (REPO / ".chezmoiignore").read_text()
    start = text.index('{{- if ne (includeTemplate "mac_backup_config" .) "true" }}')
    return text[start:text.index("{{- end }}", start)]


class NoInternalValuesTest(unittest.TestCase):
    def test_the_files_exist(self):
        for p in stack_files():
            self.assertTrue(p.is_file(), p)
        names = {p.name for p in stack_files()}
        for n in ("executable_mac_backup.py", "executable_rustic.toml.tmpl", "ssh_config.tmpl", "settings.json.tmpl", "mac-backup.timer", "mac-backup.service", "mac-backup.md"):
            self.assertIn(n, names)

    def test_no_internal_value_shapes_in_the_stack(self):
        for p in stack_files():
            text = p.read_text()
            got = findings(p.name, text)
            self.assertEqual([(c, text.count("\n", 0, i) + 1) for c, i in got], [], "%s: a shape of an internal value (class, line)" % p.relative_to(REPO))

    def test_no_internal_value_shapes_in_the_ignore_block(self):
        block = ignore_block()
        self.assertEqual(findings(".chezmoiignore", block), [])
        self.assertIn(".local/share/mac-backup", block)

    def test_the_local_terms_file_matches_nothing(self):
        terms = Path.home() / ".config/public-text-check/terms"
        if not terms.exists():
            self.skipTest("no local terms file")
        patterns = [l.strip() for l in terms.read_text().splitlines() if l.strip() and not l.startswith("#")]
        for p in stack_files():
            text = p.read_text()
            for i, term in enumerate(patterns):
                try:
                    hit = re.search(term, text, re.I)
                except re.error:
                    hit = term.lower() in text.lower()
                self.assertFalse(hit, "%s matches local term #%d" % (p.relative_to(REPO), i))

    def test_the_login_lines_are_template_expressions(self):
        self.assertIn('user = "{{ .macBackup.nasUser }}"', (REPO / "dot_local/share/mac-backup/executable_rustic.toml.tmpl").read_text())
        self.assertIn("User {{ .macBackup.nasUser }}", (REPO / "dot_local/share/mac-backup/ssh_config.tmpl").read_text())

    # --- negative controls: each shape finds a made-up sample (documentation-range address, made-up ids), so the checks above cannot pass by matching nothing
    def test_each_shape_finds_its_bad_sample(self):
        cases = [
            ("x.txt", "endpoint = ssh://192.0.2.10", "ipv4 address"),
            ("x.txt", "endpoint = ssh://10.9.8.7", "private address"),
            ("x.txt", "OP = op://vault/item", "op:// reference with a literal vault or item"),
            ("x.txt", "id abcdefghij0123456789abcdef", "26-character id"),
            ("x.txt", "root = /mnt/pool/x", "mount or volume path"),
            ("x.txt", "p = /Volumes/Disk/x", "mount or volume path"),
            ("x.txt", "p = data/media/backup", "cluster data path"),
            ("x.txt", "p = /home/someone/x", "home path"),
            ("x.txt", "u = https://ntfy.lab.internal.example.org/t", "internal host name"),
            ("executable_rustic.toml.tmpl", 'user = "literal"\n', "rustic user line is not a template expression"),
            ("ssh_config.tmpl", "    User literal\n", "ssh User line is not a template expression"),
            ("executable_mac_backup.py", "re.match(r'(\\d+) .* -S (\\S+)/master -M .* -l literal\\b', line)", "literal -l <login> in a regex"),
        ]
        for name, text, label in cases:
            self.assertIn(label, {c for c, _ in findings(name, text)}, text)

    def test_the_good_forms_pass(self):
        self.assertEqual(findings("executable_rustic.toml.tmpl", 'user = "{{ .macBackup.nasUser }}"\nroot = "{{ .macBackup.nasRoot }}"\n'), [])
        self.assertEqual(findings("ssh_config.tmpl", "    User {{ .macBackup.nasUser }}\n"), [])
        self.assertEqual(findings("x.md", "opItem is op://<vault>/<item>; the host is <nasHost>; 127.0.0.1 and 0.0.0.0 are fine\n"), [])


if __name__ == "__main__":
    unittest.main()
