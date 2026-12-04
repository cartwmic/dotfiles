"""The scanner against a real shell. shell_corpus.json holds texts that put a launch, automation, debug-port or
tamper command in every syntactic position a shell allows. Each "refuse" text ran its command under real bash or zsh
(stub programs that only log, sandboxed, in a Reviewer-seat differential test) and the guard must refuse it; each
"allow" text is ordinary work the guard must allow. Texts the guard still misses are not listed: brace and parameter
expansion, aliases and `$VAR` names built at run time, and a few zsh-only forms are the README's accepted limits."""
import importlib.util
import json
import unittest
from pathlib import Path

from _runner import CORE

CORPUS = Path(__file__).with_name("shell_corpus.json")


def load_core():
    spec = importlib.util.spec_from_file_location("browse_only_core", CORE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ShellCorpus(unittest.TestCase):

    def test_every_text_is_judged_as_a_shell_would_run_it(self):
        core = load_core()
        corpus = json.loads(CORPUS.read_text())
        self.assertGreater(len(corpus), 800, "the corpus shrank")
        wrong = []
        for expect, text in corpus:
            refused = core.decide("Bash", {"command": text}, lambda path: None, "/home/x") is not None
            if refused != (expect == "refuse"):
                wrong.append((expect, text))
        self.assertEqual(wrong, [], "%d texts judged the wrong way" % len(wrong))


if __name__ == "__main__":
    unittest.main()
