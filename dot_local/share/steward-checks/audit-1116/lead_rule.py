"""The shared lead rule for the audit scripts: thread_seats.py of the auditing-obligations skill. The path is the same when installed and in the dotfiles source.

There is no copy here and no fallback: without that file a report would miss leads and still look right, so the script stops.
"""
import os
import sys


def rule_dir(audit_dir):
    """The folder that holds thread_seats.py, from the folder of the audit scripts. Stops the program when the file is not there."""
    folder = os.path.normpath(os.path.join(audit_dir, *[os.pardir] * 2, "agent-harness", "canonical", "skills", "auditing-obligations", "scripts"))
    if not os.path.isfile(os.path.join(folder, "thread_seats.py")):
        sys.exit("%s is missing: it holds the rule for which threads are leads. Apply the dotfiles to install the auditing-obligations skill." % os.path.join(folder, "thread_seats.py"))
    return folder


sys.dont_write_bytecode = True
sys.path.insert(0, rule_dir(os.path.dirname(os.path.abspath(__file__))))
from thread_seats import INSTANCE_SEAT, SEAT_WORDS, Seats  # noqa: E402,F401
