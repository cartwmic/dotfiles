"""log_trial.py as a caller meets it: it records one trial's numbers and refuses numbers that cannot be true.

Run: python3 -m unittest discover -s tests/running-a-design-trial -p 'test_log_trial.py'
"""
import support  # first: keeps the run out of the real logs
import unittest

GOOD = ["--skills-found", "9", "--designers-started", "5", "--designers-finished", "5", "--designers-passed", "5",
        "--interaction", "free", "--picked", "yes", "--minutes", "12", "--minutes", "20", "--minutes", "16"]


def with_(*pairs):
    args = list(GOOD)
    for flag, value in pairs:
        i = args.index(flag)
        args[i + 1] = value
    return args


class LogTrialTest(unittest.TestCase):
    def test_a_trial_is_recorded_with_its_numbers_and_summed_up_in_one_line(self):
        before = len(support.log_lines())
        r = support.run("log_trial.py", *GOOD)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "trial: 9 skills found; 5 designers started, 5 finished, 5 passed the check, median 16 minutes; interaction free; owner picked: yes")
        line = support.log_lines()[before:][0]
        self.assertEqual((line["action"], line["outcome"], line["skills_found"], line["designers_passed"], line["minutes"], line["picked"]),
                         ("trial", "ok", 9, 5, [12.0, 20.0, 16.0], "yes"))

    def test_numbers_that_cannot_be_true_are_refused_and_logged_as_refused(self):
        cases = [("more finished than started", with_(("--designers-finished", "6"))),
                 ("more passed than finished", with_(("--designers-passed", "6"))),
                 ("a negative count", with_(("--skills-found", "-1"))),
                 ("more minutes than finished designers", with_(("--designers-finished", "2"), ("--designers-passed", "2")))]
        for name, args in cases:
            with self.subTest(name):
                before = len(support.log_lines())
                r = support.run("log_trial.py", *args)
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertEqual([l["outcome"] for l in support.log_lines()[before:]], ["refused"])


if __name__ == "__main__":
    unittest.main()
