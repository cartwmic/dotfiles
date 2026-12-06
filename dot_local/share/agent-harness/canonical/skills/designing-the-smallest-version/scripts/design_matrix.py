#!/usr/bin/env python3
"""design_matrix.py FILE [--label TEXT] [--as-found FILE] [--json] [--out PATH]: check, classify and render one Axiomatic Design matrix.

FILE is a markdown file with up to five tables, under `## FRs`, `## DPs`, `## X`, `## Shared` and (target only) `## Removed`. A
heading must be exactly one of those names (case-insensitive); a heading of any other name, `## X notes` too, ends the current
table. Each table has exactly its columns: a missing, unknown or repeated column is an error. Cells hold no `|`.

    ## FRs
    | id  | text                                    | dp  |
    | FR1 | A run's record survives a crash         | DP1 |
    | FR2 | A run moves on only on a verdict        | DP2 |

    ## DPs
    | id  | text                    | parts                    |
    | DP1 | append-only run journal | journal; snapshot writer |
    | DP2 | verdict gate            | gate; run state          |

    ## X
    | fr  | dp  | reason                                  | evidence        |
    | FR1 | DP2 | tuning the gate changes what is written | src/gate.py:88  |

* FRs (at least one): `dp` names the DP that delivers the FR. An empty `dp` is an FR with no DP (unmet). Two FRs may name one DP.
  More than 9 FRs gives a warning, not an error (a zigzag sub-matrix is smaller; a level-1 list should be 5 to 9).
* DPs: `parts` (optional column) lists the files or modules of the DP, split on `;`. A part in several DPs must carry, for
  each pair of those DPs, an X between them or a row under `## Shared` (`| dp1 | dp2 | reason |`, the reason why the shared
  part does not couple them). A pair with neither is a god module; the script lists it under "Fix owed".
* X: one row per off-diagonal cell, "changing DP `dp` to tune its own FR forces a change to keep FR `fr` met". This rule is
  this skill's convention, not Suh's. `reason` is one line. `evidence` is one or more of (split on `;`, `,` or space):
  `path:line` (or `path:3-9`), `cochange:<fileA>+<fileB>`, `commit:<hex sha>`, a finding id (`F-3`, `DF-2`, `U-1`; a finding of a register the design names by label is `core:F-3`). With
  `--target` it may also be a design id of DESIGN.md: a decision (`D<n>`), gap (`G<n>`), tension (`T<n>`) or requirement (`OR-<n>`,
  `IR-2`), or a row of a REQUIREMENTS.md register (`R-12`, or `core:R-12` when the design reads several): a coupling the product itself
  requires has no decision behind it, so the requirement is its evidence. A target design has no code yet, so a target X that cites only
  `path:line` is refused: it cites the decision or requirement that creates the dependency. A co-change is correlation: an X that cites only co-change is listed, and its reason must stand on
  its own. The diagonal is implied and may not be listed. An import alone is not evidence.
  The evidence check is format only: it sees that an X cites something of the right shape, not that the citation shows coupling.
* Removed (only with `--as-found`): `| fr | dp | by |`, `by` a decision id (`D<n>`). Every X of the as-found matrix that is absent from
  this one (the target) must be listed with the decision that removes it; the script refuses it otherwise, and prints the
  removed and added cells. Keep ids stable between the two tables so a cell can be matched.

Run a target matrix with `--target` (a new capability has no as-found table); giving `--as-found FILE` implies it. `--json` prints the facts instead of markdown.
Exit 0 when the input is valid, whatever the class (a coupled matrix is a finding, not an error); 1 when it is invalid
(the errors are printed); 2 on usage.

The matrix is square when the FRs and DPs pair one-to-one. Then it is uncoupled (no X), decoupled (the DP graph has no cycle:
the DP order is a topological sort, ties broken by id) or coupled (the cycles are the strongly connected components, found with
repo_facts.py's `scc_components`). Otherwise the whole is not classified and the theorem that applies is printed (Suh 1996,
App. 1-A); the FRs that do have their own DP are still classified as a paired part, and the rest are listed apart.
Every coupled block, DP delivering several FRs, shared part with no X or reason, unmet FR and non-square result is listed under "Fix owed": each needs a fix
or an owner-accepted reason in DESIGN.md. The result does not depend on the order of the rows in the file.
"""
import argparse
import heapq
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python3 -I leaves the script's folder off the path
sys.dont_write_bytecode = not sys.pycache_prefix  # the skill folder is deployed; leave no __pycache__ in it
from logged import logged  # noqa: E402  (writes one run-log record on every exit, through runlog.py)

ID_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]*$')
REGISTER_LABEL = r'(?!(?:commit|cochange|pr|issue|owner):)[a-z][a-z0-9_-]*'  # names one REQUIREMENTS.md when a design reads several
EVIDENCE_KINDS = (
    ('path:line', re.compile(r'^[^\s:]+:\d+(-\d+)?$')),
    ('cochange', re.compile(r'^cochange:[^\s+]+\+[^\s+]+$')),
    ('commit', re.compile(r'^commit:[0-9a-f]{7,40}$')),
    ('finding id', re.compile(r'^(DF-\d+|(%s:)?(F|U)-\d+)$' % REGISTER_LABEL)),
)
DESIGN_ID = re.compile(r'^((D|G|T)\d+|(OR|IR)-\d+|(%s:)?R-\d+)$' % REGISTER_LABEL)  # decision, gap, tension, owner or inferred requirement, or a REQUIREMENTS.md row
DECISION_ID = re.compile(r'^D\d+$')
MAX_LEVEL1_FRS = 9
EVIDENCE_HELP = 'path:line, cochange:<a>+<b>, commit:<hex sha> or a finding id (F-n, DF-n, U-n; a register\'s F-n and U-n may carry its label: <label>:F-n)'
TARGET_HELP = EVIDENCE_HELP + ', or (target) a design id (D<n>, G<n>, T<n>, OR-<n>, IR-<n>) or a requirement row (R-<n>, <label>:R-<n>)'


def load_scc():
    """repo_facts.scc_components, loaded by path as the other skills' scripts do."""
    path = os.path.join(HERE, 'repo_facts.py')
    if not os.path.isfile(path):
        sys.stderr.write('design_matrix: repo_facts.py not found at %s\n' % path)
        sys.exit(2)
    spec = importlib.util.spec_from_file_location('repo_facts', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.scc_components


def natural(text):
    return [int(t) if t.isdigit() else t for t in re.split(r'(\d+)', text)]


# --- input ----------------------------------------------------------------

def split_row(line):
    return [c.strip() for c in line.strip().strip('|').split('|')]


SECTIONS = {'FR': 'FRs', 'FRS': 'FRs', 'DP': 'DPs', 'DPS': 'DPs', 'X': 'X', 'REMOVED': 'Removed', 'SHARED': 'Shared'}
COLUMNS = {'FRs': ({'id', 'text', 'dp'}, set()), 'DPs': ({'id', 'text'}, {'parts'}), 'X': ({'fr', 'dp', 'reason', 'evidence'}, set()),
           'Removed': ({'fr', 'dp', 'by'}, set()), 'Shared': ({'dp1', 'dp2', 'reason'}, set())}


def check_header(section, header):
    need, may = COLUMNS[section]
    problems = []
    if len(set(header)) != len(header):
        problems.append('repeated column(s) %s' % ', '.join(sorted({h for h in header if header.count(h) > 1})))
    if need - set(header):
        problems.append('missing column(s) %s' % ', '.join(sorted(need - set(header))))
    if set(header) - need - may:
        problems.append('unknown column(s) %s' % ', '.join(sorted(set(header) - need - may)))
    if problems:
        raise ValueError('%s table: %s (columns: %s)' % (section, '; '.join(problems), ', '.join(sorted(need | may))))


def parse_markdown(text):
    """{'frs': [...], 'dps': [...], 'x': [...], 'removed': [...]} from the tables; raises ValueError. Any heading ends the table."""
    tables, current, header = {}, None, None
    for line in text.splitlines():
        stripped = line.strip()
        heading = re.match(r'^#{1,6}\s*(.*)$', stripped)
        if heading:
            current = SECTIONS.get(heading.group(1).strip().rstrip(':').strip().upper())
            if current:
                tables[current] = []
            header = None
            continue
        if current is None or not stripped.startswith('|'):
            continue
        cells = split_row(stripped)
        if all(re.fullmatch(r':?-{2,}:?', c) for c in cells if c) and any(cells):
            continue
        if header is None:
            header = [c.lower() for c in cells]
            check_header(current, header)
            continue
        if len(cells) != len(header):
            raise ValueError('%s table: row has %d cells, header has %d: %s' % (current, len(cells), len(header), stripped))
        tables[current].append(dict(zip(header, cells)))
    missing = [k for k in ('FRs', 'DPs') if k not in tables]
    if missing:
        raise ValueError('no `## %s` section found' % '` or `## '.join(missing))
    return {'frs': tables['FRs'], 'dps': tables['DPs'], 'x': tables.get('X', []), 'removed': tables.get('Removed', []),
            'shared': tables.get('Shared', [])}


def load(path):
    with open(path, encoding='utf-8') as fh:
        return parse_markdown(fh.read())


def clean(value):
    return value.strip() if isinstance(value, str) else ''


def validate(data, target=False):
    """(model, errors). The model holds cleaned rows; errors are strings, all of them, in a stable order."""
    errors = []
    frs, dps, xs = [], [], []
    if not data['frs']:
        errors.append('no FRs: a matrix needs at least one FR')
    for kind, rows, out in (('FR', data['frs'], frs), ('DP', data['dps'], dps)):
        seen = set()
        for i, row in enumerate(rows, 1):
            rid = clean(row.get('id'))
            if not ID_RE.match(rid):
                errors.append('%s row %d: id %r is empty or not a plain id' % (kind, i, rid))
                continue
            if rid in seen:
                errors.append('%s %s: listed twice' % (kind, rid))
                continue
            seen.add(rid)
            item = {'id': rid, 'text': clean(row.get('text'))}
            if not item['text']:
                errors.append('%s %s: text is empty' % (kind, rid))
            if kind == 'FR':
                item['dp'] = clean(row.get('dp'))
            else:
                parts = row.get('parts') or []
                if isinstance(parts, str):
                    parts = parts.split(';')
                item['parts'] = sorted({p.strip() for p in parts if p.strip()})
            out.append(item)
    dp_ids = {d['id'] for d in dps}
    fr_ids = {f['id'] for f in frs}
    for f in frs:
        if f['dp'] and f['dp'] not in dp_ids:
            errors.append('FR %s: dp %s is not in the DP table' % (f['id'], f['dp']))
    own = {f['id']: f['dp'] for f in frs}
    seen_cells = set()
    for i, row in enumerate(data['x'], 1):
        fr, dp = clean(row.get('fr')), clean(row.get('dp'))
        where = 'X row %d (%s, %s)' % (i, fr, dp)
        if fr not in fr_ids or dp not in dp_ids:
            errors.append('%s: %s is not in the %s table' % (where, fr if fr not in fr_ids else dp, 'FR' if fr not in fr_ids else 'DP'))
            continue
        if own.get(fr) == dp:
            errors.append('%s: FR %s is delivered by %s; the diagonal is implied, do not list it' % (where, fr, dp))
            continue
        if (fr, dp) in seen_cells:
            errors.append('%s: listed twice' % where)
            continue
        seen_cells.add((fr, dp))
        reason, evidence = clean(row.get('reason')), clean(row.get('evidence'))
        if not reason:
            errors.append('%s: reason is missing' % where)
        elif '\n' in reason:
            errors.append('%s: reason is more than one line' % where)
        tokens = [t for t in re.split(r'[;,\s]+', evidence) if t]
        if not tokens:
            errors.append('%s: evidence is missing; give %s' % (where, EVIDENCE_HELP))
        for token in tokens:
            if DESIGN_ID.match(token) and not target:
                errors.append('%s: evidence %r is a design id, which only a target matrix may cite: run with --target (or --as-found)' % (where, token))
            elif not any(rx.match(token) for _, rx in EVIDENCE_KINDS) and not (target and DESIGN_ID.match(token)):
                errors.append('%s: evidence %r is none of %s' % (where, token, TARGET_HELP if target else EVIDENCE_HELP))
        if target and tokens and all(EVIDENCE_KINDS[0][1].match(t) for t in tokens):
            errors.append('%s: a target X needs a reason, not only code: the target design has no code yet, so also cite the decision or '
                          'requirement that creates the dependency (D<n>, OR-<n>, ...)' % where)
        xs.append({'fr': fr, 'dp': dp, 'reason': reason, 'evidence': tokens})
    part_dps = {}
    for d in dps:
        for p in d['parts']:
            part_dps.setdefault(p, set()).add(d['id'])
    shared, seen_pairs = [], set()
    for i, row in enumerate(data.get('shared', []), 1):
        a, b = sorted((clean(row.get('dp1')), clean(row.get('dp2'))), key=natural)
        where = 'Shared row %d (%s, %s)' % (i, a, b)
        if a not in dp_ids or b not in dp_ids or a == b:
            errors.append('%s: two different DPs of the DP table are needed' % where)
        elif not any({a, b} <= v for v in part_dps.values()):
            errors.append('%s: these DPs share no part' % where)
        elif (a, b) in seen_pairs:
            errors.append('%s: listed twice' % where)
        elif not clean(row.get('reason')):
            errors.append('%s: reason is missing' % where)
        else:
            seen_pairs.add((a, b))
            shared.append({'dp1': a, 'dp2': b, 'reason': clean(row.get('reason'))})
    return {'frs': frs, 'dps': dps, 'x': xs, 'shared': shared}, errors


def check_removed(as_found, target_model, removed_rows):
    """(removed, added, errors): X cells of the as-found matrix missing from the target need a `Removed` row naming a decision."""
    errors = []
    before = {(c['fr'], c['dp']): c for c in as_found['x']}
    after = {(c['fr'], c['dp']): c for c in target_model['x']}
    by = {}
    for i, row in enumerate(removed_rows, 1):
        fr, dp, who = clean(row.get('fr')), clean(row.get('dp')), clean(row.get('by'))
        where = 'Removed row %d (%s, %s)' % (i, fr, dp)
        if (fr, dp) not in before:
            errors.append('%s: the as-found matrix has no such X' % where)
        elif (fr, dp) in after:
            errors.append('%s: the target still has this X' % where)
        elif not DECISION_ID.match(who):
            errors.append('%s: `by` must be a decision id of DESIGN.md (D<n>, ...), not %r' % (where, who))
        else:
            by[(fr, dp)] = who
    removed = []
    for cell in sorted(set(before) - set(after), key=lambda k: (natural(k[0]), natural(k[1]))):
        if cell not in by:
            errors.append('X (%s, %s) is in the as-found matrix and gone from the target: list it under `## Removed` with the decision that removes it' % cell)
        removed.append({'fr': cell[0], 'dp': cell[1], 'by': by.get(cell, ''), 'reason': before[cell]['reason']})
    added = [{'fr': k[0], 'dp': k[1], 'reason': after[k]['reason'], 'evidence': after[k]['evidence']}
             for k in sorted(set(after) - set(before), key=lambda k: (natural(k[0]), natural(k[1])))]
    return removed, added, errors


# --- analysis -------------------------------------------------------------

def topo_blocks(nodes, edges, scc_components):
    """(blocks, coupled): blocks is the ordered list of node groups (a cycle is one group), sources first, ties by natural id."""
    comps = scc_components(set(nodes), edges)
    block_of = {n: [n] for n in nodes}
    for comp in comps:
        for n in comp:
            block_of[n] = comp
    key = {id(b): b for b in block_of.values()}
    names = {id(b): tuple(sorted(b, key=natural)) for b in key.values()}
    succ = {i: set() for i in key}
    indeg = {i: 0 for i in key}
    for a, b in edges:
        ia, ib = id(block_of[a]), id(block_of[b])
        if ia != ib and ib not in succ[ia]:
            succ[ia].add(ib)
            indeg[ib] += 1
    heap = [(natural(names[i][0]), i) for i in key if indeg[i] == 0]
    heapq.heapify(heap)
    order = []
    while heap:
        _, i = heapq.heappop(heap)
        order.append(list(names[i]))
        for j in sorted(succ[i]):
            indeg[j] -= 1
            if indeg[j] == 0:
                heapq.heappush(heap, (natural(names[j][0]), j))
    return order, [sorted(c, key=natural) for c in comps]


def analyse(model, scc_components):
    res = analyse_matrix(model, scc_components)
    owed = []
    for block in res['blocks']:
        owed.append('coupled block {%s}' % ', '.join(block))
    for dp, v in res['dps_serving_several_frs'].items():
        owed.append('DP %s delivers several FRs (%s)' % (dp, ', '.join(v)))
    for fr in res['unmet_frs']:
        owed.append('FR %s has no DP' % fr)
    for part, pairs in res['shared_parts_unexplained'].items():
        for a, b in pairs:
            owed.append('part %s is in %s and %s with neither an X between them nor a `## Shared` reason' % (part, a, b))
    if res['class'] == 'not classified':
        owed.append('the matrix is not square, so it is not classified')
    res['fix_owed'] = owed
    return res


def analyse_matrix(model, scc_components):
    frs = sorted(model['frs'], key=lambda f: natural(f['id']))
    dps = sorted(model['dps'], key=lambda d: natural(d['id']))
    delivers = {}
    for f in frs:
        if f['dp']:
            delivers.setdefault(f['dp'], []).append(f['id'])
    unmet = [f['id'] for f in frs if not f['dp']]
    removal = [d['id'] for d in dps if d['id'] not in delivers]
    shared = {d: sorted(v, key=natural) for d, v in delivers.items() if len(v) > 1}
    part_use = {}
    for d in dps:
        for p in d['parts']:
            part_use.setdefault(p, []).append(d['id'])
    parts_shared = {p: v for p, v in sorted(part_use.items()) if len(v) > 1}
    xset = {(c['fr'], c['dp']) for c in model['x']}
    own_frs = {}
    for f in frs:
        own_frs.setdefault(f['dp'], []).append(f['id'])
    reasons = {(c['dp1'], c['dp2']) for c in model.get('shared', [])}
    unexplained = {}
    for part, ids in parts_shared.items():
        ids = sorted(ids, key=natural)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                has_x = any((fr, b) in xset for fr in own_frs.get(a, [])) or any((fr, a) in xset for fr in own_frs.get(b, []))
                if not has_x and (a, b) not in reasons:
                    unexplained.setdefault(part, []).append([a, b])
    cochange_only = [{'fr': c['fr'], 'dp': c['dp']} for c in model['x'] if all(e.startswith('cochange:') for e in c['evidence'])]
    res = {'frs': frs, 'dps': dps, 'x': sorted(model['x'], key=lambda c: (natural(c['fr']), natural(c['dp']))),
           'unmet_frs': unmet, 'removal_candidates': removal, 'dps_serving_several_frs': shared,
           'parts_in_several_dps': parts_shared, 'shared_parts_unexplained': unexplained,
           'shared_reasons': sorted(model.get('shared', []), key=lambda c: (natural(c['dp1']), natural(c['dp2']))),
           'x_cochange_only': sorted(cochange_only, key=lambda c: (natural(c['fr']), natural(c['dp']))), 'warnings': []}
    if len(frs) > MAX_LEVEL1_FRS:
        res['warnings'].append('%d FRs: a level-1 list should have 5 to 9 (fine for a zigzag sub-matrix)' % len(frs))
    n_fr, n_dp = len(frs), len(dps)
    # the paired part: FRs whose DP delivers that FR alone. When the whole is square it is the whole.
    pair = {f['dp']: f['id'] for f in frs if f['dp'] and len(delivers[f['dp']]) == 1}
    fr_dp = {fr: dp for dp, fr in pair.items()}
    edges = [(c['dp'], fr_dp[c['fr']]) for c in res['x'] if c['fr'] in fr_dp and c['dp'] in pair]
    blocks, coupled = topo_blocks(sorted(pair, key=natural), edges, scc_components)
    paired_order = [dp for block in blocks for dp in block]
    if not pair:
        paired_class = None
    elif coupled:
        paired_class = 'coupled'
    elif edges:
        paired_class = 'decoupled'
    else:
        paired_class = 'uncoupled'
    res['pair'] = pair
    res['order'] = paired_order + [d['id'] for d in dps if d['id'] not in pair]
    res['blocks'] = coupled
    res['paired_class'] = paired_class
    res['x_outside_matrix'] = [{'fr': c['fr'], 'dp': c['dp']} for c in res['x'] if c['fr'] not in fr_dp or c['dp'] not in pair]
    if n_fr == n_dp and not unmet and not shared:
        res['class'] = paired_class
        res['theorem'] = None
        return res
    res['class'] = 'not classified'
    if n_dp < n_fr:
        res['theorem'] = ('More FRs than DPs (%d FRs, %d DPs). Theorem 1 (Suh 1996, App. 1-A): the design is then coupled, '
                          'or some FRs cannot be met.' % (n_fr, n_dp))
    elif n_dp > n_fr:
        res['theorem'] = ('More DPs than FRs (%d DPs, %d FRs). Theorem 3: the design is then redundant (a DP serves no FR) or coupled.'
                          % (n_dp, n_fr))
    else:
        res['theorem'] = ('%d DPs for %d FRs, but they do not pair one-to-one (an FR with no DP, or one DP delivering several FRs). '
                          'Theorem 4: an ideal design has as many DPs as FRs, one each.' % (n_dp, n_fr))
    return res


# --- output ---------------------------------------------------------------

def cell(text):
    return text.replace('|', '\\|')


def describe(cls, order, blocks):
    if cls == 'uncoupled':
        return 'uncoupled. Every FR has its own DP and no off-diagonal X; the DPs can be set in any order.'
    if cls == 'decoupled':
        return 'decoupled. DP order (set earlier ones first): %s.' % ' -> '.join(order)
    return ('coupled. Coupled blocks (strongly connected): %s. Order of the DPs, with each block kept together: %s.'
            % ('; '.join('{%s}' % ', '.join(b) for b in blocks), ' -> '.join(order)))


def render(res, label):
    out = ['#### %s' % label, '']
    pair = res['pair']
    in_matrix = [d for d in res['order'] if d in pair]
    if res['class'] == 'not classified':
        out.append('Classification: not classified as a whole. %s' % res['theorem'])
        if res['paired_class']:
            out.append('The %d FR(s) that have a DP of their own (%s) are %s' % (len(pair), ', '.join(sorted(pair.values(), key=natural)),
                                                                              describe(res['paired_class'], in_matrix, res['blocks'])))
        else:
            out.append('No FR has a DP of its own, so no part is classified.')
        out.append('')
    else:
        out += ['Classification: ' + describe(res['class'], in_matrix, res['blocks']), '']
    rows = [pair[d] for d in in_matrix] if pair else [f['id'] for f in res['frs']]
    cols = in_matrix if pair else list(res['order'])
    own = {f['id']: f['dp'] for f in res['frs']}
    xset = {(c['fr'], c['dp']) for c in res['x']}
    out.append('| | ' + ' | '.join(cols) + ' |')
    out.append('|---|' + '---|' * len(cols))
    for fr in rows:
        marks = ['X' if own[fr] == dp or (fr, dp) in xset else '0' for dp in cols]
        out.append('| **%s** | %s |' % (fr, ' | '.join(marks)))
    out.append('')
    out.append('| FR | text | DP | text | parts |')
    out.append('|---|---|---|---|---|')
    dp_by_id = {d['id']: d for d in res['dps']}
    for fr in rows + [f['id'] for f in res['frs'] if f['id'] not in rows]:
        f = next(f for f in res['frs'] if f['id'] == fr)
        d = dp_by_id.get(f['dp'])
        out.append('| %s | %s | %s | %s | %s |' % (fr, cell(f['text']), f['dp'] or '(none)', cell(d['text']) if d else '', cell('; '.join(d['parts'])) if d else ''))
    for dp in res['removal_candidates']:
        d = dp_by_id[dp]
        out.append('| (none) | | %s | %s | %s |' % (dp, cell(d['text']), cell('; '.join(d['parts']))))
    out.append('')
    if res['x']:
        out += ['Off-diagonal X (this skill\'s rule: changing the DP to tune its own FR forces a change to keep the FR met):', '',
                '| FR | DP | reason | evidence |', '|---|---|---|---|']
        for c in res['x']:
            out.append('| %s | %s | %s | %s |' % (c['fr'], c['dp'], cell(c['reason']), cell('; '.join(c['evidence']))))
        out.append('')
    notes = []
    if res['unmet_frs']:
        notes.append('FRs with no DP: %s.' % ', '.join(res['unmet_frs']))
    for dp in res['removal_candidates']:
        into = sorted((c['fr'] for c in res['x'] if c['dp'] == dp), key=natural)
        notes.append('DP %s serves no FR (removal candidate)%s.' % (dp, '; it still affects %s, so keep those FRs met if it goes' % ', '.join(into) if into else ''))
    for dp, v in res['dps_serving_several_frs'].items():
        notes.append('DP %s delivers several FRs (%s): coupled or integrated; check the X cells.' % (dp, ', '.join(v)))
    for part, v in res['parts_in_several_dps'].items():
        notes.append('Part %s sits in several DPs (%s): that is not coupling by itself, but each pair needs an X or a reason.' % (part, ', '.join(v)))
    for c in res['shared_reasons']:
        notes.append('Shared part, no coupling (%s, %s): %s' % (c['dp1'], c['dp2'], c['reason']))
    if res['class'] == 'not classified' and res['x_outside_matrix']:
        notes.append('X cells left out of the matrix above (their FR or DP is not paired): %s.' % ', '.join('(%s, %s)' % (c['fr'], c['dp']) for c in res['x_outside_matrix']))
    for c in res['x_cochange_only']:
        notes.append('X (%s, %s) cites only co-change, which is correlation: its reason has to stand on its own.' % (c['fr'], c['dp']))
    notes += ['Warning: ' + w + '.' for w in res['warnings']]
    if notes:
        out += ['- ' + n for n in notes] + ['']
    if res['fix_owed']:
        out += ['Fix owed (each needs a fix, or a reason the owner accepted, in DESIGN.md):', ''] + ['- ' + o for o in res['fix_owed']] + ['']
    changes = res.get('changes')
    if changes is not None:
        out += ['Changes from the as-found matrix:', '']
        for c in changes['removed']:
            out.append('- removed X (%s, %s) by %s: %s' % (c['fr'], c['dp'], c['by'], c['reason']))
        for c in changes['added']:
            out.append('- added X (%s, %s): %s [%s]' % (c['fr'], c['dp'], c['reason'], '; '.join(c['evidence'])))
        if not changes['removed'] and not changes['added']:
            out.append('- none')
        out.append('')
    return '\n'.join(out).rstrip() + '\n'


def cli(argv, stats):
    """The command line: returns the exit code and puts the run's key figures in `stats` (logged.py writes the log record)."""
    ap = argparse.ArgumentParser(description='Check, classify and render one Axiomatic Design matrix (see the module docstring for the input format). '
                                 'The evidence check is format only: it sees that an X cites something, not that the citation shows coupling.')
    ap.add_argument('file', help='markdown tables of FRs, DPs and X cells')
    ap.add_argument('--target', action='store_true', help='this is a target matrix (mode B has no --as-found): X evidence may be a DESIGN.md id (D<n>, G<n>, T<n>, OR-<n>) and must not be only path:line')
    ap.add_argument('--as-found', metavar='FILE', help='the as-found table; FILE is then the target, and every X it drops must name the decision that removes it')
    ap.add_argument('--label', default='Design matrix', help='heading of the rendered block, e.g. "As found" or "Target"')
    ap.add_argument('--json', action='store_true', help='print the facts as JSON instead of markdown')
    ap.add_argument('--out', help='write the output here instead of stdout')
    args = ap.parse_args(argv[1:])
    try:
        data = load(args.file)
    except (OSError, ValueError) as exc:
        sys.stderr.write('design_matrix: %s\n' % exc)
        stats['reason'] = 'unreadable input'
        return 1
    model, errors = validate(data, target=args.target or bool(args.as_found))
    if data['removed'] and not args.as_found:
        errors.append('a `## Removed` table needs --as-found')
    changes = None
    if args.as_found and not errors:
        try:
            before, before_errors = validate(load(args.as_found))
        except (OSError, ValueError) as exc:
            sys.stderr.write('design_matrix: %s\n' % exc)
            stats['reason'] = 'unreadable as-found input'
            return 1
        errors += ['as-found: ' + e for e in before_errors]
        if not before_errors:
            removed, added, more = check_removed(before, model, data['removed'])
            errors += more
            changes = {'removed': removed, 'added': added}
    if errors:
        sys.stderr.write('design_matrix: %d problem(s) in %s\n' % (len(errors), args.file))
        for e in errors:
            sys.stderr.write('  - %s\n' % e)
        stats['errors'] = len(errors)
        return 1
    res = analyse(model, load_scc())
    if changes is not None:
        res['changes'] = changes
    for w in res['warnings']:
        sys.stderr.write('design_matrix: warning: %s\n' % w)
    text = json.dumps(res, indent=2, sort_keys=True) + '\n' if args.json else render(res, args.label)
    if args.out:
        try:
            with open(args.out, 'w', encoding='utf-8') as fh:
                fh.write(text)
        except OSError as exc:
            sys.stderr.write('design_matrix: cannot write --out: %s\n' % exc.strerror)
            stats['reason'] = 'cannot write --out'
            return 2
    else:
        sys.stdout.write(text)
    stats.update(frs=len(res['frs']), dps=len(res['dps']), x=len(res['x']), cls=res['class'])
    return 0


def main(argv=None):
    return logged('design_matrix.py', 'render', cli, [sys.argv[0]] + list(sys.argv[1:] if argv is None else argv))


if __name__ == '__main__':
    sys.exit(main())
