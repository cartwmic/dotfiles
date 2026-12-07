#!/usr/bin/env python3
"""Backup of a personal machine (the MacBook, or the same laptop running Linux) to the NAS with rustic (docs/mac-backup.md).

    mac_backup.py run             scheduler entry (launchd / systemd timer), hourly: back up if today's 03:00 run has not succeeded
    mac_backup.py run --force     back up now
    mac_backup.py init            create the repository on the NAS (once)
    mac_backup.py status          last success and age; exit 1 if older than 36 h
    mac_backup.py restore-check   restore a random sample and compare it with the live files
    mac_backup.py restore PATH DEST [--snapshot ID]
                                  restore one file or folder from the latest snapshot into DEST

Python 3.9 (macOS system python) and later. MB_OS=Darwin|Linux (default: this machine) picks the per-OS paths and the rustic host
name (macbook / omarchy; MB_HOST overrides it). Both hosts write to one repository; retention is per host. Everything the run does is logged as one JSON line per step in
STATE/log.jsonl with a run id; rustic's own output goes to STATE/last-run.log. Secrets are never logged.
The repository password is read from 1Password for the one child process that needs it.
"""
import argparse
import datetime as dt
import fnmatch
import glob
import hashlib
import json
import os
import platform
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

HOME = os.path.expanduser('~')
DARWIN = (os.environ.get('MB_OS') or platform.system()) == 'Darwin'
# The rustic host name of this machine's snapshots. Two hosts share one repository; `forget` groups by host, so one
# machine's retention never touches the other's snapshots.
HOST = os.environ.get('MB_HOST') or ('macbook' if DARWIN else 'omarchy')
LABEL = 'Mac' if DARWIN else 'Omarchy'    # in notification titles
HERE = os.environ.get('MB_HOME') or os.path.dirname(os.path.realpath(__file__))
STATE = os.environ.get('MB_STATE') or os.path.join(HOME, '.local/state/mac-backup')


def now():
    return float(os.environ.get('MB_NOW') or time.time())


def state_path(name):
    return os.path.join(STATE, name)


# One id per run, shared with the child processes a run starts (they inherit it).
RUN_ID = os.environ.get('MB_RUN_ID') or dt.datetime.fromtimestamp(now(), dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + str(os.getpid())
os.environ['MB_RUN_ID'] = RUN_ID


def log(event, **kv):
    os.makedirs(STATE, exist_ok=True)
    rec = {'ts': dt.datetime.fromtimestamp(now(), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'run': RUN_ID, 'event': event, **kv}
    with open(state_path('log.jsonl'), 'a') as f:
        f.write(json.dumps(rec) + '\n')
    print(event, ' '.join(f'{k}={v}' for k, v in kv.items()), flush=True)


def _refuse(message):
    """A config refusal: one failed record in STATE/log.jsonl (so the scheduled tick that hit it can be replayed), then stop.
    The message names the key or file, never a value. A STATE that cannot be written never hides the refusal."""
    try:
        log('failed', reason='config', detail=message)
    except OSError:
        pass
    raise SystemExit('mac_backup: ' + message)


def _load_settings():
    """settings.json beside this script: this machine's own values (written by chezmoi from its local data; docs/mac-backup.md,
    "Local data keys"). An absent file is {}: every value can come from an MB_* variable instead."""
    path = os.path.join(HERE, 'settings.json')
    try:
        with open(path) as f:
            data = json.load(f)
    except OSError:
        return {}
    except ValueError:
        _refuse('%s is not valid JSON' % path)
    if not isinstance(data, dict):
        _refuse('%s must hold a JSON object' % path)
    return data


SETTINGS = _load_settings()


def setting(env, key):
    """One machine-local value: the environment variable env, else settings.json at key (dotted, e.g. 'darwin.gitMain'),
    else the run stops and names the key. Python 3.9 syntax only: macOS system python runs this file."""
    value = os.environ.get(env)
    if value:
        return value
    value = SETTINGS
    for part in key.split('.'):
        value = value.get(part) if isinstance(value, dict) else None
    if value is None or value == '':
        _refuse('%s is not set: set %s or add "%s" to %s (docs/mac-backup.md, Local data keys)'
                % (key, env, key, os.path.join(HERE, 'settings.json')))
    return value


NAS_HOST = setting('MB_NAS_HOST', 'nasHost')
NAS_USER = setting('MB_NAS_USER', 'nasUser')   # the login of rustic's ssh master (rustic.toml user, ssh_config User)
NAS_PORT = int(os.environ.get('MB_NAS_PORT', '22'))
OP_REF = setting('MB_OP_ITEM', 'opItem') + '/repository_password'
TOKEN_FILE = os.environ.get('AGENT_HARNESS_OP_TOKEN_FILE', os.path.join(HOME, '.config/agent-harness/op-service-token'))
NTFY_URL = setting('MB_NTFY_URL', 'ntfyUrl')
RUN_HOUR = 3                       # local time a day's backup becomes due
STALE_SECONDS = 36 * 3600          # `status` fails past this
NOTIFY_EVERY = 24 * 3600           # while it keeps failing, tell Michael once a day
SAMPLE_POOL = 4000                 # candidate files per snapshot for the monthly restore check
FORGET_TRIES, FORGET_PAUSE = 3, int(os.environ.get('MB_FORGET_PAUSE', '60'))

# Live SQLite files are never read in place. rustic backs up a consistent, integrity-checked copy of each in
# STATE/sqlite/<name>. On macOS (and any Linux disk that is not btrfs) sqlite-backup.py (shared with the cluster jobs)
# writes that copy with SQLite's backup API: a full second copy on disk. On btrfs the copy is a reflink out of a
# read-only snapshot of the subvolume (stage_sqlite_snapshot), which shares its blocks with the live file and costs only
# what the databases rewrite while the run lasts; the T3 database alone is 16.8 GB, and a full copy of it at 03:00 pushed
# the root disk under the kubelet's eviction line. In both cases the folder is cleared before staging and again once the
# state backup has succeeded, so one copy of each database is on disk at a time.
# reach.sqlite is left out: nothing has written it since 2026-11-03 and sqlite-backup.py cannot open a
# WAL-mode file that has no -shm (it opens read-only), so it would fail every run.
SQLITE = [
    ('coordinator', '.local/share/coordinator', '*.sqlite', 'reach.sqlite'),
    ('agent-traces-pi', '.local/share/agent-traces/pi', 'events.sqlite', ''),
    ('t3', '.t3/userdata', 'statev2.sqlite', ''),
    ('loop-engine', '.local/share/loop-engine', 'loop.db', ''),   # the Loop Engine catalog (2026-11-11)
    ('retro', '.local/share/retro', '*.sqlite', ''),   # Retro's ledger, inbox and reach (Linux only; its state was never backed up before 2026-11-12)
]
BTRFS = ['sudo', '-n', 'btrfs']   # a snapshot needs root; this user has passwordless sudo (docs/mac-backup.md)
REFLINK = os.environ.get('MB_REFLINK', 'always')   # cp --reflink=<this>; tests on other file systems set 'auto'
# integrity_check sorts every index to compare it with its table, and SQLite writes those sorter files to /tmp, on the root disk:
# on the 16.8 GB T3 database that was a 4 GB slide in free space. quick_check checks page and record structure with no sorts.
QUICK_CHECK_ABOVE = int(os.environ.get('MB_QUICK_CHECK_ABOVE', 1 << 30))   # bytes; larger copies get quick_check
# Git work: every worktree under these roots, minus what .gitignore excludes. A folder pattern
# that matches nothing is skipped; a named root that is missing fails the run.
# macOS roots first (the comments below are about them); the Linux roots follow.
# macbook/loop-engine is the Loop Engine's own 325 GB of run state, not git work; only its two scratch
# checkouts are listed. macbook/tmp-home (what ~/tmp links to, 208 scratch checkouts) is out on purpose:
# Michael's list excluded ~/tmp (ask 803), but two checkouts there have no remote and exist nowhere else (the
# coordinator said to include them, 2026-11-09), so those two are listed by name.
if DARWIN:
    # This Mac's folders are machine-local values (docs/mac-backup.md, Local data keys): darwin.gitMain is the main git folder,
    # darwin.gitRoots (MB_GIT_ROOTS, ':'-separated) the extra roots after it. gitMain is never repeated in gitRoots.
    GIT_MAIN = setting('MB_GIT_MAIN', 'darwin.gitMain')
    _extra = os.environ.get('MB_GIT_ROOTS')
    if _extra:
        _extra = _extra.split(':')
    else:
        _extra = setting('MB_GIT_ROOTS', 'darwin.gitRoots')
        if not isinstance(_extra, list):
            _refuse('darwin.gitRoots must be a JSON list')
    GIT_ROOTS = [GIT_MAIN] + _extra + [
                 os.path.join(HOME, '.local/share/chezmoi*'), os.path.join(HOME, '.local/share/coordinator-app'),
                 os.path.join(HOME, '.local/share/harpoon-zellij'), os.path.join(HOME, '.local/share/retro-playbook')]
else:
    GIT_MAIN = os.path.join(HOME, 'git')
    # ~/tmp-home (scratch checkouts) is out for the same reason as ~/tmp on the Mac; to include one that exists nowhere
    # else, add its folder by name. Add other repos under ~/.local/share the way chezmoi is listed.
    GIT_ROOTS = [GIT_MAIN, os.path.join(HOME, 't3-worktrees'), os.path.join(HOME, '.local/share/chezmoi*')]


def load_state():
    try:
        with open(state_path('state.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    os.makedirs(STATE, exist_ok=True)
    tmp = state_path('state.json.tmp')
    with open(tmp, 'w') as f:
        json.dump(st, f)
    os.replace(tmp, state_path('state.json'))


def last_due(t):
    """The most recent RUN_HOUR:00 local time at or before t, as an epoch."""
    local = dt.datetime.fromtimestamp(t)
    due = local.replace(hour=RUN_HOUR, minute=0, second=0, microsecond=0)
    if due > local:
        due -= dt.timedelta(days=1)
    return due.timestamp()


def is_due(t, last_success):
    return last_success is None or last_success < last_due(t)


def notify(kind, title, message, st, force=False):
    """Desktop notification (macOS osascript, Linux notify-send) plus a best-effort ntfy post (the cluster may be down).
    At most one a day per kind."""
    sent = st.setdefault('notified', {})
    if not force and sent.get(kind) and now() - sent[kind] < NOTIFY_EVERY:
        return
    sent[kind] = now()
    if DARWIN and shutil.which('osascript'):
        script = 'display notification %s with title %s' % (json.dumps(message), json.dumps(title))
        subprocess.run(['osascript', '-e', script], capture_output=True, timeout=15)
    elif not DARWIN and shutil.which('notify-send'):
        subprocess.run(['notify-send', title, message], capture_output=True, timeout=15)
    if shutil.which('curl') and not os.environ.get('MB_NO_NTFY'):
        subprocess.run(['curl', '-s', '-m', '10', '-H', 'Title: ' + title, '-d', message, NTFY_URL],
                       capture_output=True, timeout=20)


def nas_up():
    try:
        socket.create_connection((NAS_HOST, NAS_PORT), timeout=5).close()
        return True
    except OSError:
        return False


LEFTOVER = 70   # run-step: the command succeeded but left a process behind, which run-step has stopped


def step_code(argv, **kw):
    """Run argv under run-step. rustic's SFTP backend leaves its ssh master (ControlPersist=yes) running
    after rustic exits 0; run-step stops it and reports 70, which is success here."""
    code = subprocess.run([os.path.join(HERE, 'run-step'), *argv], **kw).returncode
    return 0 if code == LEFTOVER else code


def clean_ssh_dirs():
    """rustic's SFTP backend starts an ssh master per session (ControlPersist=yes) and does not stop it when
    rustic exits, leaving the process and a ~/.local/state/.ssh-connection* folder behind. Stop the masters
    and remove the folders, unless a rustic of ours is still running (then they may be in use)."""
    ps = subprocess.run(['ps', '-axo', 'pid=,command='], capture_output=True, text=True).stdout.splitlines()
    if any(' -P %s ' % os.path.join(HERE, 'rustic') in line for line in ps):
        return
    for line in ps:
        m = re.match(r'\s*(\d+) .* -S (\S+)/master -M .* -l ' + re.escape(NAS_USER) + r'\b', line)
        if m:
            try:
                os.kill(int(m.group(1)), signal.SIGTERM)
            except OSError:
                pass
    for d in glob.glob(os.path.join(HOME, '.local/state/.ssh-connection*')):
        if not os.path.exists(os.path.join(d, 'master')):
            shutil.rmtree(d, ignore_errors=True)


def run_step(name, argv, env=None):
    """Run one step (own process group, no deadline), output to last-run.log."""
    start = time.monotonic()
    with open(state_path('last-run.log'), 'a') as out:
        out.write('--- %s: %s\n' % (name, ' '.join(argv)))
        out.flush()
        code = step_code(argv, stdout=out, stderr=subprocess.STDOUT, env=env)
    clean_ssh_dirs()
    log('step', name=name, code=code, seconds=round(time.monotonic() - start, 1))
    return code


def tail_log(n=15):
    try:
        with open(state_path('last-run.log')) as f:
            return ''.join(f.readlines()[-n:]).strip()
    except OSError:
        return ''


def rustic(*args, profile=None):
    return [os.environ.get('MB_RUSTIC', 'rustic'), '-P', profile or os.path.join(HERE, 'rustic'), '--no-progress', *args]


# A source the rendered profile marks "# linux-only" (rustic.toml.in) is skipped, not fatal, when it is not on this disk.
LINUX_ONLY_SOURCE = re.compile(r'\s*"([^"]+)",\s*# linux-only')


def state_profile():
    """The profile for the state snapshot. rustic 0.11 fails the whole snapshot when any source is missing, so a
    linux-only source that is not there is left out of a copy of the profile in STATE and logged; the installed profile
    is used when nothing is missing. Unmarked sources are never skipped."""
    installed = os.path.join(HERE, 'rustic')
    with open(installed + '.toml') as f:
        lines = f.readlines()
    kept, missing = [], []
    for line in lines:
        m = LINUX_ONLY_SOURCE.match(line)
        if m and not os.path.exists(m.group(1)):
            missing.append(m.group(1))
        else:
            kept.append(line)
    if not missing:
        return installed
    for path in missing:
        log('skip-source', path=path, reason='missing')
    os.makedirs(STATE, exist_ok=True)
    copy = state_path('rustic-state')
    with open(copy + '.toml', 'w') as f:
        f.writelines(kept)
    return copy


# ---- run -------------------------------------------------------------------------------------

def clear_sqlite(why, groups):
    """Remove every staged copy, in every folder the groups stage into. why: 'before' (leftovers of a failed run, and room for the
    new copies) or 'after'."""
    folders = sorted({state_path('sqlite')} | {os.path.join(work_dir(mount), 'sqlite') for mount, _entries in groups if mount})
    files = [f for folder in folders for _dir, _dirs, names in os.walk(folder) for f in names]
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    log('clear-sqlite', when=why, files=len(files))


def stage_sqlite(env, entries):
    for name, rel, pattern, exclude in entries:
        dest = state_path('sqlite/' + name)
        senv = dict(env, SRC_DIR=os.path.join(HOME, rel), SQLITE_FILES=pattern, SQLITE_EXCLUDE=exclude, KEEP='1',
                    DEST_DIR=dest)
        code = run_step('sqlite-' + name, [sys.executable, os.path.join(HERE, 'sqlite-backup.py')], senv)
        # The copy leaves an empty <name>.tmp-shm/-wal behind; they are only clutter.
        for junk in glob.glob(os.path.join(glob.escape(dest), '*.tmp-*')):
            os.remove(junk)
        if code:
            return False
    return True


def btrfs_mount(path):
    """The btrfs mount that holds path (a subvolume root; for a missing path, the nearest folder above it that exists), or None:
    macOS or another file system. On Linux without findmnt (util-linux) it cannot tell, and the run fails: guessing "not btrfs" would
    copy the databases in full, which is what filled the disk."""
    if DARWIN:
        return None
    if not shutil.which('findmnt'):
        raise RuntimeError('findmnt not found: cannot tell which databases are on btrfs, and a full copy of them fills the disk')
    while not os.path.exists(path) and path != os.path.dirname(path):
        path = os.path.dirname(path)
    out = subprocess.run(['findmnt', '-n', '-o', 'FSTYPE,TARGET', '-T', path], capture_output=True, text=True).stdout.split(None, 1)
    return out[1].strip() if len(out) == 2 and out[0] == 'btrfs' else None


def sqlite_groups():
    """[(mount, entries)]: the SQLITE entries grouped by the btrfs mount that holds each one's folder, in the order they first appear.
    mount is None for the entries on any other disk (and for all of them on macOS): those use the backup API. A snapshot and a
    reflink work inside one file system only, so a database on its own mount (T3's ~/.t3 after the move to the SSD, play 80 and
    scripts/omarchy-ssd) is snapshotted and staged on that mount, not on the one that holds HOME."""
    groups = []
    for entry in SQLITE:
        mount = btrfs_mount(os.path.join(HOME, entry[1]))
        for m, entries in groups:
            if m == mount:
                entries.append(entry)
                break
        else:
            groups.append((mount, [entry]))
    return groups


def work_dir(mount):
    """Where a btrfs group keeps its snapshot (snap) and its staged copies (sqlite): STATE when STATE is on that mount, else a
    folder of the mount's own (a copy cannot be reflinked across file systems)."""
    return STATE if os.path.commonpath([STATE, mount]) == mount else os.path.join(mount, '.mac-backup')


PROFILE_SOURCE = re.compile(r'\s*"([^"]+)",')


def uncovered_staging(groups):
    """The staging folders of btrfs groups that no source of the installed rustic profile contains: rustic would never back them up."""
    with open(os.path.join(HERE, 'rustic.toml')) as f:
        sources = [m.group(1) for m in map(PROFILE_SOURCE.match, f) if m]
    folders = [os.path.join(work_dir(mount), 'sqlite') for mount, _entries in groups if mount]
    return [d for d in folders if not any(d == src or d.startswith(src.rstrip('/') + '/') for src in sources)]


def remove_snapshot(mount):
    """Delete the group's snapshot if there is one (the finally of a run, and the leftover of a killed one)."""
    snap = os.path.join(work_dir(mount), 'snap')
    return run_step('snapshot-delete', [*BTRFS, 'subvolume', 'delete', snap]) if os.path.exists(snap) else 0


def sqlite_sources(root, pattern, exclude):
    """The files of one SQLITE entry under root, the way sqlite-backup.py finds them: a pattern that matches nothing is an error."""
    found = [p for p in sorted(glob.glob(os.path.join(glob.escape(root), pattern)))
             if os.path.isfile(p) and not any(fnmatch.fnmatch(os.path.basename(p), x) for x in exclude.split())]
    if not found:
        raise RuntimeError('no file matches %r under %s' % (pattern, root))
    return found


def check_copy(tmp):
    """Fold the copy's WAL into it, leave it one standalone file and require a check of 'ok': integrity_check, or quick_check
    on a copy over QUICK_CHECK_ABOVE. Temp files stay in memory. Returns (size, the check that ran)."""
    size = os.path.getsize(tmp)
    check_name = 'quick_check' if size > QUICK_CHECK_ABOVE else 'integrity_check'
    db = sqlite3.connect(tmp)
    try:
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.execute('PRAGMA journal_mode=DELETE')
        check = [r[0] for r in db.execute('PRAGMA ' + check_name)]
    finally:
        db.close()
    if check != ['ok']:
        raise RuntimeError('%s: %s' % (check_name, '; '.join(check[:5])))
    return os.path.getsize(tmp), check_name


def stage_sqlite_snapshot(mount, entries):
    """btrfs: one read-only snapshot of the mount's subvolume is one instant for every database of the group and its WAL. Each is
    reflinked out of it into <work_dir>/sqlite/<name> (STATE/sqlite/<name> for the mount that holds STATE; no data is copied), the snapshot is deleted at once, and each copy then has its WAL folded
    in and checked (integrity_check; quick_check above 1 GB), which writes only the WAL's pages. The copy is what a crash would have left, and SQLite
    recovers that. A failure here fails the run; there is no fallback to a full copy, which is what filled the disk."""
    stamp = dt.datetime.fromtimestamp(now(), dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    work = work_dir(mount)
    snap = os.path.join(work, 'snap')
    copies = []
    if remove_snapshot(mount):
        return False
    try:
        os.makedirs(work, exist_ok=True)
        if run_step('snapshot', [*BTRFS, 'subvolume', 'snapshot', '-r', mount, snap]):
            return False
        for name, rel, pattern, exclude in entries:
            dest = os.path.join(work, 'sqlite', name)
            os.makedirs(dest, exist_ok=True)
            try:
                found = sqlite_sources(os.path.join(snap, os.path.relpath(os.path.join(HOME, rel), mount)), pattern, exclude)
            except RuntimeError as e:
                print('FAIL', name, e, flush=True)
                return False
            for src in found:
                stem, ext = os.path.splitext(os.path.basename(src))
                tmp = os.path.join(dest, '%s-%s%s.tmp' % (stem, stamp, ext))
                # The WAL, or the hot rollback journal of a database caught mid-transaction: SQLite recovers either when it opens the copy.
                # -shm is rebuilt from the WAL.
                beside = [(src + suffix, tmp + suffix) for suffix in ('-wal', '-journal') if os.path.exists(src + suffix)]
                for a, b in [(src, tmp)] + beside:
                    if run_step('reflink-' + name, ['cp', '--reflink=' + REFLINK, '--', a, b]):
                        return False
                copies.append((name, tmp))
    finally:
        removed = remove_snapshot(mount)
    if removed:
        return False
    for name, tmp in copies:
        start = time.monotonic()
        try:
            size, check_name = check_copy(tmp)
        except Exception as e:   # one bad copy must not skip the rest
            print('FAIL', name, tmp, e, flush=True)
            log('step', name='sqlite-' + name, code=1, seconds=round(time.monotonic() - start, 1), file=os.path.basename(tmp))
            return False
        for junk in glob.glob(glob.escape(tmp) + '-*'):   # the folded WAL, the -shm SQLite made, a journal it recovered from
            os.remove(junk)
        os.replace(tmp, tmp[:-len('.tmp')])
        log('step', name='sqlite-' + name, code=0, seconds=round(time.monotonic() - start, 1), file=os.path.basename(tmp)[:-4],
            bytes=size, check=check_name, integrity='ok')
    return True


def git_roots():
    roots = []
    for pattern in GIT_ROOTS:
        found = sorted(glob.glob(pattern))
        if found:
            roots += found
        elif '*' not in pattern:
            roots.append(pattern)   # a named root that is missing: let rustic fail on it
    return roots


def inner_run():
    """Under the repository password: stage SQLite, back up the state and drop the copies, back up git, then forget with up to 3 tries."""
    env = dict(os.environ)
    groups = sqlite_groups()
    clear_sqlite('before', groups)
    lost = uncovered_staging(groups)
    failed = 'sqlite'   # until staging and the state backup have both passed; an exception (an OSError in the staging) leaves it so
    try:
        if lost:
            print('FAIL staging folder not in the rustic profile (its copies would never be backed up): %s' % ', '.join(lost), flush=True)
        elif all(stage_sqlite_snapshot(mount, entries) if mount else stage_sqlite(env, entries) for mount, entries in groups):
            failed = 'backup-state' if run_step('backup-state', rustic('backup', profile=state_profile())) else None
    finally:
        # A reflinked copy keeps the old blocks of its live file for as long as it exists, so on btrfs a failed run drops the
        # copies too, an exception included. Elsewhere a failed run leaves them for inspection; the next run clears them first.
        if failed is None or any(mount for mount, _entries in groups):
            clear_sqlite('after', groups)
    if failed:
        return failed
    if run_step('backup-git', rustic('backup', '--git-ignore', '--tag', 'git', '--host', HOST, *git_roots())):
        return 'backup-git'
    for attempt in range(1, FORGET_TRIES + 1):
        if run_step('forget', rustic('forget', '--filter-host', HOST)) == 0:
            return None
        if attempt < FORGET_TRIES:
            log('forget-retry', attempt=attempt, pause=FORGET_PAUSE)
            time.sleep(FORGET_PAUSE)
    return 'forget'


def with_secret(argv, out=None):
    """Run argv with RUSTIC_PASSWORD set from 1Password (op-sa.sh as the homelab does). MB_NO_OP=1 skips it."""
    if os.environ.get('MB_NO_OP'):
        return subprocess.run(argv, stdout=out, stderr=subprocess.STDOUT if out else None).returncode
    env = dict(os.environ)
    if not env.get('OP_SERVICE_ACCOUNT_TOKEN') and os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            env['OP_SERVICE_ACCOUNT_TOKEN'] = f.read().strip()
    env['PATH'] = os.pathsep.join([os.path.join(HOME, '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin',
                                   env.get('PATH', '')])
    fd, envfile = tempfile.mkstemp(prefix='mac-backup-env-')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write('RUSTIC_PASSWORD=%s\n' % OP_REF)   # a reference, never the value
        return subprocess.run(['sh', '-c', '. "$1"; shift; op_run "$@"', 'sh', os.path.join(HERE, 'op-sa.sh'), envfile, *argv],
                              env=env, stdout=out, stderr=subprocess.STDOUT if out else None).returncode
    finally:
        os.unlink(envfile)


def cmd_run(args):
    st = load_state()
    t = now()
    if not args.force and not is_due(t, st.get('last_success')):
        log('not-due', last_success=st.get('last_success'))
        return 0
    os.makedirs(STATE, exist_ok=True)
    open(state_path('last-run.log'), 'w').close()
    start = time.monotonic()
    log('start', forced=bool(args.force))
    failed = None
    if not nas_up():
        failed = 'nas-unreachable'
        detail = 'The NAS (%s) did not answer on port 22. If it is down on purpose, the next run after it is back will go ahead on its own.' % NAS_HOST
    else:
        with open(state_path('last-run.log'), 'a') as out:
            code = with_secret([sys.executable, os.path.realpath(__file__), 'inner'], out)
        if code:
            failed = 'run-failed'
            detail = tail_log() or 'exit %s' % code
    seconds = round(time.monotonic() - start, 1)
    if failed:
        log('failed', reason=failed, seconds=seconds, detail=detail[-600:])
        if not st.get('fail_since'):
            st['fail_since'] = t
        notify('backup', LABEL + ' backup FAILED', '%s. %s' % (failed, detail.splitlines()[-1][:200] if detail else ''), st)
        save_state(st)
        return 1
    log('success', seconds=seconds)
    recovered = st.pop('fail_since', None)
    st['last_success'] = t
    if recovered:
        notify('backup', LABEL + ' backup recovered', 'The backup works again after failing since %s.' %
               dt.datetime.fromtimestamp(recovered).strftime('%Y-%m-%d %H:%M'), st, force=True)
    st.get('notified', {}).pop('backup', None)
    save_state(st)
    return 0


def cmd_status(_args):
    st = load_state()
    ls = st.get('last_success')
    if ls is None:
        print('mac-backup: no successful backup yet')
        return 1
    age = now() - ls
    print('mac-backup: last success %s (%.1f h ago)%s' % (dt.datetime.fromtimestamp(ls).strftime('%Y-%m-%d %H:%M'), age / 3600,
          ', failing since ' + dt.datetime.fromtimestamp(st['fail_since']).strftime('%Y-%m-%d %H:%M') if st.get('fail_since') else ''))
    return 1 if age > STALE_SECONDS else 0


# ---- restore ---------------------------------------------------------------------------------

def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def snapshot_epoch(iso):
    """Epoch of a rustic snapshot time such as 2026-11-09T07:44:03.123456789-08:00."""
    iso = re.sub(r'(\.\d{6})\d+', r'\1', iso).replace('Z', '+00:00')
    return dt.datetime.fromisoformat(iso).timestamp()


def latest_snapshot(tag, path=None):
    """Latest snapshot of this host with this tag; with path, the latest one that has that path under one of its roots.
    The repository holds other hosts' snapshots too; MB_HOST=macbook restores the Mac's from the Omarchy box."""
    done = subprocess.run([os.path.join(HERE, 'run-step'), *rustic('snapshots', '--json')], capture_output=True, text=True)
    if done.returncode not in (0, LEFTOVER):
        raise SystemExit('rustic snapshots failed: ' + done.stderr[-300:])
    out = done.stdout
    snaps = [s for g in json.loads(out[out.index('['):]) for s in g['snapshots']
             if s.get('hostname') == HOST and (tag is None or tag in (s.get('tags') or []))
             and (path is None or any(path == r or path.startswith(r.rstrip('/') + '/') for r in s.get('paths') or []))]
    if not snaps:
        raise SystemExit('no snapshot of host %s with tag %s covering %s' % (HOST, tag, path))
    return max(snaps, key=lambda s: s['time'])


def sample_check(tag, roots, required, min_files, work):
    snap = latest_snapshot(tag)
    listing = os.path.join(work, tag + '.listing')
    with open(listing, 'w') as f:
        if step_code(rustic('ls', '-l', snap['id']), stdout=f):
            raise SystemExit('rustic ls failed')
    # sample-select.sh stats every candidate one by one, so give it a random subset of a big listing.
    with open(listing) as f:
        lines = f.read().splitlines()
    files = [x for x in lines if x.startswith('-')]
    if len(files) > SAMPLE_POOL:
        keep = set(random.sample(range(len(files)), SAMPLE_POOL))
        files = [x for i, x in enumerate(files) if i in keep]
    with open(listing, 'w') as f:
        f.write('\n'.join(files) + '\n')
    env = dict(os.environ, SAMPLE_ROOTS=' '.join(roots), SAMPLE_REQUIRED=required, SAMPLE_MIN_FILES=str(min_files),
               SAMPLE_CAP_BYTES=str(300 * 1024 * 1024))
    sel = subprocess.run([os.path.join(HERE, 'sample-select.sh'), listing, '/', str(int(snapshot_epoch(snap['time'])))],
                         capture_output=True, text=True, env=env)
    sys.stderr.write(sel.stderr)
    if sel.returncode:
        return {'tag': tag, 'ok': 0, 'bad': 0, 'error': 'sample-select: ' + (sel.stderr.strip().splitlines() or ['failed'])[-1]}
    rows = [line.split('\t') for line in sel.stdout.splitlines() if line]
    out_dir = os.path.join(work, tag + '-out')
    globs = os.path.join(work, tag + '.globs')
    with open(globs, 'w') as f:
        f.write(''.join('/' + r[2] + '\n' for r in rows))
    if step_code(rustic('restore', '--glob-file', globs, snap['id'], out_dir), stdout=subprocess.DEVNULL):
        raise SystemExit('rustic restore failed')
    ok = bad = 0
    for _size, _mtime, path in rows:
        restored = os.path.join(out_dir, path)
        if os.path.isfile(restored) and sha256(restored) == sha256('/' + path):
            ok += 1
        else:
            bad += 1
            print('MISMATCH or missing:', path)
    return {'tag': tag, 'snapshot': snap['id'][:8], 'ok': ok, 'bad': bad}


def inner_restore_check():
    os.makedirs(STATE, exist_ok=True)
    work = tempfile.mkdtemp(prefix='restore-', dir=STATE)
    try:
        return _restore_check(work)
    except (SystemExit, Exception) as e:   # any failure is logged, never silent
        log('restore-check', ok=False, error=str(e)[-300:])
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
        clean_ssh_dirs()


def _restore_check(work):
    def rel(p):   # rustic lists paths without the leading slash
        return p.lstrip('/')
    results = [
        sample_check('state', [rel(os.path.join(HOME, p)) for p in ('.local/share/coordinator', '.pi/agent/sessions',
                                                                   '.claude/projects', '.local/share/agent-traces')],
                     rel(os.path.join(HOME, '.local/share/board')), 10, work),
        sample_check('git', [rel(GIT_MAIN)], rel(GIT_MAIN), 5, work),
    ]
    bad = [r for r in results if r.get('error') or r['bad']]
    log('restore-check', results=results, ok=not bad)
    return 1 if bad else 0


def cmd_restore_check(_args):
    os.makedirs(STATE, exist_ok=True)
    code = with_secret([sys.executable, os.path.realpath(__file__), 'inner-restore-check'])
    if code:
        st = load_state()
        notify('restore-check', LABEL + ' backup restore check FAILED', 'The monthly restore check failed; see %s' % state_path('log.jsonl'), st)
        save_state(st)
    return code


def inner_restore(args):
    os.makedirs(args.dest, exist_ok=True)
    path = os.path.abspath(args.path)
    # "latest" alone would be the newest snapshot of either group, which may not hold this path.
    snapshot = latest_snapshot(None, path)['id'] if args.snapshot == 'latest' else args.snapshot
    log('restore-start', path=path, dest=args.dest, snapshot=snapshot)
    with tempfile.NamedTemporaryFile('w', suffix='.globs') as g:
        # A file needs its own path, a folder needs /**. Write both: the folder may not exist on this disk any more.
        g.write(path + '\n' + path + '/**\n')
        g.flush()
        code = step_code(rustic('restore', '--glob-file', g.name, snapshot, args.dest))
    clean_ssh_dirs()
    log('restore', path=path, dest=args.dest, snapshot=snapshot, code=code)
    return code


def cmd_restore(args):
    return with_secret([sys.executable, os.path.realpath(__file__), 'inner-restore', args.path, args.dest,
                        '--snapshot', args.snapshot])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('--force', action='store_true')
    sub.add_parser('status')
    sub.add_parser('restore-check')
    sub.add_parser('init')
    sub.add_parser('inner')
    sub.add_parser('inner-restore-check')
    for name in ('restore', 'inner-restore'):
        x = sub.add_parser(name)
        x.add_argument('path')
        x.add_argument('dest')
        x.add_argument('--snapshot', default='latest')
    a = p.parse_args(argv)
    # launchd and systemd give a short PATH; add the places rustic and op live without displacing what is set.
    os.environ['PATH'] = os.pathsep.join([os.environ.get('PATH', ''), os.path.join(HOME, '.local/bin'), '/opt/homebrew/bin',
                                          '/usr/bin', '/bin'])
    if a.cmd == 'inner':
        failed = inner_run()
        if failed:
            print('failed step:', failed, file=sys.stderr)
        return 1 if failed else 0
    if a.cmd == 'init':
        return with_secret([os.path.join(HERE, 'run-step'), *rustic('init')])
    return {'run': cmd_run, 'status': cmd_status, 'restore-check': cmd_restore_check,
            'inner-restore-check': lambda _a: inner_restore_check(), 'restore': cmd_restore,
            'inner-restore': inner_restore}[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
