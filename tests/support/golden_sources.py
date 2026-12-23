"""The checkout files that tests/golden-effects/work-mac.jsonl holds a copy of: compare them with the checkout, refresh their checksums, and
join two versions of the file.

tests/profiles/test_golden_source_digests.py compares on every pull request (its docstring says what the file records for each copy).
`scripts/golden-effects.py refresh` joins and refreshes. Only the checksum of a copied checkout file is ever set here. Everything else in
the file says what the work computer's scripts did, so a difference there is reported and left to a person.
"""
import hashlib
import json
import os
import re
import stat

import golden_effects  # for its normalisation only; install() is not called

COPY = "home/.local/share/chezmoi/"
OTHER = "other/"
# directories that test_work_mac_instances.py copies whole with shutil.copytree: a file added to one needs a golden refresh too
COPYTREES = ("dot_local/share/instances/launchd", ".chezmoitemplates", ".texts")
# files the tests write into the capture themselves: not checkout files
SYNTHETIC = frozenset({".install-password-manager.sh", "dot_decoy", "local.txt", "other-hook.sh", "run_after_99_decoy.sh", "scratch.txt", "upstream.txt"})
APPLIED_COPIES = {"home/.local/user_scripts/instances_reconcile.sh": "dot_local/user_scripts/executable_instances_reconcile.sh"}
SHA_PLACEHOLDER = re.compile(r"<SHA(\d+)>")
MISSING = object()  # a piece that one version of the file does not have (None is a value: no stdin)


def _real_copy(path):
    """True if a golden path is a checkout file under COPY or OTHER that the test checks (not a synthetic file)."""
    for prefix in (COPY, OTHER):
        if path.startswith(prefix):
            return path[len(prefix):] not in SYNTHETIC
    return False


def _walk_order(rels):
    """The order golden_effects._files visits files: a directory's files in name order, then its subdirectories in name order."""
    def key(rel):
        *dirs, name = rel.split("/")
        return [(1, d) for d in dirs] + [(0, name)]
    return sorted(rels, key=key)


def _label(value):
    """A short name for a golden body: the digest of a `<sha256 ...>` entry, or the length and digest of a plain-text one."""
    value = str(value)
    if _is_digest(value):
        return value[8:16]
    return "text(%dB, %s)" % (len(value), hashlib.sha256(value.encode()).hexdigest()[:8])


def _expected(root, order, pre):
    """{rel: (kind, exec, body) as the capture would record it, or None if the file is missing}, numbering ids from `pre`."""
    ids = {"__pre_%d__" % i: i + 1 for i in range(pre)}
    exp = {}
    for rel in order:
        path = root / rel
        if not os.path.lexists(path):
            exp[rel] = None
            continue
        golden_effects._norm(COPY + rel, set(), ids)  # the capture normalises the path first, so it uses these ids too
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            exp[rel] = ("link", None, golden_effects._norm(os.readlink(path), set(), ids))
            continue
        body = golden_effects._norm(golden_effects._text(path.read_bytes()), set(), ids)
        if len(body) > 256:
            body = "<sha256 %s>" % hashlib.sha256(body.encode()).hexdigest()
        exp[rel] = ("file", bool(st.st_mode & 0o111), body)
    return exp


def _is_digest(value):
    return value.startswith("<sha256 ")


def _compare(display, entry, got, failures, refresh):
    """Add to failures what differs between a golden entry [path, mode, content] and the expected checkout entry `got`. With `refresh`,
    a checksum that is the only difference is set in the entry instead."""
    _path, mode, want = entry
    if got is None:
        failures.add("%s: golden names it, file missing" % display)
        return
    want_kind = "link" if mode == "link" else "file"
    if want_kind != got[0]:
        failures.add("%s: golden %s, file %s" % (display, want_kind, got[0]))
        return
    if want_kind == "link":
        if want != got[2]:
            failures.add("%s: golden link to %s, file link to %s" % (display, want, got[2]))
        return
    problems = []
    want_exec = bool(int(mode, 8) & 0o111)  # the exec bit only: a umask group/other bit is not a change
    if refresh and want_exec == got[1] and _is_digest(want) and _is_digest(got[2]):
        entry[2] = got[2]
        return
    if want_exec != got[1]:
        problems.append("golden mode %s (exec=%s), file exec=%s" % (mode, want_exec, got[1]))
    if want != got[2]:
        problems.append("golden %s, file %s" % (_label(want), _label(got[2])))
    if problems:
        failures.add("%s: %s" % (display, "; ".join(problems)))


def check_golden(root, golden):
    """check_records() on the records of a golden file."""
    return check_records(root, [json.loads(line) for line in golden.read_text(encoding="utf-8").splitlines() if line.strip()])


def check_records(root, records, refresh=False):
    """Return (checked, failures): the checkout files whose golden entry was compared, and the sorted reasons the golden is stale.
    With `refresh`, a stale checksum is set in the records and is no failure; everything else still is."""
    failures, checked, record_path_sets = set(), set(), []
    memo = {}
    for rec_idx, rec in enumerate(records):
        files = rec.get("files") or []
        if not files:
            continue
        broken = None
        for path, _mode, content in files:
            if not _real_copy(path):
                numbers = [n for n in SHA_PLACEHOLDER.findall("%s\n%s" % (path, content)) if n != "256"]
                if numbers:
                    broken = (path, numbers[0])
                    break
        if broken:
            failures.add("record %d (%s#%s): non-checkout file %s contains <SHA%s>; replay offset unknown"
                         % (rec_idx, rec.get("test"), rec.get("n"), broken[0], broken[1]))
            continue
        pre = 0  # ids the capture numbered before it reached the files
        for field, value in rec.items():
            if field != "files":
                for number in SHA_PLACEHOLDER.findall(json.dumps(value)):
                    if number != "256":
                        pre = max(pre, int(number))
        chez, other, applied = {}, {}, {}
        for entry in files:
            path, mode, _content = entry
            if mode == "dir":
                continue
            if _real_copy(path) and path.startswith(COPY):
                chez[path[len(COPY):]] = entry
            elif _real_copy(path):
                other[path[len(OTHER):]] = entry
            elif path in APPLIED_COPIES:
                applied[path] = entry
        has_other = any(path.startswith(OTHER) for path, _mode, _content in files)
        record_path_sets.append(set(chez))
        order = _walk_order(chez)
        key = (pre, tuple(order))
        if key not in memo:
            memo[key] = _expected(root, order, pre)
        exp = memo[key]
        for rel in order:
            if exp[rel] is not None:
                checked.add(rel)
            _compare(rel, chez[rel], exp[rel], failures, refresh)
        if has_other:
            for rel in order:
                if rel not in other:
                    failures.add("%s%s: in checkout, missing from golden" % (OTHER, rel))
            for rel, entry in other.items():
                if rel not in exp:
                    failures.add("%s%s: in %s, missing from %s" % (OTHER, rel, OTHER, COPY))
                else:
                    _compare(OTHER + rel, entry, exp[rel], failures, refresh)
        for applied_path, source in APPLIED_COPIES.items():
            if applied_path in applied:
                if source not in exp:
                    failures.add("%s: source %s missing from %s" % (applied_path, source, COPY))
                else:
                    _compare(applied_path, applied[applied_path], exp[source], failures, refresh)
    if record_path_sets:  # a file under a copied tree that no record holds is an addition the golden does not know about
        in_every_record = set.intersection(*record_path_sets)
        for tree in COPYTREES:
            for path in sorted((root / tree).rglob("*")):
                if path.is_dir() and not path.is_symlink():
                    continue
                rel = path.relative_to(root).as_posix()
                if rel not in in_every_record:
                    failures.add("%s: in checkout, missing from golden" % rel)
    return checked, sorted(failures)


def _is_source(path):
    """True if a golden path is a copy of a checkout file."""
    return _real_copy(path) or path in APPLIED_COPIES


def _parts(rec):
    """{(field, None) or (None, path): value}: the pieces of a record that are joined one by one."""
    parts = {(field, None): value for field, value in rec.items() if field != "files"}
    parts.update({(None, entry[0]): entry for entry in rec.get("files", [])})
    return parts


def _plain(key, value):
    """A piece without the checksum of a copied checkout file, which follows from the checkout. Any other piece as it is."""
    _field, path = key
    if path and _is_source(path) and value is not MISSING and _is_digest(value[2]):
        return value[:2]
    return value


def _changes(was, now):
    """The keys of the pieces that differ in more than a checksum."""
    return {key for key in {**was, **now} if _plain(key, was.get(key, MISSING)) != _plain(key, now.get(key, MISSING))}


def join(base, ours, theirs):
    """Join two versions of the records that both come from `base`. Return (records, clashes, taken): `clashes` names each piece that the
    two sides changed in different ways, `taken` each piece that one side changed. A checksum of a copied checkout file is in neither: the
    joined one can be from either side, so refresh it afterwards."""
    sides = [{(rec["test"], rec["n"]): _parts(rec) for rec in records} for records in (base, ours, theirs)]
    joined, clashes, taken = [], set(), set()
    for record_key in sorted(set().union(*sides)):
        record = "%s #%s" % record_key
        was, a, b = (side.get(record_key, {}) for side in sides)
        if was and not (a and b):  # a side took the whole record out
            if _changes(was, a or b) and (a or b):
                clashes.add("record %s: taken out on one side, changed on the other" % record)
            else:
                taken.add("record %s: taken out" % record)
            continue
        if not was:
            taken.add("record %s: new" % record)
        ours_changed, theirs_changed = _changes(was, a), _changes(was, b)
        pieces = {}
        for key in {**was, **a, **b}:
            field, path = key
            name = path if path and _is_source(path) else "%s of record %s" % (path or field, record)
            if a and b and key in ours_changed & theirs_changed and _plain(key, a.get(key, MISSING)) != _plain(key, b.get(key, MISSING)):
                clashes.add(name)
                continue
            value = (a if key in ours_changed else b).get(key, MISSING)
            if was and key in ours_changed | theirs_changed:
                taken.add(name + (": new" if key not in was else ": taken out" if value is MISSING else ": changed"))
            if value is not MISSING:
                pieces[key] = value
        rec = {field: value for (field, _path), value in pieces.items() if field}
        rec["files"] = sorted(value for (_field, path), value in pieces.items() if path)
        joined.append(rec)
    return joined, sorted(clashes), sorted(taken)
