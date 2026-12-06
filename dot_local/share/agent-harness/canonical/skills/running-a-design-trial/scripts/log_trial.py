#!/usr/bin/env python3
"""Record the numbers of one design trial in the skill's log, once the trial is over (or the owner has answered).

Usage: log_trial.py --skills-found N --designers-started N --designers-finished N --designers-passed N
                    --interaction free|assigned --picked yes|no|pending [--minutes M ...]
`--minutes` is given once per designer that finished: how long that designer took, in minutes. `--designers-passed` is how many delivered
designs passed `check_design.py`. `--picked` says whether the owner chose one design. The line goes to
${XDG_STATE_HOME:-~/.local/state}/running-a-design-trial/log.jsonl, next to the lines the other scripts leave, and is printed back as one
summary line. Refuses numbers that cannot be true (more finished than started, more passed than finished, a minutes list longer than the
finished count).
Exit codes: 0 recorded; 2 refused (a missing option or numbers that cannot be true).
"""
import argparse
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = not sys.pycache_prefix
from logged import logged  # noqa: E402
from refuse import ReasonParser  # noqa: E402


def cli(argv, stats):
    ap = ReasonParser(stats, prog="log_trial.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("skills-found", "designers-started", "designers-finished", "designers-passed"):
        ap.add_argument("--" + name, type=int, required=True)
    ap.add_argument("--interaction", choices=["free", "assigned"], required=True)
    ap.add_argument("--picked", choices=["yes", "no", "pending"], required=True)
    ap.add_argument("--minutes", type=float, action="append", default=[])
    a = ap.parse_args(argv)

    def refuse(why):
        stats["reason"] = why
        print("log_trial.py: " + why, file=sys.stderr)
        return 2

    if min(a.skills_found, a.designers_started, a.designers_finished, a.designers_passed) < 0 or any(m < 0 for m in a.minutes):
        return refuse("a count or a number of minutes is negative")
    if a.designers_finished > a.designers_started:
        return refuse("more designers finished than started")
    if a.designers_passed > a.designers_finished:
        return refuse("more designs passed the check than were delivered")
    if len(a.minutes) > a.designers_finished:
        return refuse("more minutes given than designers finished")
    stats.update(skills_found=a.skills_found, designers_started=a.designers_started, designers_finished=a.designers_finished,
                 designers_passed=a.designers_passed, interaction=a.interaction, picked=a.picked, minutes=a.minutes)
    median = f", median {statistics.median(a.minutes):g} minutes" if a.minutes else ""
    print(f"trial: {a.skills_found} skills found; {a.designers_started} designers started, {a.designers_finished} finished, "
          f"{a.designers_passed} passed the check{median}; interaction {a.interaction}; owner picked: {a.picked}")
    return 0


if __name__ == "__main__":
    sys.exit(logged("log_trial.py", "trial", cli, sys.argv[1:]))
