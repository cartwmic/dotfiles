"""Compare the installed command with its fallback in an isolated fleet fixture."""
import difflib
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
from time import perf_counter_ns

from test_fleet_view import CheckIn, NOW, ROOT, SCRIPT, gate_entry, card_entry


def compare(case, binary, pairs):
    case.busy_day()
    case.oi["json"]["stdout"] = json.dumps([
        gate_entry("g", "ask", "Plant now?", folded=["folded"]),
        card_entry("folded", "Plant now?"),
        card_entry("card", "garden: Water tonight?", recommendation="Yes."),
    ])
    fixture = Path(__file__).with_name("fleet_sources_fixture.py")
    install = case.dir / "installed"
    commands = install / "bin"
    commands.mkdir(parents=True)
    (install / "share").symlink_to(ROOT / "dot_local/share", target_is_directory=True)
    command = commands / "fleet-view"
    shutil.copyfile(SCRIPT, command)
    command.chmod(0o755)
    (commands / "blood-exec").symlink_to(ROOT / "dot_local/bin/executable_blood-exec")
    native = install / ".native"
    native.mkdir()
    (native / "fleet-view").symlink_to(binary)
    stamps = install / "expected.txt"
    stamps.write_text("fixture fleet-view\n")
    (native / ".fleet-view.stamp").write_text("fixture\n")
    env = case.env(HOME=str(install), FLEET_VIEW_OWNER_CONTEXT="0", BLOOD_INSTALL_NATIVE=str(native),
                   BLOOD_EXPECTED_STAMPS=str(stamps), FLEET_VIEW_SOURCES=os.environ.get("FLEET_VIEW_SOURCES", str(fixture)))
    env.pop("BLOOD_EXEC_SEEN", None)
    env.pop("BLOOD_EXEC", None)
    (case.state / "workflows.jsonl").write_text(json.dumps({
        "utc": NOW, "action": "allowances", "outcome": "ok",
        "allowances": [{"name": "weekly", "state": "ok", "left": 80, "headroomPerHour": 1.25}],
    }) + "\n")
    for args, expected in [(("--help",), 0), (("--nope",), 2), (("--allowances",), 0),
                           (("--gate-measures",), 1), (("--all-sections",), 0), (("--item", "1"), 0),
                           (("--item", "99"), 2), (("--since", "tomorrow"), 1), (("--chat-for", "garden"), 0),
                           (("cache-put",), 1)]:
        if args == ("--gate-measures",):
            case.oi["match"] = {"exit": 1}
            case.env()
        times = [[], []]
        for turn in range(pairs if expected == 0 else 1):
            outputs = [None, None]
            for i in (turn % 2, 1 - turn % 2):
                argv = [str(command)] if i else [sys.executable, "-I", str(SCRIPT)]
                started = perf_counter_ns()
                done = subprocess.run([*argv, *args], env=env, capture_output=True)
                times[i].append(round((perf_counter_ns() - started) / 1e6, 3))
                outputs[i] = done.returncode, done.stdout, done.stderr
                if i and args != ("--help",):
                    assert case.rows()[-1].get("native") is True, (args, done.stderr)
            if outputs[0] != outputs[1]:
                for stream in (1, 2):
                    old, new = [out[stream].decode().splitlines(keepends=True) for out in outputs]
                    sys.stderr.writelines(difflib.unified_diff(old, new, "fallback", "native"))
                raise AssertionError((args, outputs[0][0], outputs[1][0]))
            assert outputs[0][0] == expected, (args, outputs[0])
        print(args, expected, len(outputs[0][1]), "bytes", "milliseconds (min, median, max)",
              [(min(t), median(t), max(t)) for t in times], flush=True)


if __name__ == "__main__":
    case = CheckIn()
    try:
        case.setUp()
        compare(case, Path(sys.argv[1]).resolve(strict=True), int(sys.argv[2]))
    finally:
        case.doCleanups()
