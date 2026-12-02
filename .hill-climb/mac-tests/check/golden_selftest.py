"""golden_selftest.py COMPARER GOLDEN_DIR: proof that the loosened golden compare (relock 35) still fails on every kind of changed effect, and
passes when only read-only calls change. Each case mutates one locked golden record in memory and asks the comparer's effects() whether the
record still equals the original. Prints one line per case and SELFTEST ok N, or SELFTEST FAIL; exit 1 on a fail."""
import copy, importlib.util, json, sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("golden_effects_compare", sys.argv[1])
cmp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cmp)
recs = [json.loads(l) for f in sorted(Path(sys.argv[2]).glob("*.jsonl")) for l in f.read_text().splitlines()]


def first(pred):
    r = next((r for r in recs if pred(r)), None)
    assert r is not None, "no golden record for this case"
    return r


def calls(r, name):
    return next((f for f in r["files"] or [] if f[0].endswith(name) and isinstance(f[2], list)), None)


def drop_git(verb):
    def m(r):
        i = next(i for i, g in enumerate(r["git"]) if verb in g)
        del r["git"][i]
    return lambda r: any(verb in g for g in r["git"]), m


def drop_line(name, prefix):
    def has(r):
        f = calls(r, name)
        return f is not None and any(l.startswith(prefix) for l in f[2])

    def m(r):
        f = calls(r, name)
        f[2].remove(next(l for l in f[2] if l.startswith(prefix)))
    return has, m


def written(r):
    return [f for f in r["files"] or [] if not isinstance(f[2], list) and f[1] not in ("link", "dir") and not f[0].startswith(("bin/", "faults/"))]


def edit_file(r):
    f = written(r)[0]
    f[2] = f[2] + "x"


def drop_file(r):
    r["files"].remove(written(r)[0])


def add_git_write(r):
    r["git"].append(["git", "-C", "<ROOT>/x", "config", "user.name", "someone"])


def strip_reads(r):
    r["git"] = [g for g in r["git"] if not cmp.git_reads(g)]
    for f in r["files"] or []:
        if isinstance(f[2], list) and f[0].endswith("chezmoi_calls"):
            f[2] = [l for l in f[2] if not cmp.chezmoi_reads(l)]


def add_reads(r):
    r["git"] = [["git", "-C", "<ROOT>/x", "rev-parse", "HEAD", "@{u}", "--short", "HEAD"], ["git", "config", "--get", "a.b"]] + r["git"]
    f = calls(r, "chezmoi_calls")
    if f:
        f[2].insert(0, 'execute-template @@destDir={{ .chezmoi.destDir }}@@{{ "\\n" }}@@repo={{ dig "x" "" . }}@@')
        f[2].append("--config <ROOT>/wmi.cfg execute-template")


def tweak(field):
    def m(r):
        r[field] = (r[field] + "x") if isinstance(r[field], str) else (r[field] + 1)
    return m


MUST_FAIL = [
    ("a git write dropped (fetch)",) + drop_git("fetch"),
    ("a git write dropped (merge)",) + drop_git("merge"),
    ("a git config write added", lambda r: True, add_git_write),
    ("a chezmoi apply dropped",) + drop_line("chezmoi_calls", "apply"),
    ("a launchctl call dropped",) + drop_line("/calls", ""),
    ("stdout changed", lambda r: True, tweak("stdout")),
    ("stderr changed", lambda r: r["stderr"], tweak("stderr")),
    ("exit code changed", lambda r: True, tweak("rc")),
    ("a written file's content changed", lambda r: written(r), edit_file),
    ("a written file missing", lambda r: written(r), drop_file),
]
MUST_PASS = [
    ("every read dropped", lambda r: r["git"] and calls(r, "chezmoi_calls"), strip_reads),
    ("reads added and changed", lambda r: r["git"] and calls(r, "chezmoi_calls"), add_reads),
]
bad = 0
for want, cases in ((False, MUST_FAIL), (True, MUST_PASS)):
    for name, has, mutate in cases:
        r = first(has)
        m = copy.deepcopy(r)
        mutate(m)
        equal = cmp.effects(m) == cmp.effects(r)
        ok = equal == want
        bad += not ok
        print("SELFTEST %s %s: %s (%s)" % ("ok" if ok else "FAIL", "passes" if want else "fails", name, r["test"].split(".")[-1]))
print("SELFTEST %s %d cases" % ("ok" if not bad else "FAIL", len(MUST_FAIL) + len(MUST_PASS)))
sys.exit(1 if bad else 0)
