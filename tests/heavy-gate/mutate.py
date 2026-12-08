"""Mutation check for heavy-gate: break one rule at a time; the tests for that part must fail each time.

    python3 tests/heavy-gate/mutate.py [rank|gate|load|tmp]      (all by default; MUTATE_ONLY=text runs the mutations whose name has it)

Not part of CI. It proves the tests pin every rule rather than just exercising them:
  rank  resolve_priority and rank_on (the central workstream rank);
  gate  the admission rules: the two kept memory-pressure checks (each broken in turn), and the removed checks (load1, the swap floor,
        Swapouts), each put back, which the "no longer gates" tests must catch;
  load  the 5-minute load limit: its rule, figure, default, sources, warning and message.
  tmp   the /tmp size limit (test_linux.py, class LinuxTmpLimit): its rule, headroom, sources, du handling, message and log reading.
Only the tests for that part run for each mutant, and the first failure stops the run (the whole suite takes minutes); the full
suite runs unmutated in CI/by hand.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parents[1] / "dot_local/bin/executable_heavy-gate"
SELECT = {
    "rank": ["-k", "rank", "-k", "reader", "-k", "workstream"],
    "gate": [arg for name in ("test_each_rule", "test_level_2", "test_the_edges", "test_the_removed", "test_a_host_that", "test_a_check_says", "test_the_usage_text",
                              "test_a_third_start", "test_every_rule_still", "test_every_broken_rule", "test_waits_for", "test_does_not_run",
                              "test_the_two_readings", "test_starts_do_not_share", "test_a_bad_window",
                              "test_free_space", "test_the_edge_of_the_floor", "test_the_floor", "test_a_bad_floor", "test_a_mount", "test_the_gate_reads", "test_a_command_is_not_run",
                              "test_a_job_that_waits", "test_memory_refusal",
                              "test_a_watched", "test_every_broken_volume", "test_the_volumes_file", "test_no_volumes_file",
                              "test_the_check_says") for arg in ("-k", name)],
    # the 5-minute load limit: only its own tests (about a minute per mutant)
    "load": [arg for name in ("test_a_5_minute", "test_only_the_5", "test_the_cores", "test_a_missing_sysctl", "test_the_load_rule", "test_load_is_not_read",
                              "test_the_memory_and_disk_rules_still", "test_the_limit_comes", "test_a_bad_limit", "test_a_waiting_job_prints",
                              "test_an_edit_of_the_limit", "test_a_job_that_is_running", "test_the_check_names", "test_the_default_limit",
                              "test_every_broken_rule_is_reported_together", "test_a_check_says") for arg in ("-k", name)],
}

PATTERN = {"tmp": "test_linux.py"}   # the file each part's tests are in (test_heavy_gate.py unless named here)
SELECT["tmp"] = ["-k", "LinuxTmpLimit"]

ENV_LINE = 'if [ -n "${HEAVY_GATE_PRIORITY:-}" ]; then printf \'%s\' "$HEAVY_GATE_PRIORITY"; return 0; fi\n  base=0'
SHOW = 'rank_on() { rk=$(rank_read show) && [ -n "$rk" ]; }'
MAPPED = '    if [ -n "$r" ]; then r=$(cap "$r"); if [ "$r" -lt "$UNRANKED" ]; then printf \'%s\' "$r"; return 0; fi; fi'

RANK_MUTATIONS = [
    ("the rank is never used", '  if rank_on; then\n    r=$(rank_read of', '  if false; then\n    r=$(rank_read of'),
    ("the environment no longer beats the rank", ENV_LINE, 'base=0'),
    ("rank is on without a valid file", SHOW, 'rank_on() { true; }'),
    ("rank is never on", SHOW, 'rank_on() { false; }'),
    ("a rank of 1000 counts as a workstream", '[ "$r" -lt "$UNRANKED" ]', '[ "$r" -le "$UNRANKED" ]'),
    ("every ranked job is unmapped", '[ "$r" -lt "$UNRANKED" ]', '[ "$r" -lt 0 ]'),
    ("no offset for jobs with no workstream", '    base=$UNRANKED\n', '    base=0\n'),
    ("offset is 100, not 1000", 'UNRANKED=1000 ', 'UNRANKED=100 '),
    ("offset is applied when the rank is off", 'base=0\n  if rank_on', 'base=$UNRANKED\n  if rank_on'),
    ("rules ignored after the stack", 'r=$(cap "${r:-$DEFAULT_PRIORITY}")', 'r=$(cap "$DEFAULT_PRIORITY")'),
    ("leading zero read as octal", '  r=${r#"${r%%[!0]*}"}   # no leading zeros', '  : # no leading zeros'),
    ("offset number not capped", '  cap "$((base + ${r:-0}))"', '  printf \'%s\' "$((base + ${r:-0}))"'),
    ("a non-number from the reader is used", "case $r in '' | *[!0-9]*) r= ;; esac", "case $r in '') r= ;; esac"),
    ("the reader's stderr reaches the gate's", '"$RANK_TIMEOUT" workstream-rank "$@" 2>/dev/null', '"$RANK_TIMEOUT" workstream-rank "$@"'),
    ("the reader is never cut off", 'alarm $t;', 'alarm 0;'),
    ("only the reader's shell is killed, not its children", 'sub { kill 9, -$p;', 'sub { kill 9, $p;'),
    ("the reader is not in its own group", 'if (!$p) { setpgrp(0, 0); exec @ARGV; exit 127 }\n    setpgrp($p, $p);', 'if (!$p) { exec @ARGV; exit 127 }'),
    ("the timeout is ignored", '"$RANK_TIMEOUT" workstream-rank', '30 workstream-rank'),
    ("a bad timeout, 0 or 00 is used as it is", '[ "$RANK_TIMEOUT" -gt 0 ] 2>/dev/null || RANK_TIMEOUT=2', ':'),
    ("a child left behind by an exited reader is not killed", 'my $s = $?; kill 9, -$p;', 'my $s = $?;'),
    ("a failed reader's status is lost", "exit($s == 0 ? 0 : ($s >> 8) || 1)", "exit 0"),
    ("a failed of's rank is used", 'r=$(rank_read of) || r=', 'r=$(rank_read of) || :'),
    ("a failed show counts as a valid file", 'rk=$(rank_read show) && [ -n "$rk" ]', 'rk=$(rank_read show); [ -n "$rk" ]'),
    ("a ranked job is off by one", MAPPED, MAPPED.replace('"$r"; return', '"$((r + 1))"; return')),
    ("priorities always says on", "  if rank_on; then printf 'central rank: on", "  if true; then printf 'central rank: on"),
    ("priorities always says off", "  if rank_on; then printf 'central rank: on", "  if false; then printf 'central rank: on"),
]

PRESSURE = '    v=$(pressure_level); level_ok "$v"                    || {'
MAXLEVEL = "MAX_PRESSURE_LEVEL=2  #"
LEVEL_OK = "level_ok() { case $1 in '' | *[!0-9]*) return 1 ;; esac; meets \"$1\" ge 1 && meets \"$1\" le \"$MAX_PRESSURE_LEVEL\"; }"
MEMORY = '  v=$(mem_free_pct); MEM_SEEN=$v;   meets "$v" ge "$MEM_FREE_MIN_PCT"  || {'
TRY = "  if host_rules && wait_window && host_rules && {"
HOST = "host_rules() { rc=0; memory_rules || rc=1; load_rule || rc=1; io_rule || rc=1; return \"$rc\"; }"
LOADV = 'v=${LOAD_ALL#* }; v=${v%% *}'
LOADOK = 'if meets "$v" le "$MAX_LOAD"; then return 0; fi'

BROKEN0 = "memory_rules() {\n  broken=0\n"
WAIT = '  sleep "$CHECK_WINDOW" || { refuse "could not wait out the ${CHECK_WINDOW}s check window"; return 1; }'
# the three removed checks, as they were before this change
LOAD_BACK = (BROKEN0 + '  v=$(sysctl -n vm.loadavg 2>/dev/null | awk \'{print $2}\'); meets "$v" lt 8 || { refuse "load1 ${v:-unreadable} (needs < 8)"; broken=1; }\n')
SWAP_BACK = (BROKEN0 + '  v=$(sysctl -n vm.swapusage 2>/dev/null | awk \'{for (i = 1; i <= NF; i++) if ($i == "free") { v = $(i + 2); if (v !~ /^[0-9]+(\\.[0-9]+)?[KMG]$/) next; '
             'u = substr(v, length(v)); n = substr(v, 1, length(v) - 1) + 0; if (u == "G") n *= 1024; else if (u == "K") n /= 1024; printf "%d", n } }\'); '
             'meets "$v" ge 500 || { refuse "swap free ${v:-unreadable} MB (needs >= 500)"; broken=1; }\n')
SWAPOUTS_BACK = ('  a=$(vm_stat | awk \'/^Swapouts:/ {sub(/\\.$/, "", $2); print $2}\'); sleep "$CHECK_WINDOW"; b=$(vm_stat | awk \'/^Swapouts:/ {sub(/\\.$/, "", $2); print $2}\')\n'
                 '  [ "$a" = "$b" ] || { refuse "Swapouts rose over ${CHECK_WINDOW}s (the machine is swapping)"; return 1; }')

LOAD_MUTATIONS = [
    ("the load rule is not checked", HOST, HOST.replace("load_rule || rc=1", "true || rc=1")),
    ("the memory rules are not checked once the load rule is added", HOST, HOST.replace("memory_rules || rc=1", "true || rc=1")),
    ("only the first broken rule is reported", HOST, "host_rules() { memory_rules && load_rule && io_rule; }"),
    ("the load rule is read on the first reading only", HOST, "host_rules() { rc=0; memory_rules || rc=1; if [ ! -f \"$LOCK.once\" ]; then : > \"$LOCK.once\"; load_rule || rc=1; fi; io_rule || rc=1; return \"$rc\"; }"),
    ("the 1-minute load is read, not the 5-minute", LOADV, 'v=${LOAD_ALL%% *}'),
    ("the 15-minute load is read, not the 5-minute", LOADV, 'v=${LOAD_ALL##* }'),
    ("a load at the limit is refused", LOADOK, LOADOK.replace(" le ", " lt ")),
    ("a load just above the limit is admitted", LOADOK, 'if meets "$v" le "$((MAX_LOAD + 1))"; then return 0; fi'),
    ("an unreadable load counts as fine", LOADOK, 'if meets "${v:-0}" le "$MAX_LOAD" || ! number "$v"; then return 0; fi'),
    ("the default load limit is 8", "DEFAULT_MAX_LOAD=12", "DEFAULT_MAX_LOAD=8"),
    ("the default load limit is 20", "DEFAULT_MAX_LOAD=12", "DEFAULT_MAX_LOAD=20"),
    ("the load limit in the environment is ignored", 'if [ -n "${HEAVY_GATE_MAX_LOAD:-}" ]; then\n    if positive', 'if false; then\n    if positive'),
    ("the load limit file is not read", 'MAX_LOAD_FILE=${HEAVY_GATE_MAX_LOAD_FILE:-$HOME/.config/heavy-gate/max-load}', 'MAX_LOAD_FILE=/dev/null'),
    ("the load limit file beats the environment", 'if positive "$HEAVY_GATE_MAX_LOAD"; then MAX_LOAD=$HEAVY_GATE_MAX_LOAD; return 0; fi', 'if positive "$HEAVY_GATE_MAX_LOAD" && [ ! -s "$MAX_LOAD_FILE" ]; then MAX_LOAD=$HEAVY_GATE_MAX_LOAD; return 0; fi'),
    ("a load limit of 0 is accepted", "positive() { number \"$1\" && case $1 in *[1-9]*) ;; *) return 1 ;; esac; }", "positive() { number \"$1\"; }"),
    ("a bad load limit is ignored without a warning", 'if [ -n "$MAX_LOAD_NOTE" ] && [ "$MAX_LOAD_NOTE" != "$MAX_LOAD_WARNED" ]; then log WARN', 'if false; then log WARN'),
    ("a bad load limit warns on every try", "  MAX_LOAD_WARNED=$MAX_LOAD_NOTE\n}", "  :\n}"),
    ("the load limit is not read again on each try", "  resolve_max_load; warn_max_load\n", "  [ -n \"${MAX_LOAD:-}\" ] || { resolve_max_load; warn_max_load; }\n"),
    ("the load refusal leaves out that running jobs are not stopped", "limit${c:+ ($c cores)}; no new heavy job starts until it falls; running jobs are not stopped\"", "limit${c:+ ($c cores)}; no new heavy job starts until it falls\""),
    ("the load refusal leaves out the core count", '${c:+ ($c cores)}', ''),
    ("the check mode does not name the load limit", "and a 5-minute load average of at most $MAX_LOAD$(", "and nothing on load$("),
]

TMP_MUTATIONS = [
    ("the /tmp rule is not checked", "  tmp_rule || broken=1\n", "  true || broken=1\n"),
    ("the headroom is not counted", 'meets "$((TMP_USED_KB + headroom_kb))" le "$limit_kb"', 'meets "$TMP_USED_KB" le "$limit_kb"'),
    ("a tree at the limit is refused", 'meets "$((TMP_USED_KB + headroom_kb))" le "$limit_kb"', 'meets "$((TMP_USED_KB + headroom_kb))" lt "$limit_kb"'),
    ("the default headroom is 0", "TMP_HEADROOM_GB=${HEAVY_GATE_TMP_HEADROOM_GB:-2}", "TMP_HEADROOM_GB=${HEAVY_GATE_TMP_HEADROOM_GB:-0}"),
    ("the limit in the environment is ignored", 'if [ -n "${HEAVY_GATE_TMP_LIMIT_GB:-}" ]; then t_raw=', 'if false; then t_raw='),
    ("the limit file is not read", "TMP_LIMIT_FILE=${HEAVY_GATE_TMP_LIMIT_FILE:-$HOME/.config/heavy-gate/tmp-limit-gb}", "TMP_LIMIT_FILE=/dev/null"),
    ("a limit that is not a number is used", 'if positive "$t_raw"; then TMP_LIMIT=$t_raw;', 'if true; then TMP_LIMIT=$t_raw;'),
    ("a tree that cannot be measured is admitted", 'if ! tmp_scan; then refuse_disk "$TMP_DIR size is unreadable', 'if ! tmp_scan; then return 0; fi; if false; then refuse_disk "$TMP_DIR size is unreadable'),
    ("a du that exits 1 for an unreadable folder is thrown away", "case $t_rc in 0 | 1) ;;", "case $t_rc in 0) ;;"),
    ("a cut-off du is not noticed", '124) TMP_WHY="du took more than ${TMP_TIMEOUT}s"; return 1 ;; *)', '124) ;; *)'),
    ("the files straight in the folder are not listed", 'timeout "$TMP_TIMEOUT" du -x -k -a -d 1', 'timeout "$TMP_TIMEOUT" du -x -k -d 1'),
    ("the biggest entries are the smallest", "sort -rn", "sort -n"),
    ("the refusal does not say what is big", "biggest: $(tmp_top);", "biggest: none;"),
    ("the /tmp refusal is not a disk refusal", 'refuse_disk "$TMP_DIR holds', 'refuse "$TMP_DIR holds'),
    ("the log has no /tmp reading", 'tmp_gb=$(gb_tenths "${TMP_USED_KB:-}")', "tmp_gb=null"),
    ("the end line keeps the old /tmp reading", "  STARTED=0; snapshot; TMP_USED_KB=;", "  STARTED=0; snapshot;"),
    ("a du that could not read all of /tmp is not flagged", 'if [ "$t_rc" = 1 ]; then TMP_PARTIAL=1;', 'if false; then TMP_PARTIAL=1;'),
    ("a limit file that cannot be read means no limit", 'if [ -e "$TMP_LIMIT_FILE" ] && [ ! -r "$TMP_LIMIT_FILE" ]; then', 'if false; then'),
]

GATE_MUTATIONS = [
    ("the pressure level is not checked", PRESSURE, '    v=$(pressure_level); true || {'),
    ("level 2 refuses again (the rule before 2026-10-30)", MAXLEVEL, "MAX_PRESSURE_LEVEL=1  #"),
    ("level 3 is admitted", MAXLEVEL, "MAX_PRESSURE_LEVEL=3  #"),
    ("level 4 (critical) is admitted", MAXLEVEL, "MAX_PRESSURE_LEVEL=4  #"),
    ("level 0 is admitted", LEVEL_OK, LEVEL_OK.replace('ge 1 &&', 'ge 0 &&')),
    ("a level that is not a whole number is read as one", LEVEL_OK, LEVEL_OK.replace("'' | *[!0-9]*) return 1", "'') return 1")),
    ("an unreadable pressure level counts as normal", PRESSURE, PRESSURE.replace('level_ok "$v"', 'level_ok "${v:-1}"')),
    ("memory free is not checked", MEMORY, '  v=$(mem_free_pct);   true || {'),
    ("memory free must be above 30%, not at it", ': v + 0 >= l + 0)', ': v + 0 > l + 0)'),
    ("memory free needs only 20%", "MEM_FREE_MIN_PCT=30", "MEM_FREE_MIN_PCT=20"),
    ("memory free needs 31%", "MEM_FREE_MIN_PCT=30", "MEM_FREE_MIN_PCT=31"),
    ("an unreadable memory free counts as fine", MEMORY, '  v=$(mem_free_pct);   meets "${v:-100}" ge "$MEM_FREE_MIN_PCT"  || {'),
    ("the first reading is skipped", TRY, "  if wait_window && host_rules && {"),
    ("the second reading is skipped", TRY, "  if host_rules && wait_window && {"),
    ("the readings are not apart", WAIT, '  sleep 0 || { refuse "x"; return 1; }'),
    ("the readings are 60 seconds apart", "CHECK_WINDOW=${HEAVY_GATE_CHECK_WINDOW:-20}", "CHECK_WINDOW=${HEAVY_GATE_CHECK_WINDOW:-60}"),
    ("the check mode does not say the rule", '  log INFO "check: a start is admitted on free disk space', '  : log INFO "check: a start is admitted on free disk space'),
    ("the disk floor is not checked", '  disk_rule || { DISK_REFUSED=1; return 1; }', '  true || { DISK_REFUSED=1; return 1; }'),
    ("an unreadable disk figure counts as fine", 'FREE_KB=$kb\n  if ! meets "$kb" ge "$floor_kb"; then', 'FREE_KB=$kb\n  if ! meets "${kb:-999999999}" ge "$floor_kb"; then'),
    ("an unreadable volume figure counts as fine", 'elif ! meets "$kb" ge "$floor_kb"; then', 'elif number "$kb" && ! meets "$kb" ge "$floor_kb"; then'),
    ("a watched volume under the floor is admitted", 'elif ! meets "$kb" ge "$floor_kb"; then', 'elif false; then'),
    ("the volumes file is not read", 'VOLUMES_FILE=${HEAVY_GATE_VOLUMES_FILE:-$HOME/.config/heavy-gate/volumes}', 'VOLUMES_FILE=/dev/null'),
    ("the watched volumes are not checked", '  volumes=$(watched_volumes)\n', '  volumes=\n'),
    ("an unmounted volume is skipped", 'if [ "$mnt" != "$vol" ]; then', 'if false; then'),
    ("a path that df reports on another volume counts as mounted", 'if [ "$mnt" != "$vol" ]; then', 'if [ -z "$v" ]; then'),
    ("an unmounted volume does not refuse", 'broken=1; refuse_disk "$vol is not mounted; mount it and retry"', 'refuse_disk "$vol is not mounted; mount it and retry"'),
    ("a trailing slash on a volume is kept", 'if (length($0) > 1) sub(/\\/+$/, ""); ', ''),
    ("the floor is 10 GB", 'MIN_FREE_GB=${HEAVY_GATE_MIN_FREE_GB:-15}', 'MIN_FREE_GB=${HEAVY_GATE_MIN_FREE_GB:-10}'),
    ("the environment floor is ignored", 'MIN_FREE_GB=${HEAVY_GATE_MIN_FREE_GB:-15}', 'MIN_FREE_GB=15'),
    ("a disk refusal exits 1 in a check", '  [ "$DISK_REFUSED" = 0 ] || exit "$EXIT_DISK"\n', '  :\n'),
    ("a disk refusal exits 75 after the wait", 'if [ "$DISK_REFUSED" = 1 ]; then exit "$EXIT_DISK"; fi; exit 75', 'exit 75'),
    ("df is read for the current directory, not HOME", 'v=$(disk_free "$HOME"); kb=', 'v=$(disk_free .); kb='),
    ("the load1 check is back", BROKEN0, LOAD_BACK),
    ("the swap floor is back", BROKEN0, SWAP_BACK),
    ("the Swapouts check is back", WAIT, SWAPOUTS_BACK),
]


def main():
    which = sys.argv[1:] or ["rank", "gate", "load", "tmp"]
    mutations = {"rank": RANK_MUTATIONS, "gate": GATE_MUTATIONS, "load": LOAD_MUTATIONS, "tmp": TMP_MUTATIONS}
    if any(w not in mutations for w in which):
        sys.exit("usage: mutate.py [rank|gate|load|tmp]")
    text = SCRIPT.read_text()
    survived = []
    total = 0
    with tempfile.TemporaryDirectory() as tmp:
        for part, name, old, new in [(w, *m) for w in which for m in mutations[w]]:
            if os.environ.get("MUTATE_ONLY") and os.environ["MUTATE_ONLY"] not in name:
                continue
            total += 1
            if text.count(old) != 1:
                sys.exit(f"mutation {name!r}: pattern found {text.count(old)} times, want 1")
            mutant = Path(tmp) / "mutant"
            mutant.write_text(text.replace(old, new))
            if subprocess.run(["sh", "-n", str(mutant)], capture_output=True).returncode != 0:
                sys.exit(f"mutation {name!r} is not valid shell, so a failure would prove nothing")
            env = {**os.environ, "HEAVY_GATE_SCRIPT": str(mutant), "PYTHONDONTWRITEBYTECODE": "1"}
            r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(HERE), "-p", PATTERN.get(part, "test_heavy_gate.py"), "-f", *SELECT[part]], env=env,
                               capture_output=True, text=True)
            killed = r.returncode != 0
            print(("killed  " if killed else "SURVIVED"), name, flush=True)
            if not killed:
                survived.append(name)
    print(f"{total - len(survived)}/{total} mutations killed")
    sys.exit(1 if survived else 0)


if __name__ == "__main__":
    main()
