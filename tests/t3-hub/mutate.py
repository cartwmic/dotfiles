"""Mutation set for the t3-hub tests: each mutation breaks one rule that a source file the suite exercises states in its own header or
comments (the T3 settings modify script, personal and work mode; the Codex config modify script; the seat-file template; the run script
that links skills and refreshes the seat files). Written from those stated rules, not from the tests.

    python3 tests/t3-hub/mutate.py [substring of a mutation name]     (macOS, as the suite is; MUTATE_JOBS parallel runs, default 3)

Each mutation runs in its own copy of the repo (tests/support/killmatrix.py), so the repo is never edited. A mutation that no test
catches is a hole in the suite. tests/support/killmatrix.py tests/t3-hub OUT.json gives the full table: every test under every mutation.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

T = "dot_t3/private_userdata/modify_private_settings.json.tmpl"
C = "dot_codex/modify_private_config.toml.tmpl"
F = ".chezmoitemplates/fleet_seat"
S = "dot_local/share/agent-harness/seats/seats.json"  # the seat policy the seat-file template reads
L = "run_after_21_link_skills_and_refresh_seat_files.sh"
R = "dot_local/user_scripts/executable_refresh_seat_files.sh"

# (name, old text, new text, file relative to the repo root); old must occur exactly once in the file
MUTATIONS = [
    # work mode: the log gate (silent only for read-only commands, an unset command and a dry run; a logging failure never fails the apply)
    ("work: merge is no longer a read-only command", '"" | diff | status | cat | verify | dump | archive | merge) return 0 ;;',
     '"" | diff | status | cat | verify | dump | archive) return 0 ;;', T),
    ("work: a dry run logs", '  if [ "$dry" -eq 1 ]; then\n    return 0\n  fi', '  if false; then\n    return 0\n  fi', T),
    ("work: the flag scan does not stop at --", "      --) break ;;", "      --) ;;", T),
    ("work: --dry-run=false counts as a dry run", "      --dry-run=*) ;; #", "      --dry-run=*) dry=1 ;; #", T),
    ("work: a letters-only short cluster holding n is not a dry run", "only clusters made solely of letters are flags\n              *n*) dry=1 ;;",
     "only clusters made solely of letters are flags\n              *n*) ;;", T),
    ("work: a logging failure fails the apply", "  } >/dev/null 2>&1 || true\n}", "  } >/dev/null 2>&1\n}", T),
    ("work: the log line names a fixed command", '"command":"%s"', '"command":"apply"', T),
    ("work: the word is wrote, not proposed", 'log_apply proposed ",', 'log_apply wrote ",', T),
    ("work: XDG_STATE_HOME is not respected", 'dir="${XDG_STATE_HOME:-$HOME/.local/state}/t3-settings"', 'dir="$HOME/.local/state/t3-settings"', T),
    # work mode: the guards that refuse a malformed input unchanged
    ("work: the iconv UTF-8 guard is gone", "if command -v iconv >/dev/null 2>&1 && ! iconv", "if false && ! iconv", T),
    ("work: the U+FFFD count guard is gone", 'if [ "$out_fffd" -gt "$in_fffd" ]; then', "if false; then", T),
    ("work: duplicate keys are merged", '  [ "$n_stream" != "$n_tostream" ]; then', "  false; then", T),
    ("work: a multi-value input is judged by its first value", 'if length == 1 and (.[0] | type) == "object" then .[0]',
     'if (.[0] | type) == "object" then .[0]', T),
    ("work: a non-object providerInstances is not refused", 'if [ "$shape" = P ]; then', "if false; then", T),
    ("work: a non-object instance is not refused", 'if [ "$shape" = I ]; then', "if false; then", T),
    ("work: a non-object config is not refused", 'if [ "$shape" = C ]; then', "if false; then", T),
    # work mode: the merge, the post-condition and the output form
    ("work: the post-condition is not enforced", 'if [ "$ok" != "true" ]; then', "if false; then", T),
    ("work: idleCompaction is not set", '( if $idle == "" then $merged else $merged | .idleCompaction = $idle end ) as $new', "$merged as $new", T),
    ("work: the log names idleCompaction even when unchanged",
     '[ (if ($doc.idleCompaction? // null) != ($new.idleCompaction? // null) then "idleCompaction" else empty end) ]', '[ "idleCompaction" ]', T),
    ("work: an input unchanged as data is reprinted", 'if [ "$sorted_in" = "$sorted_out" ]; then\n  log_apply unchanged',
     'if false; then\n  log_apply unchanged', T),
    ("work: the output is compact, not pretty", 'pretty=$(printf %s "$out" | jq . 2>/dev/null) || pretty=$out', "pretty=$out", T),
    ("work: a trailing newline is always added", 'if [ "$(tail -c 1 "$spool" | wc -l)" -eq 1 ]; then', "if true; then", T),
    ("work: the work window literal changes", 'AUTO_COMPACT_WINDOWS=\'{"claudeAgent":"300000","coordinator":"200000"}\'\nIDLE_COMPACTION=\'beforeCacheExpires\'\n\n#',
     'AUTO_COMPACT_WINDOWS=\'{"claudeAgent":"250000","coordinator":"200000"}\'\nIDLE_COMPACTION=\'beforeCacheExpires\'\n\n#', T),
    # personal mode: owned instances, codex, names, usage
    ("personal: an owned id dropped from WANT is kept", "def upsert($id): if $want[$id] then .[$id] = $want[$id] else del(.[$id]) end;",
     "def upsert($id): if $want[$id] then .[$id] = $want[$id] else . end;", T),
    ("personal: an owned instance edited in T3 is not restored", "then .[$id] = $want[$id] else", "then .[$id] = (.[$id] // $want[$id]) else", T),
    ("personal: a file with no instances gets an empty providerInstances", "if ($after | length) == 0 and (.providerInstances | not) then . else",
     "if false then . else", T),
    ("personal: codex on with no binary writes an empty path", '(if $bin != "" then .providerInstances.codex', "(if true then .providerInstances.codex", T),
    ("personal: codex off restores an entry that is not ours", 'elif (.providerInstances | type) == "object" and ours then',
     'elif (.providerInstances | type) == "object" and (.providerInstances.codex? != null) then', T),
    ("personal: off removes a displayName that is not ours", ".providerInstances[$id].displayName? == $names[$id] then del", "true then del", T),
    ("personal: on sets no names", 'if $mode == "on" then setNames | dropOnePassword | ownSource', 'if $mode == "on" then dropOnePassword | ownSource', T),
    ("personal: off keeps the usage source", 'elif $mode == "off" then dropNames | dropSource | dropOnePassword', 'elif $mode == "off" then dropNames | dropOnePassword', T),
    ("personal: a key that is not cpa_ is written", "case $key in cpa_*) true ;; *) false ;; esac", "true", T),
    ("personal: the coordinator's name changes", '"coordinator":"Claude (coordinator)"', '"coordinator":"Coordinator"', T),
    # personal mode: compaction, idle, environment, worktrees, output
    ("personal: an absent instance is created for its window",
     'def setCompact: reduce ($windows | keys[]) as $id (.; if (.providerInstances[$id]? | type) == "object" then',
     "def setCompact: reduce ($windows | keys[]) as $id (.; if true then", T),
    ("personal: an empty window leaves our key",
     '(if (.providerInstances[$id].config | type) == "object" then del(.providerInstances[$id].config.autoCompactWindow) else . end)\n         else',
     ".\n         else", T),
    ("personal: the window replaces the whole config",
     "else .providerInstances[$id].config = ((.providerInstances[$id].config // {}) + {autoCompactWindow: $windows[$id]}) end) else . end);",
     "else .providerInstances[$id].config = {autoCompactWindow: $windows[$id]} end) else . end);", T),
    ("personal: an empty idle value is still written", 'def setIdle: if $idle == "" then . else .idleCompaction = $idle end;', "def setIdle: .idleCompaction = $idle;", T),
    ("personal: idle compaction value differs from work", "IDLE_COMPACTION='beforeCacheExpires'\nPREFIX=", "IDLE_COMPACTION='onReturn'\nPREFIX=", T),
    ("personal: an environment entry is appended again, not replaced",
     "if any(.[]; .name == $e.name) then map(if .name == $e.name then $e else . end) else . + [$e] end", ". + [$e]", T),
    ("personal: claudeAgent gets no fizzy grove entry", 'ENV_VARS=\'{"claudeAgent":[{"name":"CLAUDE_CODE_FIZZY_GROVE","sensitive":false,"value":"1"}],', "ENV_VARS='{", T),
    ("personal: worktreesDirectory is not set", "  | .worktreesDirectory = $worktrees", "  | .", T),
    ("personal: Linux worktrees go to the Workshop disk", "{{ else }}{{ $home }}/t3-worktrees{{ end }}'", "{{ else }}/Volumes/Workshop/macbook/t3-worktrees{{ end }}'", T),
    ("personal: an input unchanged as data is reprinted", 'if [ "$sorted_in" = "$sorted_out" ]; then\n  printf %s "$input"', 'if false; then\n  printf %s "$input"', T),
    ("personal: the input's trailing newline is dropped", "\") printf '\\n' ;;", "\") ;;", T),
    ("personal: a non-object input is not passed through", "if ! printf %s \"$input\" | jq -e 'type == \"object\"'", "if false && printf %s \"$input\" | jq -e 'type == \"object\"'", T),
    # personal mode: the seat instances table
    ("seats: the reviewer window is 200000", '(dict "id" "reviewer" "window" "500000"', '(dict "id" "reviewer" "window" "200000"', T),
    ("seats: the lead keeps the advisor", '(dict "id" "lead" "window" "500000" "advisor" false', '(dict "id" "lead" "window" "500000" "advisor" true', T),
    ("seats: the reviewer loses the 5-minute cache", '"cache5m" true', '"cache5x" true', T),
    ("seats: the reviewer's helpers run on Haiku", '"cache5m" true "mcp" "mcp")', '"cache5m" true "subagent" true "mcp" "mcp")', T),
    ("seats: the scout gets the shared MCP file", '"mcp" "mcp-scout"', '"mcp" "mcp"', T),
    ("seats: the lead reads the worker folder", '(list "builder" "reviewer" "computer" "scout") }}\n{{-     $_ := set $inst.config',
     '(list "lead" "builder" "reviewer" "computer" "scout") }}\n{{-     $_ := set $inst.config', T),
    ("seats: the worker CLAUDE.md variable is 0", '(dict "name" "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD" "value" "1"',
     '(dict "name" "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD" "value" "0"', T),
    ("seats: advisor-on seats lose fizzy grove", '{{-   $_ := set $inst "environment" (list $fizzy) }}', '{{-   $_ := set $inst "environment" (list) }}', T),
    ("seats: the hub pair is written with the switch off", '{{- if eq $hub "on" }}\n{{- $want = set (set', "{{- if true }}\n{{- $want = set (set", T),
    ("seats: pi is owned on the Mac", '{{- if and (eq .chezmoi.os "linux") (not (includeTemplate "container" . | fromJson).enabled) }}\n{{- $want = set $want "pi"',
     '{{- if (not (includeTemplate "container" . | fromJson).enabled) }}\n{{- $want = set $want "pi"', T),
    ("seats: the homelab chat seat is written on the Mac", '{{- if eq .chezmoi.os "linux" }}\n{{- /* seat-homelab-chat', "{{- if true }}\n{{- /* seat-homelab-chat", T),
    ("seats: the homelab chat seat keeps the advisor",
     '"environment" (list (dict "name" "CLAUDE_CODE_DISABLE_ADVISOR_TOOL" "value" "1" "sensitive" false) $fizzy)\n      "config" (dict "autoCompactWindow" "500000"',
     '"environment" (list $fizzy)\n      "config" (dict "autoCompactWindow" "500000"', T),
    # Codex config modify script
    ("codex: the caveman block is kept", 'stripped = block_re.sub("", existing)', "stripped = existing", C),
    ("codex: the hub block is written once per old block", "here = \"\" if hub_seen else HERE", "here = HERE", C),
    ("codex: foreign tables in the hub block are dropped", "return here + (foreign", "return here + (\"\"", C),
    ("codex: off removes a model_provider that is not cliproxy", 'top = ours_re.sub("", top)', 'top = key_re.sub("", top)', C),
    ("codex: the default provider line is not added", "        top = line + (", "        top = (", C),
    ("codex: no [hooks.state] header is inserted", 'if not re.search(r"(?m)^\\[hooks\\.state", stripped):', "if False:", C),
    ("codex: the hub block is written with both switches off", 'elif os.environ.get("HUB_HOME"):', "elif True:", C),
    # seat-file template
    ("fleet: Artifact is not denied", '"claude": ["Artifact"]', '"claude": ["Artifacts"]', S),
    ("fleet: a role loses a tool on personal", '"deny_tool_classes": [],\n      "work_deny_tool_classes": ["artifact", "unused_orchestration", "user_question", "file_write"]',
     '"deny_tool_classes": ["file_write"],\n      "work_deny_tool_classes": ["artifact", "unused_orchestration", "user_question", "file_write"]', S),
    ("fleet: the work profile loses its denials", '(eq .ctx.profile "axon-work-computer") (hasKey $def "work_deny_tool_classes")', "false", F),
    ("fleet: the builder has no advisor model", ', "model": "opus-medium" }', " }", S),
    ("fleet: the lead excludes ~/.claude/CLAUDE.md", '"instance": "seat-lead",\n      "instructions": "full"', '"instance": "seat-lead",\n      "instructions": "worker"', S),
    ("fleet: COORDINATOR_SEAT is not the seat", '(dict "COORDINATOR_SEAT" .seat)', '(dict "COORDINATOR_SEAT" "seat")', F),
    ("fleet: a kept canonical skill is turned off", '{{-   $name := base (dir $f) -}}\n{{-   if not (has $name $keep) -}}{{- $_ := set $off $name "off" -}}{{- end -}}',
     '{{-   $name := base (dir $f) -}}\n{{-   if true -}}{{- $_ := set $off $name "off" -}}{{- end -}}', F),
    ("fleet: an installed skill is not turned off", '{{-     if not (has $name $keep) -}}', "{{-     if false -}}", F),
    ("fleet: the scout can edit and write", '"deny_tool_classes": ["artifact", "unused_orchestration", "file_write", "notebook_write"', '"deny_tool_classes": ["artifact", "unused_orchestration", "notebook_write"', S),
    ("fleet: the homelab hook allows a call when unsure", 'python3 -I "$g"; [ $? -eq 0 ] || exit 2', 'python3 -I "$g"; exit 0', F),
    ("fleet: a kept skill that clashes with a bundled one renders", "{{- range $name := $bundledOff -}}{{- if has $name $keep -}}{{ fail",
     "{{- range $name := $bundledOff -}}{{- if false -}}{{ fail", F),
    ("fleet: the builder has no Stop hook", '{{- if and (eq .seat "builder") (eq .ctx.profile "axon-work-computer") -}}\n{{-   $_ := set $seatFile "hooks"', '{{- if false -}}\n{{-   $_ := set $seatFile "hooks"', F),
    ("fleet: the builder does not keep the review skills", '"research-method", "reviewing-prs", "statechart", "systematic-debugging", "triaging-automated-review"]',
     '"research-method", "statechart", "systematic-debugging"]', S),
    # link-and-refresh run script and the refresh script
    ("link: a failed link does not stop the refresh", '  cat "$out" >&2\n  exit 1\n', '  cat "$out" >&2\n', L),
    ("link: the refresh is not run", '\n"$REFRESH"\n', "\n", L),
    ("refresh: it runs outside a chezmoi script", ': "${CHEZMOI_SOURCE_DIR:?run this', ': "${CHEZMOI_SOURCE_DIR:-.}" # run this', R),
    ("refresh: a changed seat file is not rewritten", '    cat "$work/new" > "$seat"  # in place', "    :  # in place", R),
]


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
    import killmatrix  # noqa: E402
    only = sys.argv[1] if len(sys.argv) > 1 else ""
    chosen = [m for m in killmatrix.load_mutants("tests/t3-hub") if only in m[0]]
    if not chosen:
        print("no mutant name contains %r" % only, file=sys.stderr)
        killmatrix.log_run({"tool": "mutate", "suite": "tests/t3-hub", "only": only, "mutants": 0, "outcome": "refused: no mutant matched"})
        return 2
    with ThreadPoolExecutor(max_workers=int(os.environ.get("MUTATE_JOBS", "3"))) as pool:
        results = list(pool.map(lambda m: killmatrix.kills("tests/t3-hub", "test*.py", m), chosen))
    survived = [name for name, ids, err in results if err or not ids]
    for name, ids, err in results:
        print("%s  %s%s" % ("SURVIVED" if (err or not ids) else "CAUGHT  ", name, ("  ERROR " + err) if err else "  (%d tests failed)" % len(ids or [])))
    print("\n%d mutations, %d caught, %d survived" % (len(results), len(results) - len(survived), len(survived)))
    killmatrix.log_run({"tool": "mutate", "suite": "tests/t3-hub", "only": only, "mutants": len(results),
                        "caught": sorted(n for n, ids, err in results if ids and not err), "survived": sorted(survived),
                        "errors": {n: err for n, ids, err in results if err}})
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
