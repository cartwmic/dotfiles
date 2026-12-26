#!/usr/bin/env python3
"""Gather deterministic structural facts about a git repo at a pinned rev.

    repo_facts.py REPO [--rev REV] [--parts PARTS.tsv] [--scope GLOB ...]
                  [--since-days 120] [--max-commit-files 15] [--out facts.json [--force]]

Reads git only and never writes to REPO. The tree is read from `git archive`
at REV, so the working tree is ignored. Prints one JSON object (or writes
--out). --out exits 2 and leaves the file alone when it already exists, before any analysis, unless --force is given.
--summary alone writes no file. --out is written through a temp file and an atomic link or replacement, so a failed write leaves the old file (exit 1). Exit 0 on success; exit 2 with one stderr line on bad arguments, an
unknown rev or a path that is not a git repo.

Globs (--parts first column, --scope): `*` stays within one path segment, `**`
crosses `/` (`src/**` is all of src/; `src/**/x.ts` matches x.ts at any depth).
--scope adds a `scope` block for the matched files and replaces the top-level
edges and external_packages with counts; in_flight then holds counts only.
proof_commands lists gate, check and CI files plus test-like package.json scripts.
surfaces is the surface list (commands, flags, routes, env, config, entry points) of the tree at REV. It comes
from the sibling skill's deriving-readable-docs/scripts/surfaces.py --json and is not listed here; the script
exits 2 if that file is missing. --scope does not narrow it: it always lists the whole repo.
Rust (.rs, and Cargo.toml for the edges between crates) is parsed by rust_imports.py: `mod x;` and `use crate::`, `use super::`, `use self::`
and `use <workspace crate>::` (also written inline in code) make file edges, and a path or workspace dependency in a Cargo.toml makes an
edge from that Cargo.toml to the one it names. `mod_edges` lists the `mod x;` edges: they are in `edges` and `dir_edges` too, but left out of both `cycles` lists (file and dir),
because a child that uses `super::` always closes a loop with the parent that declares it.
The same pair of files is left out whichever way it was written, so a parent's own `use child::...` of the child it declares is also out of the cycle input: it is the
same parent-to-child pair as its `mod child;`, and a loop through that pair is the declaration plus the child's `super::`, not a dependency cycle.
An `import type`, `export type ... from` or `import { type A }` (every name a type) is erased at runtime and makes no edge.
path_refs maps path strings in config and script files to the files or
directories they name.
Log: each run appends one JSON line (runlog.py: script, action `repo-facts`, exit, and one outcome: ok with the file and import-edge counts,
refused with its reason, or failed with its error). A run with --out also logs `out` and `force` (asked for). Only an ok run with --out logs `replaced`, true when --force
overwrote a file.
"""
import os
import sys

if __name__ == '__main__' and (dispatcher := os.environ.pop('REPO_FACTS_DISPATCHER', '')):
    os.execv(dispatcher, [dispatcher, 'repo-facts', sys.executable, '-IB', __file__, '--', *sys.argv[1:]])

import argparse
import collections
import dataclasses
import datetime
import itertools
import json
import posixpath
import re
import subprocess
import tarfile
from pathlib import Path
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # python3 -I leaves the script's folder off the path
sys.dont_write_bytecode = not sys.pycache_prefix  # the skill folder is deployed; leave no __pycache__ in it
from runlog import log_run  # noqa: E402
from repo_facts_io import unpack
import rust_imports  # noqa: E402

TS_EXTS = ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs')
PARSED_EXTS = TS_EXTS + ('.py', '.rs')
NONCODE_DIRS = {'fixtures', 'eval', 'vendor', 'node_modules', 'dist', 'build',
                'target', 'generated', '__snapshots__'}
LOCKFILES = {'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'Cargo.lock',
             'poetry.lock', 'Pipfile.lock', 'uv.lock', 'Gemfile.lock',
             'composer.lock', 'npm-shrinkwrap.json'}
GATE_RE = re.compile(r'boundar|dependency-cruiser|madge|import-linter|deptrac|'
                     r'archunit|\.eslintrc|eslint\.config|tach\.toml|\.importlinter', re.I)
GATE_FIRST_RE = re.compile(r'boundar|architecture|depcruise|dependency-cruiser|madge|'
                           r'import-linter|layers|deptrac|archunit', re.I)
DOC_RE = re.compile(r'(^|/)(PRD|REQUIREMENTS|CONTRACT|SPEC|ADR)[^/]*$|'
                    r'(^|/)docs/adr[^/]*/|(^|/)(AGENTS|CLAUDE|README)\.md$')
PLAN_RE = re.compile(r'\b(lane|step|phase|move|migrate|refactor|split)|\b(?-i:S[1-9])\b', re.I)
# Only real statements: import/export-from at line start, dynamic import(), require().
TS_IMPORT_RE = re.compile(
    r"""^\s*(?:import|export)\b[^;'"]*?\bfrom\s*['"]([^'"\n]+)['"]"""
    r"""|^\s*import\s*['"]([^'"\n]+)['"]"""
    r"""|\bimport\(\s*['"]([^'"\n]+)['"]\s*\)"""
    r"""|\brequire\(\s*['"]([^'"\n]+)['"]\s*\)""", re.M)
PY_FROM_RE = re.compile(r'^\s*from\s+(\.*)([\w.]*)\s+import\s+(.*)$', re.M)
PY_IMPORT_RE = re.compile(r'^\s*import\s+(.+)$', re.M)
# `import type ...`, `export type ... from` and `import { type A, type B } from` are erased when TypeScript compiles: no runtime edge.
TYPE_ONLY_RE = re.compile(r"""^\s*(?:import|export)\s+type\b|^\s*(?:import|export)\s*\{\s*type\s[^}]*\}\s*from""", re.M)
COMMENT_START = ('/', '#', '*')
NOTES = {
    'rust': 'Rust edges (rust_imports.py): `mod x;` to the file that holds x, `use crate::`, `use super::`, `use self::` and `use <workspace crate>::`, '
            'also written inline in code, to the file of the deepest module the path names (a path to the crate root reaches lib.rs or main.rs, '
            'not the file a re-export comes from), and a Cargo.toml to the Cargo.toml of each path or workspace dependency; `mod_edges` is the '
            '`mod x;` subset, kept out of `cycles`',
    'lines': 'raw newline count, as wc -l; binary files count 0',
    'code_lines': 'non-blank lines minus comment-only lines (// and /* */ in JS/TS and Rust, # in Python); '
                  'other text files count non-blank lines',
    'cochange': 'with --scope, only commits touching a scope file count, and top_file_pairs lists '
                'only pairs with a scope file',
    'path_refs': 'tokens with a slash that name a tracked file or directory; ./ and ../ resolve from '
                 'the referring file; self and own-directory references are dropped; with --scope, '
                 'edges lists every scope-touching edge and other_edges the capped remainder',
    'plan_word_commits_touching_scope': 'commits on REV in the last 14 days (counted from today) whose subject '
                                          'matches the plan-word pattern and whose files touch scope; not all '
                                          'recent commits',
    'branches_touching_scope': 'unmerged_patches counts branch commits with no patch-equivalent on REV '
                               '(git cherry); a local branch and its remote twin at the same commit are '
                               'one entry, with remote_ref',
    'surfaces': 'rows of kind, name, file, line from deriving-readable-docs/scripts/surfaces.py --json, run on the '
                'tree extracted at REV (the working tree is ignored); each is a literal line of the repo; --scope does not '
                'narrow it, it always lists the whole repo',
}
PLAN_DAYS = 14
TOP = 20
PAIR_TOP = 30
EXAMPLES = 3
CAP = 50
SAMPLE = 20
HEADER_LINES = 20
HEADER_GATES = 3
PATH_REF_EXTS = ('.yaml', '.yml', '.sh', '.py', '.js', '.ts', '.tsx', '.jsx', '.mjs', '.cjs',
                 '.toml', '.json')
PATH_TOKEN_RE = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+')
PROOF_RE = re.compile(r'gate|check|verify|test-all|(^|[-_.])ci([-_.]|$)', re.I)
SCRIPT_NAMES = {'test', 'check', 'lint', 'gate'}
PATH_EDGE_CAP = 200
TESTS_CAP = 30
PROOF_SKIP = ('vendor', 'charts', 'archive', 'openspec/changes/archive', 'node_modules')
DOC_NAMES = ('README.md', 'CLAUDE.md', 'AGENTS.md')
TARGET_RE = re.compile(r'^([A-Za-z0-9_][A-Za-z0-9_.-]*):(?!=)', re.M)


SURFACES_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))),
                               'deriving-readable-docs', 'scripts', 'surfaces.py')


class Refusal(Exception):
    """The run will not do the work (bad arguments, an unknown rev, a file in the way). main turns it into a Refused outcome."""


def die(msg):
    raise Refusal(msg)


# How a run ends: one value, from which main derives the log line and the exit code. Only Written has `replaced`.
@dataclasses.dataclass(frozen=True)
class Written:
    """The facts went to --out; `replaced` is true when a file was there just before the write."""
    replaced: bool
    counts: dict


@dataclasses.dataclass(frozen=True)
class Printed:
    """The facts went to stdout (no --out)."""
    counts: dict


@dataclasses.dataclass(frozen=True)
class Refused:
    reason: str


@dataclasses.dataclass(frozen=True)
class Failed:
    error: str


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        if 'required: repo' in message:
            die('REPO is missing: put it before --scope, which takes every following word as a glob')
        die(message)


def parse_args(argv):
    p = _Parser(description='Structural facts about a git repo at a pinned rev.',
                epilog='Put REPO before --scope: --scope takes every following word as a glob.')
    p.add_argument('repo')
    p.add_argument('--rev', default='HEAD')
    p.add_argument('--parts', help='TSV lines: GLOB<TAB>PART NAME, first match wins. '
                                   '* stays in one path segment, ** crosses /')
    p.add_argument('--scope', nargs='+', action='extend', metavar='GLOB',
                   help='files to detail; glob rules as --parts; repeat the flag or list many globs '
                        '(all are kept); REPO must come first')
    p.add_argument('--since-days', type=int, default=120)
    p.add_argument('--max-commit-files', type=int, default=15)
    p.add_argument('--out', help='write JSON here instead of stdout')
    p.add_argument('--force', action='store_true', help='let --out replace a file that is already there')
    p.add_argument('--summary', action='store_true',
                   help='print one line per top-level key instead of the JSON (JSON still goes to --out)')
    a = p.parse_args(argv)
    if a.since_days < 0 or a.max_commit_files < 1:
        die('--since-days must be >= 0 and --max-commit-files must be >= 1')
    return a


def git(repo, *args):
    try:
        proc = subprocess.run(['git', '-C', repo, *args], capture_output=True,
                              encoding='utf-8', errors='replace')
    except OSError as exc:
        raise RuntimeError(str(exc))
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or f'git {args[0]} failed')
    return proc.stdout


def resolve(repo, rev):
    try:
        return git(repo, 'rev-parse', '--verify', '--quiet', rev + '^{commit}').strip() or None
    except RuntimeError:
        return None


def tok(s):
    parts = s.split()
    return parts[0] if parts else ''


def dir_key(path):
    d = posixpath.dirname(path)
    return '/'.join(d.split('/')[:2]) if d else '(root)'


def ext_of(path):
    return posixpath.splitext(path)[1] or '(none)'


def is_test(path):
    parts = path.split('/')
    name = parts[-1]
    return (any(s in name for s in ('.test.', '.spec.', '_test.'))
            or (name.startswith('test_') and name.endswith('.py')) or name == 'tests.rs'
            or any(d in ('tests', '__tests__') for d in parts[:-1]))


def exclusion(path):
    """(tree path, reason) when the file is non-code, else None."""
    parts = path.split('/')
    for i, comp in enumerate(parts[:-1]):
        if comp in NONCODE_DIRS:
            return '/'.join(parts[:i + 1]), f'{comp} directory'
    if parts[-1] in LOCKFILES or parts[-1].endswith('.lock'):
        return path, 'lockfile'
    return None


def code_lines(text, py):
    """Non-blank lines that are not comment-only."""
    n, in_block = 0, False
    for line in text.splitlines():
        s = line.strip()
        if in_block:
            if '*/' not in s:
                continue
            in_block, s = False, s.split('*/', 1)[1].strip()
        elif not py and s.startswith('/*'):
            if '*/' not in s:
                in_block = True
                continue
            s = s.split('*/', 1)[1].strip()
        if s and not s.startswith('//') and not (py and s.startswith('#')):
            n += 1
    return n


def measure(path, data):
    """(raw lines as wc -l, code lines) for one blob. Binary blobs count 0."""
    if b'\0' in data:
        return 0, 0
    ext = posixpath.splitext(path)[1]
    if ext in PARSED_EXTS:
        return data.count(b'\n'), code_lines(data.decode('utf-8', 'replace'), ext == '.py')
    text = data.decode('utf-8', 'replace')
    return data.count(b'\n'), sum(1 for line in text.splitlines() if line.strip())


def tree_entries(repo, sha):
    """(path, mode, type, size) for every tracked entry at sha."""
    out = []
    for rec in git(repo, 'ls-tree', '-r', '-l', '-z', sha).split('\0'):
        if rec:
            meta, path = rec.split('\t', 1)
            mode, typ, _obj, size = meta.split()
            out.append((path, mode, typ, int(size) if size.isdigit() else 0))
    return out


def extract(repo, sha, tmp):
    tar_path = os.path.join(tmp, 'archive.tar')
    with open(tar_path, 'wb') as fh:
        proc = subprocess.run(['git', '-C', repo, 'archive', '--format=tar', sha],
                              stdout=fh, stderr=subprocess.PIPE)
    if proc.returncode:
        raise RuntimeError('git archive failed: ' + proc.stderr.decode('utf-8', 'replace').strip())
    tree = os.path.join(tmp, 'tree')
    try:
        unpack(Path(tar_path), Path(tree))
    except (ValueError, OSError, tarfile.TarError) as error:
        raise tarfile.ExtractError(str(error)) from error
    return tree


# --- import parsing -------------------------------------------------------

def norm(path):
    return '' if path in ('', '.') else posixpath.normpath(path)


def ancestors(path):
    d = posixpath.dirname(path)
    while True:
        yield d
        if not d:
            return
        d = posixpath.dirname(d)


def package_name(spec):
    parts = spec.split('/')
    return '/'.join(parts[:2]) if spec.startswith('@') else parts[0]


def resolve_ts(path, spec, files):
    base = norm(posixpath.join(posixpath.dirname(path), spec))
    stem, ext = posixpath.splitext(base)
    cands = [base]
    if ext in ('.js', '.jsx', '.mjs', '.cjs'):
        cands += [stem + e for e in ('.ts', '.tsx')]
    cands += [base + e for e in TS_EXTS]
    cands += [posixpath.join(base, 'index' + e) for e in TS_EXTS]
    return next((c for c in cands if c in files), None)


def py_candidates(base):
    return [base + '.py', posixpath.join(base, '__init__.py')] if base else ['__init__.py']


def resolve_py(path, level, module, files):
    if level:
        root = posixpath.dirname(path)
        for _ in range(level - 1):
            root = posixpath.dirname(root)
        roots = [root]
    else:
        roots = list(ancestors(path))
    rel = module.replace('.', '/')
    for root in roots:
        base = norm(posixpath.join(root, rel)) if rel else norm(root)
        hit = next((c for c in py_candidates(base) if c in files), None)
        if hit:
            return hit
    return None


def py_imports(text):
    """Yield (level, module, names) for each import statement."""
    for m in PY_FROM_RE.finditer(text):
        names = [tok(n.split(' as ')[0]) for n in m.group(3).strip().strip('()').split(',')]
        yield len(m.group(1)), m.group(2), [n for n in names if n and n != '*']
    for m in PY_IMPORT_RE.finditer(text):
        for item in m.group(1).split(','):
            mod = tok(item.split(' as ')[0])
            if mod:
                yield 0, mod, []


def type_only(statement):
    """True for an import or re-export that TypeScript erases: `import type`, `export type ... from`, or braces whose every name is `type X`."""
    if not TYPE_ONLY_RE.match(statement):
        return False
    braces = re.match(r'\s*(?:import|export)\s*\{([^}]*)\}', statement)
    return not braces or all(re.match(r'\s*type\s', n) for n in braces.group(1).split(',') if n.strip())


def scan_imports(files, texts):
    """Return (internal file edges, external packages per dir, external import count in test files, Rust `mod x;` edges)."""
    edges = set()
    external = collections.defaultdict(collections.Counter)
    test_ext = 0
    rust_edges, mod_edges, rust_ext = rust_imports.scan(files, {p: t for p, t in texts.items() if p.endswith('.rs') or posixpath.basename(p) == 'Cargo.toml'})
    edges |= rust_edges
    for path, crate in rust_ext:
        if files[path]['test']:
            test_ext += 1
        else:
            external[dir_key(path)][crate] += 1
    for path in sorted(texts):
        text = texts[path]
        test = files[path]['test']
        if path.endswith('.rs') or posixpath.basename(path) == 'Cargo.toml':
            continue
        if path.endswith('.py'):
            for level, mod, names in py_imports(text):
                hits = set()
                for target in [mod] + [f'{mod}.{n}' if mod else n for n in names]:
                    t = resolve_py(path, level, target, files) if target else None
                    if t:
                        hits.add(t)
                edges |= {(path, t) for t in hits if t != path}
                if level == 0 and mod and not hits:
                    if test:
                        test_ext += 1
                    else:
                        external[dir_key(path)][mod.split('.')[0]] += 1
            continue
        for m in TS_IMPORT_RE.finditer(text):
            spec = next(g for g in m.groups() if g)
            if type_only(m.group(0)):
                continue
            if spec.startswith('.'):
                t = resolve_ts(path, spec, files)
                if t and t != path:
                    edges.add((path, t))
            elif not spec.startswith('/'):
                if test:
                    test_ext += 1
                else:
                    external[dir_key(path)][package_name(spec)] += 1
    return edges, external, test_ext, mod_edges


# --- graph and table helpers ----------------------------------------------

def sccs(nodes, adj):
    """Strongly connected components of size > 1 (iterative Tarjan)."""
    index, low, on_stack, stack, out = {}, {}, set(), [], []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(adj.get(root, ())))]
        while work:
            node, it = work[-1]
            descended = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(adj.get(w, ()))))
                    descended = True
                    break
                if w in on_stack:
                    low[node] = min(low[node], index[w])
            if descended:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                if len(comp) > 1:
                    out.append(sorted(comp))
    return out


def scc_components(nodes, pairs):
    """Cycle components (full member lists), largest first."""
    adj = collections.defaultdict(list)
    for a, b in pairs:
        adj[a].append(b)
    return sorted(sccs(sorted(nodes), adj), key=lambda c: (-len(c), c[0]))


def cycle_rows(comps):
    return [{'size': len(c), 'members': c[:CAP], 'truncated': len(c) > CAP} for c in comps]


def dir_sizes(files):
    out = {}
    for path, info in files.items():
        rec = out.setdefault(dir_key(path), {'files': 0, 'code_lines': 0, 'test_lines': 0})
        rec['files'] += 1
        key = 'test_lines' if info['test'] else 'code_lines'
        rec[key] += info['code_lines']
    return dict(sorted(out.items()))


def group_edges(edges, key):
    """Count cross-group edges, where key(file) names the group (None = unmapped)."""
    groups = collections.defaultdict(list)
    for a, b in sorted(edges):
        ka, kb = key(a), key(b)
        if ka and kb and ka != kb:
            groups[(ka, kb)].append([a, b])
    rows = [{'from': x, 'to': y, 'count': len(v), 'examples': v[:EXAMPLES]}
            for (x, y), v in groups.items()]
    rows.sort(key=lambda r: (-r['count'], r['from'], r['to']))
    return rows


def top_pairs(counter):
    rows = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:PAIR_TOP]
    return [{'a': a, 'b': b, 'commits': n} for (a, b), n in rows]


# --- git-derived facts ----------------------------------------------------

def cochange(repo, sha, present, days, max_files, chosen):
    out = git(repo, '-c', 'core.quotepath=off', 'log', f'--since={days}.days.ago',
              '--name-only', '--format=@@%H', sha)
    commits = []
    for line in out.splitlines():
        if line.startswith('@@'):
            commits.append([])
        elif line.strip() and commits:
            commits[-1].append(line)
    used = skipped = 0
    pairs = collections.Counter()
    dpairs = collections.Counter()
    for paths in commits:
        if chosen is not None and not chosen.intersection(paths):
            continue
        if len(paths) > max_files:
            skipped += 1
            continue
        used += 1
        kept = sorted({p for p in paths if p in present})
        pairs.update(c for c in itertools.combinations(kept, 2) if chosen is None or chosen.intersection(c))
        dpairs.update(itertools.combinations(sorted({dir_key(p) for p in kept}), 2))
    return {'window_days': days, 'commits_used': used, 'commits_skipped': skipped,
            'top_file_pairs': top_pairs(pairs), 'top_dir_pairs': top_pairs(dpairs)}


def worktrees(repo):
    out = []
    for block in git(repo, 'worktree', 'list', '--porcelain').strip().split('\n\n'):
        rec = dict(line.partition(' ')[::2] for line in block.splitlines())
        out.append({'path': rec.get('worktree'), 'head': rec.get('HEAD'),
                    'branch': rec.get('branch', '').replace('refs/heads/', '') or None,
                    'detached': 'detached' in rec})
    return out


def in_flight(repo, sha):
    refs = git(repo, 'for-each-ref', f'--no-merged={sha}',
               '--format=%(refname)%09%(committerdate:iso-strict)', 'refs/heads', 'refs/remotes')
    branches = []
    for line in refs.splitlines():
        ref, _, date = line.partition('\t')
        if ref and not ref.endswith('/HEAD'):
            branches.append({'ref': ref, 'last_commit': date})
    plan = []
    for line in git(repo, 'log', f'--since={PLAN_DAYS}.days.ago', '--format=%H%x09%cI%x09%s', sha).splitlines():
        fields = line.split('\t', 2)
        if len(fields) == 3 and PLAN_RE.search(fields[2]):
            plan.append({'commit': fields[0], 'date': fields[1], 'subject': fields[2]})
    return {'branches_not_merged_into_rev': branches, 'worktrees': worktrees(repo),
            'plan_commits_14d': plan}


def scope_branches(repo, sha, specs, wts):
    """Local and remote branches, plus detached worktree heads, whose diff from rev touches scope."""
    fmt = '--format=%(refname)%09%(objectname)%09%(committerdate:iso-strict)'
    refs = [line.split('\t') for line in git(repo, 'for-each-ref', fmt, 'refs/heads', 'refs/remotes').splitlines()]
    cands = [tuple(r) for r in refs if not r[0].endswith('/HEAD')]
    heads = {ref: obj for ref, obj, _date in cands if ref.startswith('refs/heads/')}
    twins, kept = {}, []
    for ref, obj, date in cands:
        parts = ref.split('/', 3)
        local = 'refs/heads/' + parts[3] if ref.startswith('refs/remotes/') and len(parts) == 4 else None
        if local and heads.get(local) == obj:
            twins[local] = ref
        else:
            kept.append((ref, obj, date))
    for wt in wts:
        if wt['head'] and not wt['branch']:
            date = git(repo, 'log', '-1', '--format=%cI', wt['head']).strip()
            kept.append((f"worktree:{wt['path']}", wt['head'], date))
    rows = []
    for ref, obj, date in sorted(kept):
        rng = f'{sha}...{obj}'
        try:
            changed = git(repo, '-c', 'core.quotepath=off', 'diff', '--name-only', rng,
                          '--', *specs).splitlines()
        except RuntimeError as exc:
            rows.append({'ref': ref, 'last_commit': date, 'error': str(exc)})
            continue
        if changed:
            behind, ahead = git(repo, 'rev-list', '--left-right', '--count', rng).split()
            cherry = git(repo, 'cherry', sha, obj).splitlines()
            row = {'ref': ref, 'last_commit': date, 'ahead': int(ahead), 'behind': int(behind),
                   'unmerged_patches': sum(1 for line in cherry if line.startswith('+')),
                   'files_changed': len(changed), 'files': changed[:SAMPLE]}
            if ref in twins:
                row['remote_ref'] = twins[ref]
            rows.append(row)
    return rows


def plan_touching(repo, specs, plan):
    rows = []
    for c in plan:
        changed = git(repo, 'diff-tree', '--no-commit-id', '--name-only', '-r', '--root',
                      c['commit'], '--', *specs).splitlines()
        if changed:
            rows.append({**c, 'files_changed': len(changed), 'files': changed[:SAMPLE]})
    return rows


def matching(files, globs):
    rules = [glob_re(g) for g in globs]
    return sorted(p for p in files if any(rx.match(p) for rx in rules))


def in_scope(node, chosen):
    """True for a scope file, or for a directory ('x/') that contains one."""
    return node in chosen or (node.endswith('/') and any(p.startswith(node) for p in chosen))


def dir_closeness(test, scope_files):
    """Most leading directory components the test shares with one of its scope files."""
    td = [x for x in posixpath.dirname(test).split('/') if x]
    best = 0
    for f in scope_files:
        sd = [x for x in posixpath.dirname(f).split('/') if x]
        n = 0
        while n < min(len(td), len(sd)) and td[n] == sd[n]:
            n += 1
        best = max(best, n)
    return best


def scope_report(repo, sha, globs, names, files, edges, texts, comps, flight):
    specs = [':(glob)' + g for g in globs]
    picked = matching(files, globs)
    chosen = set(picked)
    adj = collections.defaultdict(set)
    imports = collections.defaultdict(list)
    importers = collections.defaultdict(list)
    for a, b in edges:
        adj[a].add(b)
        if a in chosen:
            imports[a].append(b)
        if b in chosen:
            importers[b].append(a)
    found = []
    for path in sorted(p for p in files if files[p]['test']):
        text = texts.get(path, '')
        named = {s for s in picked if re.search(re.escape(posixpath.splitext(s)[0]) + r'(?![\w-])', text)}
        hit = sorted(named | (adj[path] & chosen))
        if hit:
            found.append((path, hit))
    found.sort(key=lambda t: (-dir_closeness(t[0], t[1]), t[0]))
    return {
        'globs': globs,
        'globs_matched': {g: sum(1 for p in names if glob_re(g).match(p)) for g in globs},
        'files': [{'file': p, 'lines': files[p]['lines'], 'code_lines': files[p]['code_lines'],
                   'imports': sorted(imports[p]), 'importers': sorted(importers[p])}
                  for p in picked],
        'tests_count': len(found),
        'tests': [{'file': p, 'scope_files': h} for p, h in found[:TESTS_CAP]],
        'cycles': cycle_rows([c for c in comps if chosen & set(c)]),
        'branches_touching_scope': scope_branches(repo, sha, specs, flight['worktrees']),
        'plan_word_commits_touching_scope': plan_touching(repo, specs, flight['plan_commits_14d']),
    }


# --- gates and docs ------------------------------------------------------

def header(text):
    """The leading comment block (at most HEADER_LINES), else the first HEADER_LINES lines."""
    lines = text.splitlines()
    i = next((i for i, line in enumerate(lines) if line.strip()), 0)
    if lines[i:i + 1] and lines[i].lstrip()[:1] in COMMENT_START:
        end = i
        while end < len(lines) and end - i < HEADER_LINES and lines[end].lstrip()[:1] in COMMENT_START:
            end += 1
        return '\n'.join(lines[i:end])
    return '\n'.join(lines[:HEADER_LINES])


def gates(tree, paths):
    ranked = sorted(paths, key=lambda p: (not GATE_FIRST_RE.search(posixpath.basename(p)), p))
    out = []
    for i, p in enumerate(ranked):
        rec = {'file': p}
        if i < HEADER_GATES:
            with open(os.path.join(tree, p), 'rb') as fh:
                rec['header'] = header(fh.read().decode('utf-8', 'replace'))
        out.append(rec)
    return out


# --- parts ----------------------------------------------------------------

def glob_re(glob):
    out, i = [], 0
    while i < len(glob):
        if glob.startswith('**/', i):
            out.append('(?:.*/)?')
            i += 3
            continue
        if glob.startswith('**', i):
            out.append('.*')
            i += 2
            continue
        c = glob[i]
        out.append('[^/]*' if c == '*' else '[^/]' if c == '?' else re.escape(c))
        i += 1
    return re.compile('^' + ''.join(out) + '$')


def read_parts(path):
    try:
        with open(path, encoding='utf-8') as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        die(f'cannot read --parts: {exc.strerror}')
    rules = []
    for n, line in enumerate(lines, 1):
        if not line.strip() or line.startswith('#'):
            continue
        fields = line.split('\t')
        if len(fields) != 2 or not fields[0] or not fields[1]:
            die(f'bad --parts line {n}: want GLOB<TAB>PART NAME')
        rules.append((glob_re(fields[0]), fields[1]))
    return rules


def parts_report(rules, files, edges):
    by_part = {name: {'files': 0, 'code_lines': 0, 'test_lines': 0} for _rx, name in rules}
    part_of, unmapped = {}, []
    for path in sorted(files):
        name = next((n for rx, n in rules if rx.match(path)), None)
        if name is None:
            unmapped.append(path)
            continue
        part_of[path] = name
        rec = by_part[name]
        rec['files'] += 1
        key = 'test_lines' if files[path]['test'] else 'code_lines'
        rec[key] += files[path]['code_lines']
    return {'by_part': by_part, 'edges': group_edges(edges, part_of.get),
            'unmapped': {'count': len(unmapped), 'samples': unmapped[:SAMPLE]}}


# --- proof commands and path references ----------------------------------

def read_text(tree, path):
    with open(os.path.join(tree, path), 'rb') as fh:
        return fh.read().decode('utf-8', 'replace')


def section_keys(text, section):
    """Two-space-indented keys under a top-level `section:` (Taskfile tasks, workflow jobs)."""
    keys, inside = [], False
    for line in text.splitlines():
        if line and not line[0].isspace():
            inside = line.rstrip() == section + ':'
        elif inside:
            m = re.match(r'^  ([A-Za-z0-9_.:/-]+):\s*$', line)
            if m:
                keys.append(m.group(1))
    return keys


def proof_first_line(path, text):
    base = posixpath.basename(path)
    if base == 'Makefile':
        names = [m.group(1) for m in TARGET_RE.finditer(text)]
    elif base.startswith('Taskfile'):
        names = section_keys(text, 'tasks')
    elif path.startswith('.github/workflows/'):
        names = section_keys(text, 'jobs')
    else:
        names = []
    if names:
        return ', '.join(names[:3])[:120]
    for line in text.splitlines():
        s = line.strip()
        if s.startswith('#!'):
            continue
        if s.startswith(('#', '//', '--', '/*')) or 'usage' in s.lower():
            return s.lstrip('#/-* ').strip()[:120]
    return ''


def proof_rank(path, docs):
    named = any(posixpath.basename(path) in d or path in d for d in docs)
    return 1 if (path.startswith('scripts/') or posixpath.dirname(path) == '' or named) else 2


def proof_commands(files, tree):
    """(entries sorted by rank then path, count of matches skipped by PROOF_SKIP)."""
    docs = [read_text(tree, d) for d in DOC_NAMES if d in files]
    out, skipped = [], 0
    for p in sorted(files):
        base = posixpath.basename(p)
        proof = bool(PROOF_RE.search(base)) or base in ('Makefile', 'justfile') \
            or base.startswith('Taskfile') or p.startswith('.github/workflows/')
        if not (proof or base == 'package.json'):
            continue
        if any(s in p for s in PROOF_SKIP):
            skipped += 1
            continue
        text = read_text(tree, p)
        rank = proof_rank(p, docs)
        if proof:
            out.append({'file': p, 'rank': rank, 'first_line': proof_first_line(p, text)})
        if base == 'package.json':
            try:
                scripts = json.loads(text).get('scripts')
            except (ValueError, AttributeError):
                continue
            if isinstance(scripts, dict):
                out += [{'file': p, 'rank': rank, 'script': n, 'command': str(scripts[n]),
                         'first_line': str(scripts[n])[:120]}
                        for n in sorted(scripts) if n in SCRIPT_NAMES]
    return sorted(out, key=lambda r: (r['rank'], r['file'])), skipped


def surface_rows(tree):
    """The surface list of the extracted tree, from the sibling skill's surfaces.py (called by path, nothing copied).

    The path is resolved from this file's real location, so it works through the skill symlinks the apply makes."""
    if not os.path.isfile(SURFACES_SCRIPT):
        die(f'surfaces.py not found at {SURFACES_SCRIPT}: install the deriving-readable-docs skill '
            'next to designing-the-smallest-version')
    proc = subprocess.run([sys.executable, '-I', SURFACES_SCRIPT, tree, '--json'],
                          capture_output=True, encoding='utf-8', errors='replace')
    if proc.returncode:
        raise RuntimeError('surfaces.py failed: ' + (proc.stderr.strip() or f'exit {proc.returncode}'))
    return json.loads(proc.stdout)


def summarize(facts):
    lines = []
    for k, v in facts.items():
        if isinstance(v, dict):
            typ, size = 'object', len(v)
        elif isinstance(v, list):
            typ, size = 'array', len(v)
        elif isinstance(v, str):
            typ, size = 'string', len(v)
        elif isinstance(v, bool):
            typ, size = 'bool', '-'
        elif v is None:
            typ, size = 'null', '-'
        else:
            typ, size = 'number', '-'
        rep = json.dumps(v, separators=(',', ':'), ensure_ascii=False)[:80]
        lines.append(f'{k:<24} {typ:<7} {size!s:>6}  {rep}')
    return '\n'.join(lines) + '\n'


def is_ref_source(path):
    return posixpath.basename(path) == 'Makefile' or posixpath.splitext(path)[1] in PATH_REF_EXTS


def dir_set(names):
    dirs = set()
    for p in names:
        d = posixpath.dirname(p)
        while d and d not in dirs:
            dirs.add(d)
            d = posixpath.dirname(d)
    return dirs


def ref_target(src, token, tracked, dirs):
    """A tracked file, or 'dir/' for a tracked directory, named by token; else None."""
    p = norm(posixpath.join(posixpath.dirname(src), token) if token.startswith(('./', '../')) else token)
    if p in tracked:
        return p
    return p + '/' if p and p in dirs else None


def path_ref_counts(ref_texts, tracked, dirs):
    counts = collections.Counter()
    for src, text in ref_texts.items():
        for raw in PATH_TOKEN_RE.findall(text):
            tgt = ref_target(src, raw.rstrip('.'), tracked, dirs)
            if tgt and tgt != src and tgt != posixpath.dirname(src) + '/':
                counts[(src, tgt)] += 1
    return counts


def depth2(node):
    """Two-level directory key of a file or of a 'dir/' target."""
    return '/'.join(node.rstrip('/').split('/')[:2]) if node.endswith('/') else dir_key(node)


def path_ref_report(counts, chosen):
    if chosen is None:
        inside, outside = counts, {}
    else:
        inside = {k: v for k, v in counts.items() if in_scope(k[0], chosen) or in_scope(k[1], chosen)}
        outside = {k: v for k, v in counts.items() if k not in inside}
    dirs = group_edges(set(inside), depth2)
    dpairs = {(depth2(s), depth2(t)) for s, t in inside if depth2(s) != depth2(t)}

    def rows(d):
        return [{'from': s, 'to': t, 'count': n}
                for (s, t), n in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]
    out = {
        'edge_count': len(counts),
        'dir_pair_count': len(dirs),
        'dir_pairs': dirs[:PAIR_TOP],
        'cycles': cycle_rows(scc_components({x for pr in dpairs for x in pr}, dpairs)),
    }
    if chosen is None:
        out['edge_cap'] = PATH_EDGE_CAP
        out['edges'] = rows(inside)[:PATH_EDGE_CAP]
    else:
        out['scope_edge_count'] = len(inside)
        out['edges'] = rows(inside)
        out['other_edge_count'] = len(outside)
        out['other_edges'] = rows(outside)[:PATH_EDGE_CAP]
    return out


# --- driver ---------------------------------------------------------------

def analyse(repo, sha, args, rules, tmp):
    entries = tree_entries(repo, sha)
    names = {path: size for path, _mode, _typ, size in entries}
    skipped = collections.Counter()
    blobs = []
    for path, mode, typ, size in entries:
        if typ != 'blob':
            skipped['submodule'] += 1
        elif mode == '120000':
            skipped['symlink'] += 1
        else:
            blobs.append(path)
    excluded, candidates = {}, []
    for path in blobs:
        ex = exclusion(path)
        if ex is None:
            candidates.append(path)
        else:
            rec = excluded.setdefault(ex[0], {'reason': ex[1], 'files': 0})
            rec['files'] += 1
    tree = extract(repo, sha, tmp)
    files, texts, ref_texts = {}, {}, {}
    for path in candidates:
        try:
            with open(os.path.join(tree, path), 'rb') as fh:
                data = fh.read()
        except FileNotFoundError:
            skipped['missing_from_archive'] += 1
            continue
        except OSError:
            skipped['unreadable'] += 1
            continue
        raw, code = measure(path, data)
        files[path] = {'lines': raw, 'code_lines': code, 'test': is_test(path)}
        if posixpath.splitext(path)[1] in PARSED_EXTS or posixpath.basename(path) == 'Cargo.toml':
            texts[path] = data.decode('utf-8', 'replace')
        if is_ref_source(path):
            ref_texts[path] = data.decode('utf-8', 'replace')

    chosen = set(matching(files, args.scope)) if args.scope else None
    edges, external, test_ext, mod_edges = scan_imports(files, texts)
    dirs = group_edges(edges, dir_key)
    languages = collections.Counter(ext_of(p) for p in files)
    importers = collections.Counter(b for _a, b in edges)
    file_comps = scc_components(set(files), edges - mod_edges)
    dir_comps = scc_components({dir_key(p) for p in files}, [(r['from'], r['to']) for r in group_edges(edges - mod_edges, dir_key)])
    flight = in_flight(repo, sha)
    gate_list = gates(tree, [p for p in files if GATE_RE.search(p)])
    proof_list, proof_skipped = proof_commands(files, tree)
    out = {
        'notes': NOTES,
        'languages': dict(sorted(languages.items())),
        'parsed': {e: n for e, n in sorted(languages.items()) if e in PARSED_EXTS},
        'unparsed': {e: n for e, n in sorted(languages.items()) if e not in PARSED_EXTS},
        'excluded': dict(sorted(excluded.items())),
        'sizes': dir_sizes(files),
        'external_test_imports': test_ext,
        'dir_edges': dirs,
        'cycles': {'dir': cycle_rows(dir_comps), 'file': cycle_rows(file_comps)},
        'fan_in': [{'file': f, 'importers': n} for f, n in
                   sorted(importers.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP]],
        'top_files_by_size': [{'file': p, 'lines': files[p]['lines'], 'code_lines': files[p]['code_lines']}
                              for p in sorted(files, key=lambda p: (-files[p]['lines'], p))[:TOP]],
        'cochange': cochange(repo, sha, set(names), args.since_days, args.max_commit_files, chosen),
        'proof_commands': proof_list,
        'proof_commands_skipped': proof_skipped,
        'path_refs': path_ref_report(path_ref_counts(ref_texts, set(names), dir_set(names)), chosen),
        'gates': gate_list,
        'surfaces': surface_rows(tree),
        'docs_found': [{'path': p, 'bytes': names[p]} for p in sorted(files) if DOC_RE.search(p) and not p.startswith('docs/snapshots/')],  # a snapshot is never evidence
        'skipped': {'count': sum(skipped.values()), 'by_reason': dict(sorted(skipped.items()))},
    }
    if not gate_list:
        out['gates_note'] = 'no architecture gate found; see proof_commands'
    if args.scope:
        out['edge_count'] = len(edges)
        out['mod_edge_count'] = len(mod_edges)
        out['external_package_count'] = len({pkg for c in external.values() for pkg in c})
        out['in_flight'] = {k: len(v) for k, v in flight.items()}
        out['scope'] = scope_report(repo, sha, args.scope, names, files, edges, texts, file_comps, flight)
    else:
        out['edges'] = [list(e) for e in sorted(edges)]
        out['mod_edges'] = [list(e) for e in sorted(mod_edges)]
        out['external_packages'] = {d: dict(sorted(c.items())) for d, c in sorted(external.items())}
        out['in_flight'] = flight
    if rules is not None:
        out['parts'] = parts_report(rules, files, edges)
    return out


def publish(out, text, force):
    """The only code that touches --out: write a temp file beside it, flush and fsync, then link it or replace with --force, so a failed write leaves the old file as it was.
    Written(replaced) when the file is in place (`replaced`: a file was there just before the replace), Refused when one is there and force is not given,
    Failed when the write or the replace fails."""
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix='.facts-', suffix='.tmp', dir=os.path.dirname(os.path.abspath(out)))
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)  # mkstemp makes it private; the file a plain write made had the user's usual mode
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if not force:
            try:
                os.link(tmp, out)
            except FileExistsError:
                return Refused(already_exists(out))
            return Written(False, {})
        replaced = os.path.lexists(out)
        os.replace(tmp, out)
        tmp = None
        return Written(replaced, {})
    except OSError as exc:
        return Failed(f'cannot write --out: {exc.strerror or exc}')
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def already_exists(out):
    return f'{out} already exists: give --force to replace it, or write to another --out'


def run(args):
    """Do the work; the outcome. A Refusal (die) anywhere inside ends it as Refused."""
    if args.out and os.path.lexists(args.out) and not args.force:
        return Refused(already_exists(args.out))  # before any analysis
    try:
        repo = git(args.repo, 'rev-parse', '--show-toplevel').strip()
    except RuntimeError:
        die(f'not a git repo: {args.repo}')
    sha = resolve(repo, args.rev) or die(f'unknown rev: {args.rev}')
    rules = read_parts(args.parts) if args.parts else None
    try:
        with tempfile.TemporaryDirectory(prefix='repo_facts-') as tmp:
            body = analyse(repo, sha, args, rules, tmp)
    except tarfile.ExtractError as exc:
        return Failed(str(exc))
    except RuntimeError as exc:
        die(str(exc))
    facts = {
        'rev_arg': args.rev,
        'rev': sha,
        'head_start': sha,
        'head_end': resolve(repo, args.rev),
        'generated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
    }
    facts.update(body)
    text = json.dumps(facts, indent=2) + '\n'
    counts = {'files': sum(facts['languages'].values()), 'edges': facts['edge_count'] if args.scope else len(facts['edges'])}
    if args.out:
        done = publish(args.out, text, args.force)
        if not isinstance(done, Written):
            return done
        done = Written(done.replaced, counts)
    else:
        done = Printed(counts)
    if args.summary:
        sys.stdout.write(summarize(facts))
    elif not args.out:
        sys.stdout.write(text)
    return done


def record_of(outcome):
    """(log outcome, exit code, the outcome's own log fields)."""
    if isinstance(outcome, Written):
        return 'ok', 0, {'replaced': outcome.replaced, **outcome.counts}
    if isinstance(outcome, Printed):
        return 'ok', 0, dict(outcome.counts)
    if isinstance(outcome, Refused):
        return 'refused', 2, {'reason': outcome.reason}
    return 'failed', 1, {'error': outcome.error}


def main(argv=None):
    """The one exit point: run, say a refusal or failure on stderr, append the one log line, return the exit code."""
    args = None
    try:
        args = parse_args(argv)
        outcome = run(args)
    except Refusal as exc:
        outcome = Refused(str(exc))
    name, code, fields = record_of(outcome)
    if isinstance(outcome, (Refused, Failed)):
        sys.stderr.write(f'repo_facts: {outcome.reason if isinstance(outcome, Refused) else outcome.error}\n')
    asked = {'out': args.out, 'force': args.force} if args and args.out else {}  # `force`: asked for, whatever came of it
    log_run('repo_facts.py', 'repo-facts', name, exit=code, **asked, **fields)
    return code


if __name__ == '__main__':
    sys.exit(main())
