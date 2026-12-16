#!/usr/bin/env python3
"""Run one command as a kgate proof through the same host path the workflow uses, minus the workflow. The lead runs it for the PR 2b proof jobs.

    python3 tests/suite-receipt/kgate_proof_launch.py [--suite NAME] [--cpu N] [--state-dir DIR] [--print-binding] -- CMD [ARGS ...]

Run it from a clean checkout of the PR head. It reads the installed tools (the paths the workflow reads), writes a schema-1 binding for CMD,
and runs the checked wrapper (the exact text of pinnedWrapper() in suite-proof.ts) with that binding. It prints the wrapper's OBL-RESULT line
and exits with the wrapper's code. --print-binding prints the binding and the wrapper's arguments and starts nothing.
This file is not a test: its name does not start with test_, so discovery skips it. It starts a kgate pod when run, so run it only in a slot.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TS = REPO / "dot_local/share/agent-harness/workflow_clients/suite-proof.ts"
LOADER = REPO / "tests/t3-workflows/ts_loader.js"
SCHEMA = 1
AUTHOR = "pr2b-kgate-proof"
# Loads suite-proof.ts with the repo's loader and prints the checked wrapper's text, the bytes the workflow runs.
WRAPPER_NODE = r"""
const { loadTs } = require(process.argv[1]);
process.stdout.write(loadTs(process.argv[2]).pinnedWrapper());
"""


def sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def installed_tools():
    """The same four paths as suite-proof.ts installedTools()."""
    root = Path.home() / ".local"
    kernel = root / "share" / "agent-harness" / "obligation_kernel"
    return {"wrapper": kernel / "proof_receipt.py", "helper": root / "bin" / "suite-receipt", "kgate": root / "bin" / "kgate",
            "runner": kernel / "proof_run.py"}


def git(*args):
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        sys.exit("kgate_proof_launch: git %s failed: %s" % (" ".join(args), done.stderr.strip()))
    return done.stdout.strip()


def checkout(base_rev):
    """(head, base) of a clean checkout of the PR head, with base an ancestor of head. Anything else is refused, as the workflow refuses it."""
    top = git("rev-parse", "--show-toplevel")
    if os.path.realpath(top) != os.path.realpath(os.getcwd()):
        sys.exit("kgate_proof_launch: run from the root of the checkout (%s)" % top)
    if git("status", "--porcelain=v1", "--untracked-files=normal"):
        sys.exit("kgate_proof_launch: the checkout is not clean; commit or remove its changes first")
    head = git("rev-parse", "--verify", "HEAD^{commit}")
    base = git("rev-parse", "--verify", base_rev + "^{commit}")
    if subprocess.run(["git", "merge-base", "--is-ancestor", base, head], check=False).returncode != 0:
        sys.exit("kgate_proof_launch: %s is not an ancestor of HEAD" % base_rev)
    return head, base


def wrapper_text():
    done = subprocess.run(["node", "-e", WRAPPER_NODE, str(LOADER), str(TS)], capture_output=True, text=True, check=False, timeout=120)
    if done.returncode != 0:
        sys.exit("kgate_proof_launch: cannot load suite-proof.ts: " + done.stderr.strip())
    return done.stdout


def binding_for(suite, argv, head, base, tools):
    """The schema-1 binding: exactly the keys OBL_KEYS names in proof_receipt.py."""
    digests = {name: sha256_file(path) for name, path in tools.items()}
    return {
        "schema": SCHEMA, "suite": suite, "argv": argv, "head": head, "base": base, "author": AUTHOR, "producer": AUTHOR,
        "coverage": [suite], "watches": [], "env": {},
        "runner_sha256": digests["runner"], "wrapper_sha256": digests["wrapper"], "helper_sha256": digests["helper"],
        "kgate_sha256": digests["kgate"],
    }


def main():
    parser = argparse.ArgumentParser(description="Run one command as a kgate proof through the checked wrapper.")
    parser.add_argument("--suite", default="pr2b-proof", help="the proof's suite name (the binding's suite and coverage)")
    parser.add_argument("--cpu", type=int, default=4, help="CPUs for the kgate pod")
    parser.add_argument("--base", default="main", help="the revision the head must descend from")
    parser.add_argument("--state-dir", help="a folder for the receipt cache and log; kgate's own state stays the real one (through a symlink)")
    parser.add_argument("--print-binding", action="store_true", help="print the binding and the wrapper arguments, and start nothing")
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        parser.error("give the command after --")
    if args.cpu < 1:
        parser.error("--cpu must be at least 1")

    head, base = checkout(args.base)
    tools = installed_tools()
    argv = ["kgate", "--cpu", str(args.cpu), "--", *cmd]
    binding = binding_for(args.suite, argv, head, base, tools)
    binding_dir = tempfile.mkdtemp(prefix="pr2b-binding-")
    binding_path = os.path.join(binding_dir, "binding.json")
    with open(binding_path, "w", encoding="utf-8") as f:
        json.dump(binding, f, sort_keys=True)
    wrapper_args = [sha256_file(tools["wrapper"]), str(tools["wrapper"]), sha256_file(tools["helper"]), "--suite", args.suite, "--", *argv]

    if args.print_binding:
        print(json.dumps({"binding_file": binding_path, "binding": binding, "wrapper_args": wrapper_args}, indent=2, sort_keys=True))
        return 0

    env = dict(os.environ, SUITE_RECEIPT_SKIP_PARSER="declared", SUITE_RECEIPT_OBL_INPUT=binding_path, SUITE_RECEIPT_RUN=uuid.uuid4().hex)
    if args.state_dir:
        state = Path(args.state_dir)
        real_kgate = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "kgate"
        real_kgate.mkdir(parents=True, exist_ok=True)
        state.mkdir(parents=True, exist_ok=True)
        os.symlink(real_kgate, state / "kgate")   # kgate's job registry, alive lock and log stay the real ones
        env["XDG_STATE_HOME"] = str(state)
    done = subprocess.run([sys.executable, "-I", "-c", wrapper_text(), *wrapper_args], env=env, cwd=os.getcwd(), stdin=subprocess.DEVNULL, check=False)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main())
