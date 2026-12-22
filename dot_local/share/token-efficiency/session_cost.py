#!/usr/bin/env python3
"""session-cost: list-price cost per agent seat, over two windows, from usage.sqlite (built by collect.py).

  session-cost                      last 7 days next to the 7 days before
  session-cost --days 3             windows of 3 days
  session-cost --since ISO --until ISO    one window, e.g. the published baseline
  session-cost --refresh [--workers N]   run collect.py first (4 scanner processes unless N says otherwise) so the last hour is in
  session-cost --snapshot [DIR]     write today's snapshot (JSON) to DIR and say where; the daily timer does this
  session-cost workstreams --since DATE [--until DATE]
                                    list-price spend per coordinator workstream (collects first; see workstreams.py)
  session-cost thread THREAD [--json]
                                    tokens and list-price cost of one T3 thread and its child threads (see README, "Per-thread usage")

Seats, list prices and request counting are analyze.py's (one source). List price is what the tokens would cost
at public per-token rates; it is not subscription billing.
"""
import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import collect  # noqa: E402
from analyze import COMPLETE_FROM, fmt, load_files, load_requests, newest_request, parse_ts  # noqa: E402

SNAPSHOT_DIR = os.path.expanduser('~/.local/share/token-efficiency-snapshots')
T3_DB = os.path.expanduser('~/.t3/userdata/statev2.sqlite')


def default_ledger():
    """The coordinator ledger to read: <COORDINATOR_STATE_DIR>/ledger.sqlite when that is set, else none. No folder under the home is assumed: a machine with no
    coordinator reports every session's spend as 'no workstream' and reads no coordinator state."""
    state = os.environ.get('COORDINATOR_STATE_DIR')
    return os.path.join(state, 'ledger.sqlite') if state else None

STALE_AFTER = timedelta(hours=36)   # the daily timer runs every 24 hours: at this age a run was missed
PST = timedelta(hours=8)   # the harness counts days in PST (UTC-8), all year


def iso(dt):
    """UTC ISO with milliseconds, the same shape as the timestamps in usage.sqlite (so string comparison is exact)."""
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + '%03dZ' % (dt.microsecond // 1000)


def short(ts):
    return ts[:16] + 'Z'


def stale_line(newest, now):
    """The STALE line for data whose newest request is at `newest` (None: no requests), or None when it is fresh. The age is the data's own: a copy of the file has a new file time."""
    if newest is None:
        return 'STALE: the usage database holds no requests.'
    age = now - parse_ts(newest)
    if age < STALE_AFTER:
        return None
    hours = age.total_seconds() / 3600
    return ('STALE: the usage data is %s old (newest request %s; the limit is %d hours). The numbers below miss everything since then.'
            % ('%d hours' % hours if hours < 72 else '%d days' % (hours // 24), short(newest), STALE_AFTER.total_seconds() // 3600))


def print_if_stale(rep, now):
    """Print the STALE line when the report's data is old; return whether it was."""
    line = stale_line(rep['newest_request'], now)
    if line:
        print(line)
    return line is not None


def pst_day(dt):
    return (dt - PST).strftime('%Y-%m-%d')


def first_complete_pst_day(complete_from):
    """The first whole PST day that starts at or after the moment logs became complete."""
    t = parse_ts(complete_from)
    day_start = (t - PST).replace(hour=0, minute=0, second=0, microsecond=0) + PST
    return pst_day(day_start if day_start >= t else day_start + timedelta(days=1))


def window_stats(reqs, name, since, until, clipped=False):
    seats = defaultdict(lambda: dict(requests=0, list_usd=0.0, ctx=0))
    for r in reqs:
        s = seats[r['seat']]
        s['requests'] += 1
        s['list_usd'] += r['usd']
        s['ctx'] += r['ctx']
    first = min((r['ts'] for r in reqs), default=None)
    last = max((r['ts'] for r in reqs), default=None)
    # days = first request to last request in the window: the divisor analyze.py's "per day" uses, so numbers match the baseline
    days = (parse_ts(last) - parse_ts(first)).total_seconds() / 86400 if len(reqs) > 1 else 0
    total = dict(requests=sum(s['requests'] for s in seats.values()), list_usd=sum(s['list_usd'] for s in seats.values()),
                 ctx=sum(s['ctx'] for s in seats.values()))
    out = dict(name=name, since=since, until=until, clipped=clipped, first_request=first, last_request=last, days=days, seats={}, total=None)
    for seat, s in list(seats.items()) + ([('all', total)] if reqs else []):
        row = dict(requests=s['requests'], list_usd=s['list_usd'], avg_prompt=s['ctx'] / s['requests'] if s['requests'] else 0,
                   usd_per_day=s['list_usd'] / days if days else None)
        if seat == 'all':
            out['total'] = row
        else:
            out['seats'][seat] = row
    return out


def per_day(reqs):
    days = defaultdict(lambda: defaultdict(lambda: dict(requests=0, list_usd=0.0, ctx=0)))
    for r in reqs:
        d = days[r['day']][r['seat']]
        d['requests'] += 1
        d['list_usd'] += r['usd']
        d['ctx'] += r['ctx']
    return {day: {seat: dict(requests=v['requests'], list_usd=v['list_usd'], avg_prompt=v['ctx'] / v['requests'])
                  for seat, v in sorted(seats.items())} for day, seats in sorted(days.items())}


def build_report(db_path, now, days=7, since=None, until=None):
    """Everything in it comes from one open database, so a new database put in place meanwhile cannot mix in. The file time is read before it is opened: at worst it is older than the data."""
    collected = datetime.fromtimestamp(os.path.getmtime(db_path), timezone.utc).strftime('%Y-%m-%dT%H:%MZ')
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    files = load_files(db)
    start_ok = iso(parse_ts(COMPLETE_FROM))
    if since:
        spans = [('window', when(since), when(until) if until else iso(now))]
    else:
        spans = [('last %dd' % days, iso(now - timedelta(days=days)), iso(now)),
                 ('prior %dd' % days, iso(now - timedelta(days=2 * days)), iso(now - timedelta(days=days)))]
    windows = []
    for name, lo, hi in spans:
        clipped = lo < start_ok   # before COMPLETE_FROM the logs are partial: not counted
        cut = max(lo, start_ok)
        reqs = load_requests(db, files, cut, hi) if cut < hi else []
        windows.append(window_stats(reqs, name, lo, hi, clipped))
    everything = load_requests(db, files, start_ok, iso(now))
    newest = newest_request(db)
    db.close()
    return dict(generated_at=iso(now), collected=collected, newest_request=newest, pst_day=pst_day(now), complete_from=COMPLETE_FROM,
                first_complete_pst_day=first_complete_pst_day(COMPLETE_FROM), windows=windows, days=per_day(everything))


def money(v):
    return '-' if v is None else ('$%.0f' % v if v >= 10 else '$%.2f' % v)


def change(new, old):
    if new is None or old is None:
        return '-'
    if not old:
        return 'new' if new else '-'
    return '%+.0f%%' % (100 * (new - old) / old)


def render(rep):
    out = ['session-cost: list-price cost per agent seat, from the Claude Code logs on this host.',
           'List price = what the tokens would cost at public per-token rates. It is NOT subscription billing.',
           '$/day = window list $ / days between the first and last request in the window. Avg prompt = input + cache tokens per request.',
           'Logs are complete from %s (first complete PST day: %s). Earlier logs are partial and are not counted.'
           % (short(rep['complete_from']), rep['first_complete_pst_day'])]
    out.append('Data collected: %s.' % rep['collected'])
    out.append('Newest request: %s.' % (rep['newest_request'] or 'none'))   # stewards.ts reads this line
    out.append('')
    ws = rep['windows']
    for w in ws:
        if w['total']:
            out.append('%-9s %s to %s, %d requests over %.2f days, list $%.0f%s'
                       % (w['name'] + ':', short(w['first_request']), short(w['last_request']), w['total']['requests'], w['days'],
                          w['total']['list_usd'], ' (starts where complete logs start, not %s)' % short(w['since']) if w['clipped'] else ''))
        else:
            out.append('%-9s no requests counted (%s to %s; logs before %s are partial and are not counted)'
                       % (w['name'] + ':', short(w['since']), short(w['until']), short(rep['complete_from'])))
    out.append('')
    seats = []
    for w in ws:
        seats += [s for s in sorted(w['seats'], key=lambda k: -w['seats'][k]['list_usd']) if s not in seats]
    seats.append('all')
    head = ['seat']
    for w in ws:
        head += ['%s $/day' % w['name'], 'avg prompt', 'list $']
    if len(ws) == 2:
        head.append('$/day change')
    rows = []
    for seat in seats:
        row = [seat]
        cells = []
        for w in ws:
            x = w['total'] if seat == 'all' else w['seats'].get(seat)
            x = x or None
            if x is None:
                row += ['-', '-', '-']
                cells.append(None)
            else:
                row += [money(x['usd_per_day']), fmt(x['avg_prompt']), money(x['list_usd'])]
                cells.append(x['usd_per_day'])
        if len(ws) == 2:
            row.append(change(cells[0], cells[1]))
        rows.append(row)
    widths = [max(len(str(r[i])) for r in [head] + rows) for i in range(len(head))]
    for r in [head, None] + rows:
        out.append('-' * (sum(widths) + 2 * (len(widths) - 1)) if r is None
                   else '  '.join(str(c).ljust(widths[i]) if i == 0 else str(c).rjust(widths[i]) for i, c in enumerate(r)))
    return '\n'.join(out)


def write_snapshot(rep, directory):
    """One file per PST day, written whole and moved into place. A rerun the same day replaces that day's file; no other file is touched."""
    import tempfile  # only a snapshot run needs it (about 10 ms of import CPU)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, rep['pst_day'] + '.json')
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.snapshot-', suffix='.tmp')
    with os.fdopen(fd, 'w') as fh:
        json.dump(rep, fh, indent=1)
        fh.write('\n')
    os.replace(tmp, path)
    return path


def when(text):
    """A date (UTC midnight) or an ISO time, as the ISO shape usage.sqlite uses."""
    return iso(parse_ts(text if 'T' in text else text + 'T00:00:00Z'))


def workstreams_main(argv):
    import uuid  # with workstreams (about 20 ms of import CPU), only this subcommand needs them
    import workstreams
    ap = argparse.ArgumentParser(prog='session-cost workstreams', description='List-price spend per coordinator workstream.')
    ap.add_argument('--since', required=True, help='start: a date (UTC midnight) or an ISO UTC time')
    ap.add_argument('--until', default=None, help='end (default: now)')
    ap.add_argument('--db', default=os.path.join(collect.STATE_DIR, 'usage.sqlite'))
    ap.add_argument('--t3-db', default=T3_DB, help='T3 database, opened read-only (default %s)' % T3_DB)
    ap.add_argument('--ledger', default=default_ledger(), help='coordinator ledger, opened read-only (default: $COORDINATOR_STATE_DIR/ledger.sqlite when set, else none: every session is then "no workstream")')
    ap.add_argument('--no-collect', action='store_true', help='use the usage database as it is; by default collect.py runs first')
    collect.add_workers_argument(ap)
    a = ap.parse_args(argv)
    run_id, started, outcome, rep, error, stale = uuid.uuid4().hex[:12], time.time(), 'failed', None, None, None
    try:
        if not a.no_collect:
            with contextlib.redirect_stdout(sys.stderr):   # collect prints its own counts; keep stdout for the report
                collect.main(os.path.dirname(os.path.abspath(a.db)), a.workers)
        for label, path in (('usage database', a.db), ('T3 database', a.t3_db), ('ledger', a.ledger)):
            if path is not None and not os.path.exists(path):
                sys.exit('session-cost workstreams: %s not found at %s' % (label, path))
        since = when(a.since)
        until = when(a.until) if a.until else iso(datetime.now(timezone.utc))
        mtime = datetime.fromtimestamp(os.path.getmtime(a.db), timezone.utc).strftime('%Y-%m-%dT%H:%MZ')   # before the database is opened, as in build_report
        rep = workstreams.build(a.db, workstreams.load_t3(a.t3_db), workstreams.load_ledger(a.ledger) if a.ledger else {}, since, until)
        stale = print_if_stale(rep, datetime.now(timezone.utc))
        print(workstreams.render(rep, a.db, mtime))
        outcome = 'ok'
    except BaseException as e:   # say why in the log, then let the failure go on as it was
        error = str(e) if isinstance(e, SystemExit) else '%s: %s' % (type(e).__name__, e)
        raise
    finally:
        record = dict(ts=iso(datetime.now(timezone.utc)), run=run_id, action='workstreams', outcome=outcome, db=a.db, collected=not a.no_collect,
                      seconds=round(time.time() - started, 1), asked_since=a.since, asked_until=a.until)
        if error:
            record['error'] = error
        if rep:
            record.update(since=rep['since'], until=rep['until'], sessions=rep['sessions'], requests=rep['total']['requests'],
                          list_usd=round(rep['total']['usd'], 2), unmapped_share=round(workstreams.unmapped_share(rep), 4), stale=stale)
        collect.log_action(collect.STATE_DIR, record)

THREAD_NULL_REASONS = ('provider-not-claude', 'no-thread', 'no-session-file', 'db-unreadable')


def thread_usage(thread, t3_db, projects_root, now=None):
    """Tokens and list-price cost of one T3 thread and its descendants, read from T3's own database (read-only) and the Claude transcripts.
    Returns a dict with `schema: 1`. When nothing can be read: `usage: None` and a `reason` from THREAD_NULL_REASONS (never zero tokens)."""
    import glob
    from collections import Counter
    import analyze
    sys.path.insert(0, os.path.join(HERE, '..', 'workstream-rank'))
    from t3_lineage import parent_from_payload, readonly
    now = now or time.time()
    null = lambda reason, skipped=None: dict(schema=1, thread=thread, usage=None, reason=reason, **(dict(skipped=skipped) if skipped else {}))  # noqa: E731
    try:
        db = readonly(t3_db)
        children, known = defaultdict(list), set()
        for tid, payload in db.execute('select thread_id, payload_json from orchestration_v2_projection_threads'):
            known.add(tid)
            parent = parent_from_payload(payload)
            if parent:
                children[parent].append(tid)
        if thread not in known:
            db.close()
            return null('no-thread')
        tree, queue = [], [thread]
        while queue:                       # the seen-set stops a loop
            t = queue.pop(0)
            if t in tree:
                continue
            tree.append(t)
            queue.extend(sorted(children.get(t, [])))
        natives, skipped = [], []
        for t in tree:
            for driver, payload in db.execute('select driver, payload_json from orchestration_v2_projection_provider_threads where thread_id = ? order by provider_thread_id', (t,)):
                d = json.loads(payload)
                if (driver or d.get('driver')) != 'claudeAgent':
                    if dict(thread=t, reason='provider-not-claude') not in skipped:
                        skipped.append(dict(thread=t, reason='provider-not-claude'))
                    continue
                nid = (d.get('nativeThreadRef') or {}).get('nativeId') or ''
                if not nid or nid.startswith('pending:') or nid in [n for n, _ in natives]:
                    continue
                natives.append((nid, t))
        db.close()
    except (sqlite3.Error, OSError, ValueError):
        return null('db-unreadable')
    files = []
    for nid, t in natives:
        found = sorted(glob.glob(os.path.join(projects_root, '*', nid + '.jsonl'))) + sorted(glob.glob(os.path.join(projects_root, '*', nid, 'subagents', '*.jsonl')))
        if not found:
            skipped.append(dict(thread=t, reason='no-session-file'))
        files += [f for f in found if f not in files]
    if not files:
        reason = 'provider-not-claude' if any(x['reason'] == 'provider-not-claude' for x in skipped) and not natives else 'no-session-file'
        return null(reason, skipped)
    scanned = [r for r in (collect.scan(f, root=projects_root) for f in files) if r]
    owner = collect.owners((r['meta']['path'], r['reqs']) for r in scanned)
    reqs = [q for r in scanned for q in r['reqs'] if owner[q['msgid']][1] == r['meta']['path']]
    total = Counter()
    by_rate = {}
    adv = dict(requests=0, input_tokens=0, output_tokens=0, cost_usd=0.0)
    adv_models, models = set(), set()
    for q in reqs:
        models.add(q['model'])
        ctx = q['inp'] + q['cw1h'] + q['cw5m'] + q['cr']
        key = analyze.rate_key(q['model'], ctx)
        c = analyze.request_cost(q)
        x = by_rate.setdefault(key, dict(rate_key=key, requests=0, input=0, output=0, cache_read=0, cache_write_5m=0, cache_write_1h=0, cost_usd=0.0))
        x['requests'] += 1
        x['input'] += q['inp']
        x['output'] += q['out']
        x['cache_read'] += q['cr']
        x['cache_write_5m'] += q['cw5m']
        x['cache_write_1h'] += q['cw1h']
        x['cost_usd'] += sum(c.values())
        if q['adv_n']:
            adv['requests'] += q['adv_n']
            adv['input_tokens'] += q['adv_in']
            adv['output_tokens'] += q['adv_out']
            adv['cost_usd'] += analyze.advisor_cost(q)
            adv_models.add(q['advisor_model'] or '?')
    rows = sorted(by_rate.values(), key=lambda v: v['rate_key'])
    for x in rows:
        x['cost_usd'] = round(x['cost_usd'], 6)
    cost = round(sum(x['cost_usd'] for x in rows), 6)
    adv['cost_usd'] = round(adv['cost_usd'], 6)
    adv.update(model=', '.join(sorted(adv_models)) or None, priced='analyze.advisor_cost')
    mtimes = [os.path.getmtime(f) for f in files if os.path.exists(f)]
    return dict(schema=1, thread=thread, requests=len(reqs), models=sorted(models),
                input_tokens=sum(x['input'] for x in rows), output_tokens=sum(x['output'] for x in rows),
                cache_read_tokens=sum(x['cache_read'] for x in rows), cache_write_5m_tokens=sum(x['cache_write_5m'] for x in rows),
                cache_write_1h_tokens=sum(x['cache_write_1h'] for x in rows),
                cost_usd=cost, advisor=adv, cost_total_usd=round(cost + adv['cost_usd'], 6), by_rate=rows,
                child_threads=len(tree) - 1, subagent_files=sum(1 for f in files if os.sep + 'subagents' + os.sep in f),
                files=len(files), skipped=skipped, incomplete=bool(skipped), last_write_age_s=round(max(0, now - max(mtimes)), 1) if mtimes else None,
                rates='analyze.py RATES, list price')


def thread_text(u):
    if u.get('usage', 1) is None:
        return 'thread %s: no usage (%s)' % (u['thread'], u['reason'])
    out = ['thread %s: %d requests, models %s' % (u['thread'], u['requests'], ', '.join(u['models'])),
           'tokens: input %d, output %d, cache read %d, cache write 5m %d, cache write 1h %d' % (
               u['input_tokens'], u['output_tokens'], u['cache_read_tokens'], u['cache_write_5m_tokens'], u['cache_write_1h_tokens']),
           'cost_usd %.4f (priced by %s)' % (u['cost_usd'], u['rates']),
           'advisor: %d calls, %d input, %d output, $%.4f' % (u['advisor']['requests'], u['advisor']['input_tokens'], u['advisor']['output_tokens'], u['advisor']['cost_usd']),
           'cost_total_usd %.4f' % u['cost_total_usd'],
           'child threads %d, subagent files %d' % (u['child_threads'], u['subagent_files'])]
    out += ['skipped: %s (%s)' % (x['thread'], x['reason']) for x in u['skipped']]
    return '\n'.join(out)


def thread_main(argv):
    import uuid
    ap = argparse.ArgumentParser(prog='session-cost thread', description='Tokens and list-price cost of one T3 thread and its child threads.')
    ap.add_argument('thread', help='the T3 thread id (a workflow step threadId)')
    ap.add_argument('--json', action='store_true', help='print the result as one JSON object (default: a short plain summary)')
    ap.add_argument('--t3-db', default=T3_DB, help='T3 database, opened read-only (default %s)' % T3_DB)
    ap.add_argument('--projects-root', default=collect.ROOT, help='Claude transcripts folder (default %s)' % collect.ROOT)
    ap.add_argument('--state-dir', default=collect.STATE_DIR, help='where the action line (log.jsonl) goes (default %s)' % collect.STATE_DIR)
    a = ap.parse_args(argv)
    run_id, started, outcome, u, error = uuid.uuid4().hex[:12], time.time(), 'failed', None, None
    try:
        u = thread_usage(a.thread, a.t3_db, a.projects_root)
        print(json.dumps(u) if a.json else thread_text(u))
        outcome = 'null' if u.get('usage', 1) is None else 'ok'
    except BaseException as e:
        error = '%s: %s' % (type(e).__name__, e)
        raise
    finally:
        record = dict(ts=iso(datetime.now(timezone.utc)), run=run_id, action='thread', thread=a.thread, outcome=outcome,
                      reason=(u or {}).get('reason'), seconds=round(time.time() - started, 2))
        if u and u.get('usage', 1) is not None:
            record.update(requests=u['requests'], files=u['files'], cost_usd=u['cost_usd'], cost_total_usd=u['cost_total_usd'])
        if u:
            record.update(skipped=u.get('skipped', []))
        if error:
            record['error'] = error
        collect.log_action(a.state_dir, record)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == 'workstreams':
        return workstreams_main(argv[1:])
    if argv and argv[0] == 'thread':
        return thread_main(argv[1:])
    ap = argparse.ArgumentParser(description='List-price cost per agent seat, two windows side by side.')
    ap.add_argument('--days', type=int, default=7, help='window length in days (default 7)')
    ap.add_argument('--now', default=None, help='end of the last window, ISO UTC (default: now)')
    ap.add_argument('--since', default=None, help='one window from this ISO UTC time (with --until, instead of two windows)')
    ap.add_argument('--until', default=None)
    ap.add_argument('--db', default=os.path.join(collect.STATE_DIR, 'usage.sqlite'))
    ap.add_argument('--refresh', action='store_true', help='run collect.py first')
    collect.add_workers_argument(ap)
    ap.add_argument('--snapshot', nargs='?', const=SNAPSHOT_DIR, default=None, metavar='DIR',
                    help='write today\'s snapshot JSON to DIR (default %s) instead of printing the table' % SNAPSHOT_DIR)
    a = ap.parse_args(argv)
    row = dict(run=os.urandom(6).hex(), action='report' if a.snapshot is None else 'snapshot', outcome='failed', db=a.db,
               asked=dict(days=a.days, now=a.now, since=a.since, until=a.until))
    started = time.time()
    try:
        if a.until and not a.since:
            row['error'] = '--until needs --since'
            ap.error(row['error'])
        now = parse_ts(a.now) if a.now else datetime.now(timezone.utc)
        if a.refresh:
            collect.main(os.path.dirname(os.path.abspath(a.db)), a.workers)
        if not os.path.exists(a.db):
            sys.exit('session-cost: no usage database at %s. Run collect.py (the daily timer does), or pass --refresh.' % a.db)
        rep = build_report(a.db, now, a.days, a.since, a.until)
        row.update(windows=[[w['since'], w['until']] for w in rep['windows']], stale=print_if_stale(rep, now))
        if a.snapshot is None:
            print(render(rep))
        else:
            row['output'] = a.snapshot   # the folder, until the file in it is written
            row['output'] = write_snapshot(rep, a.snapshot)
            print('wrote', row['output'])
        row['outcome'] = 'ok'
    except BaseException as e:   # say why in the log, then let the failure go on as it was
        row.setdefault('error', '%s: %s' % (type(e).__name__, e))
        raise
    finally:   # in this host's own log, never beside --db: that can be a copy of another host's folder
        collect.log_action(collect.STATE_DIR, dict(ts=iso(datetime.now(timezone.utc)), **row, seconds=round(time.time() - started, 1)))


if __name__ == '__main__':
    main()
