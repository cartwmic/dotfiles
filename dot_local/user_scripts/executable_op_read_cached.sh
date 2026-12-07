#!/bin/sh
#
# op_read_cached.sh
#
# Read a 1Password secret reference, caching the value on local disk so that
# repeated reads do not hit the network.
#
# Why this exists: pi resolves a provider's `apiKey` shell command on EVERY
# model request and deliberately bypasses its own command cache
# (dist/core/provider-composer.js -> resolveConfigValueOrThrow ->
# resolveConfigValueUncached). It runs the command through execSync with a
# hard 10s timeout and discards stderr. A bare `!op read ...` therefore costs
# one 1Password round trip per request, measured at 1.0-9.5s via a service
# account and ~7.8s via desktop-app fallback. Whenever that crosses 10s pi
# fails the turn with:
#
#   API key auth failed for provider <id>: Failed to resolve API key for
#   provider "<id>" from shell command: op read 'op://...' --no-newline
#
# It also burns one of the service account's 1000 reads/hour per request, and
# exhausting that makes the failure persistent until the window resets.
#
# Usage:
#   op_read_cached.sh op://vault/item/field
#
# In ~/.pi/agent/models.json (source: dot_pi/private_agent/private_models.json.tmpl,
# or the pi-provider field of the relevant 1Password item):
#   "apiKey": "!$HOME/.local/user_scripts/op_read_cached.sh op://vault/item/field"
#
# An absolute $HOME path is used rather than relying on PATH because pi may be
# launched from contexts that do not source the interactive shell profile.
#
# Environment:
#   OP_READ_CACHE_TTL_MINUTES  cache lifetime in minutes (default 720 = 12h)
#   OP_READ_CACHE_DIR          cache location (default ~/.cache/agent-harness/secrets)
#   OP_READ_TIMEOUT_SECONDS    how long `op read` may run on a miss. Default: 5 when a stale value can be served
#                              (half of pi's 10s, so the stale value still reaches pi in time under load; the same
#                              budget as claude-compat-guard), 20 when nothing is cached (waiting is the only way
#                              to get a value, and callers other than pi have no 10s limit)
#
# A fresh cache hit is the hot path (pi runs this on every model request), so it
# runs first and does as little as it can: no `op` lookup, no token read, no
# hashing. The entry lives at $cache_dir/ref/<vault>/<item>/<field>.v (or
# .../<item>/<section>/<field>.v), a path built from the reference with shell
# expansion only, and the hit costs one `find` (the age check) and one `cat`, plus the shell's own reads of /proc/uptime (the `read` builtin: no
# process, so no fork) for the clock below. The
# `.v` suffix keeps a field and a section of the same name apart; the one clash
# left is a section literally named "<field>.v" next to a field "<field>".
# References with an empty, absolute or `.` segment, or any `..`, are refused. Entries
# from the older layout ($cache_dir/<sha256 of the reference>) are copied to the
# new path, with their age, on first use; the old file is kept, so rolling this
# script back still finds its cache.
#
# Exit codes (a caller reads the code, never the stderr text). A value is served (fresh hit, a read, or a stale entry when `op` fails) with exit 0.
# With nothing cached, a failed read says why:
#   66  the item, field or vault does not exist ("isn't an item", "does not have a field", ...)
#   77  1Password refused the credential (unauthorized, invalid or malformed token, 401/403)
#   75  `op` is not installed, timed out (the watchdog's kill), or failed in any other way (network, outage): try again later
#   69  no service-account token (OP_SERVICE_ACCOUNT_TOKEN, else the token file): `op` is not run, because without the token it would
#       fall back to the desktop app
#   1   `op` exited 0 but printed nothing (an empty value): nothing is cached
#   2   usage error   143  killed by the caller
# `op` itself exits 1 for all of its failures, so 66/77/75 come from its stderr (the helper keeps it in a private temp file that is
# removed on every exit path). The Connect fallback note the op shim prints first ("op: 1Password Connect (...) failed ...; retrying on
# the service account") is ignored: the answer of the real `op` that ran after it is what counts. The jsonl log line of a failed read
# carries the class as "class":"missing|auth|unavailable|empty" (and "reason":"timeout|error" as before); never a value.
#
# Cache entries are plaintext secrets in a 0700 directory with 0600 files,
# outside any git tree. They are NOT in this repository.
#
# If `op` fails on a cache miss but a stale entry exists, the stale value is
# served rather than failing the caller. That is the whole point: a transient
# 1Password outage, a slow network, or an exhausted rate limit must not break
# an in-flight pi session. Rotate deliberately with --refresh.

set -eu

SCRIPT_NAME="op_read_cached.sh"

log() {
	printf '[%s] %s\n' "$SCRIPT_NAME" "$*" >&2
}

# One line per refusal, stale serve, failed read, slow hit or kill by the caller, in $XDG_STATE_HOME/agent-harness/op-read-cached.jsonl: a time, the event and the
# reference, and for a failed read why (timeout or error) and how long `op` ran. Never a value. Best effort: a write that fails
# does not change the outcome. $3, when given, is extra JSON fields (no leading comma).
record_event() {
	state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
	(umask 077 && mkdir -p "$state_dir") 2>/dev/null || return 0
	escaped_ref=$(printf '%s' "$2" | sed 's/\\/\\\\/g; s/"/\\"/g')
	printf '{"ts":"%s","event":"%s","ref":"%s",%s"script":"op_read_cached.sh"}\n' \
		"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$escaped_ref" "${3:+$3,}" >> "$state_dir/op-read-cached.jsonl" 2>/dev/null || true
}

# The clock for the seconds a run has taken: whole seconds, read without starting a process, because a fresh hit is the hot path and
# forks are what stall. Where there is a /proc (Linux, any shell) it is /proc/uptime, read with the `read` builtin. Where there is none
# (macOS, whose /bin/sh is bash) it is bash's $SECONDS. Where there is neither (dash without /proc) $elapsed stays empty and the field
# is null. Every number is checked to be digits before any arithmetic, so a bad reading can never abort the script under `set -eu`.
up_s=''
read_uptime() {
	up_s=''
	if [ -r /proc/uptime ]; then
		read -r up_s _ 2>/dev/null </proc/uptime || up_s=''
	fi
	up_s=${up_s%%.*}
	case $up_s in
	'' | *[!0-9]*) up_s='' ;;
	esac
}

# Sets $elapsed to the seconds since the script started, or to empty when no clock is available. No command substitution.
elapsed_now() {
	elapsed=''
	if [ -n "$start_up" ]; then
		read_uptime
		if [ -n "$up_s" ]; then
			elapsed=$((up_s - start_up))
		fi
	fi
	if [ -z "$elapsed" ]; then
		# shellcheck disable=SC3028 # $SECONDS is bash's, which is the sh on macOS, where there is no /proc; unset elsewhere
		elapsed=${SECONDS:-}
	fi
	case $elapsed in
	'' | *[!0-9]*) elapsed='' ;;
	esac
}

read_uptime
start_up=$up_s

# Pi runs this through execSync with a hard 10 s timeout and throws away stderr, so a kill must leave its own record.
# Every phase records a SIGTERM/INT/HUP from the caller with the phase it reached and how long the script ran (seconds from the
# clock above; null when the shell has none). A script the system never schedules (seen 2026-11-18: 35-74 s whole-Mac stalls
# under memory pressure) cannot record anything; the coordinator's load.log lag column shows those.
phase=start
on_kill() {
	elapsed_now
	record_event caller-killed "${ref:-}" "$(printf '"phase":"%s","seconds":%s' "$phase" "${elapsed:-null}")"
	exit 143
}
trap on_kill TERM INT HUP

usage() {
	cat >&2 <<EOF
Usage: $SCRIPT_NAME [--refresh] op://vault/item/field

  --refresh   ignore any cached value and re-read from 1Password
EOF
}

refresh=false
ref=""

while [ $# -gt 0 ]; do
	case "$1" in
	--refresh)
		refresh=true
		;;
	--no-newline)
		# Accepted and ignored: output never has a trailing newline. Present so
		# an existing `op read ... --no-newline` invocation can be swapped in place.
		;;
	-h | --help)
		usage
		exit 0
		;;
	-*)
		log "ERROR: unknown option: $1"
		usage
		exit 2
		;;
	*)
		if [ -n "$ref" ]; then
			log "ERROR: only one secret reference may be given"
			exit 2
		fi
		ref="$1"
		;;
	esac
	shift
done

if [ -z "$ref" ]; then
	log "ERROR: missing secret reference"
	usage
	exit 2
fi

case "$ref" in
op://*) ;;
*)
	log "ERROR: not a 1Password secret reference: $ref"
	exit 2
	;;
esac

ref_path="${ref#op://}"
case "$ref_path" in
"" | /* | */ | *//* | *..* | . | ./* | */./* | */. | *"
"*)
	log "ERROR: secret reference has an empty or unsafe path: $ref"
	exit 2
	;;
esac

cache_dir="${OP_READ_CACHE_DIR:-$HOME/.cache/agent-harness/secrets}"
ttl_minutes="${OP_READ_CACHE_TTL_MINUTES:-720}"
cache_file="$cache_dir/ref/$ref_path.v"

# `find -mmin` is portable across BSD and GNU find; `stat` format flags are not.
cache_is_fresh() {
	[ -s "$cache_file" ] || return 1
	[ -n "$(find "$cache_file" -prune -mmin -"$ttl_minutes" 2>/dev/null)" ]
}

emit_cache() {
	cat "$cache_file"
}

# A hit normally takes milliseconds; one that took seconds is the machine stalling, and pi's 10 s limit is near. It is timed with the clock
# above, so it is recorded on Linux in any shell (dash included) and on macOS; only a shell with no /proc and no $SECONDS records none
# (kills are recorded in every shell, with a null time there). Whole seconds, so a stall of 2 to 3 s can read 3. The record command, its
# argument expansion included, runs in a background child with its output detached from the caller's pipe, so recording a stall never
# adds to the time the caller waits. A hit under 3 s starts nothing.
note_slow_hit() {
	elapsed_now
	if [ -n "$elapsed" ] && [ "$elapsed" -ge 3 ]; then
		record_event slow-hit "$ref" "\"seconds\":$elapsed" </dev/null >/dev/null 2>&1 &
	fi
}

# The hot path: a fresh hit, before anything else.
phase=hit
if [ "$refresh" = false ] && cache_is_fresh; then
	emit_cache
	note_slow_hit
	exit 0
fi
phase=miss

if ! command -v op >/dev/null 2>&1; then
	log "ERROR: 1Password CLI (op) not found on PATH"
	exit 75
fi

# Rotation-proof: the file always wins when the env var is absent. Some callers
# (e.g. loop-engine fan-out workers spawned through dagu) run with a curated
# environment that drops OP_SERVICE_ACCOUNT_TOKEN; without this fallback `op`
# falls back to desktop-app integration and pops a Touch ID unlock prompt
# whenever 1Password is locked. Same convention as apply_harness_config.sh and
# the zshrc block, which only cover shells and their children.
if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ] && [ -r "$HOME/.config/agent-harness/op-service-token" ]; then
	OP_SERVICE_ACCOUNT_TOKEN="$(cat "$HOME/.config/agent-harness/op-service-token")"
	export OP_SERVICE_ACCOUNT_TOKEN
fi

# Portable sha256 across macOS (shasum) and Ubuntu (sha256sum). Only used to find an entry in the older layout.
hash_ref() {
	if command -v shasum >/dev/null 2>&1; then
		printf '%s' "$1" | shasum -a 256 | cut -d' ' -f1
	elif command -v sha256sum >/dev/null 2>&1; then
		printf '%s' "$1" | sha256sum | cut -d' ' -f1
	else
		log "ERROR: neither shasum nor sha256sum available"
		exit 1
	fi
}

(umask 077 && mkdir -p "${cache_file%/*}")

# Older layout: copy the entry, keeping its age, so the TTL still counts from when it was read.
if [ ! -e "$cache_file" ]; then
	legacy_file="$cache_dir/$(hash_ref "$ref")"
	if [ -s "$legacy_file" ]; then
		# Copy to a temporary name, then rename: a concurrent caller never sees a half-written file.
		if ! (umask 077 && cp -p "$legacy_file" "$cache_file.$$" && mv -f "$cache_file.$$" "$cache_file"); then
			# The copy failed (a full disk, say): read the old file where it is rather than fail.
			rm -f "$cache_file.$$"
			log "WARN: could not copy the cached value for $ref to the new layout; using the old file"
			cache_file="$legacy_file"
		fi
		if [ "$refresh" = false ] && cache_is_fresh; then
			phase=hit
			emit_cache
			note_slow_hit
			exit 0
		fi
	fi
fi


# Without a service-account token `op` would fall back to the desktop app, so never run it (playbook 78819cbd). A fresh
# cache hit above needs no `op`. A stale entry is still served, as on any other op failure, so a caller is not broken.
if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
	if [ -s "$cache_file" ]; then
		log "WARN: 1Password service account token not set; refusing to use the desktop app (playbook 78819cbd); serving stale cached value for $ref"
		record_event stale-served "$ref"
		emit_cache
		exit 0
	fi
	log "ERROR: 1Password service account token not set; refusing to use the desktop app (playbook 78819cbd)"
	record_event refused "$ref"
	exit 69
fi

value=""
# Pure service-account mode. With OP_SERVICE_ACCOUNT_TOKEN set, `op` should
# never touch the 1Password desktop app, but on macOS it still discovers the app
# through $HOME (~/Library/Group Containers/...1password, ~/.config/op) and can
# block forever on desktop-app integration when the app is locked or the caller
# isn't in the GUI session (seen 2026-10-18 after a Herdr relaunch: every `op`
# call hung with no network activity, while the same token under an empty HOME
# answered instantly). Run `op` under a dedicated empty HOME so the service
# account is the only auth path. Without a token, fall back to the normal HOME.
op_sa() {
	if [ -n "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
		sa_home="${OP_SA_HOME:-$HOME/.cache/agent-harness/op-sa-home}"
		(umask 077 && mkdir -p "$sa_home")
		HOME="$sa_home" XDG_CONFIG_HOME="$sa_home/.config" exec op "$@"
	else
		exec op "$@"
	fi
}

# Never let a wedged `op` hang the caller: kill it after a bound and fall
# through to the stale-cache path below.
if [ -s "$cache_file" ]; then
	op_timeout_seconds="${OP_READ_TIMEOUT_SECONDS:-5}"
else
	op_timeout_seconds="${OP_READ_TIMEOUT_SECONDS:-20}"
fi
cmd_pid=""
watchdog_pid=""
# End the watchdog subshell and its sleep with signals that cannot be lost. A SIGTERM that reaches a just-forked subshell before it has
# cleared the traps it inherited is dropped (dash notes the signal, then clears the trap that would have run it), so a subshell
# stopped with SIGTERM could live on for the whole bound, holding the caller's stdout and stderr (dash's saved copies of them), and
# the `wait` below would wait that long too. STOP first: the subshell then cannot run its `kill -9` when its sleep dies. Then kill
# the sleep (the subshell's only child), then the subshell.
stop_watchdog() {
	kill -STOP "$1" 2>/dev/null || return 0
	pkill -9 -P "$1" 2>/dev/null || true
	kill -9 "$1" 2>/dev/null || true
}
run_bounded() {
	"$@" &
	cmd_pid=$!
	( sleep "$op_timeout_seconds"; kill -9 "$cmd_pid" 2>/dev/null ) >/dev/null 2>&1 &
	watchdog_pid=$!
	cmd_rc=0; wait "$cmd_pid" || cmd_rc=$?
	stop_watchdog "$watchdog_pid"
	wait "$watchdog_pid" 2>/dev/null || true
	return "$cmd_rc"
}

op_started=$(date +%s)
op_rc=0
# The read runs in this shell (not in a $(...)), its output in a private file, so a signal from the caller interrupts
# `wait` at once. The caller may kill this script before the bound: pi's execSync sends SIGTERM at 10 s, inside the
# 20 s no-cache bound. Record that read as failed, stop `op` and the watchdog, and exit, so the log still shows it.
op_out="$cache_file.out.$$"
op_err="$cache_file.err.$$"
# A signal runs the trap at the first command after a `&`, before the `x_pid=$!` that names what it started. `$!` is already
# set then, so the handler takes it from there: missing the watchdog leaves a subshell that holds the caller's stdout (dash's
# saved copy of it) for the whole bound, and missing `op` leaves it running. bang_before tells a new `$!` from an older one.
# Read $! without ${!:-}: macOS /bin/sh (Bash 3.2) parses ${!...} as indirect expansion and fails with bad substitution.
set +u
bang_before=$!
set -u
on_caller_kill() {
	set +u
	cur_bang=$!
	set -u
	[ -n "$cmd_pid" ] || { [ "$cur_bang" != "$bang_before" ] && cmd_pid=$cur_bang; } || true
	[ -n "$watchdog_pid" ] || { [ -n "$cmd_pid" ] && [ "$cur_bang" != "$cmd_pid" ] && watchdog_pid=$cur_bang; } || true
	[ -n "$cmd_pid" ] && kill -9 "$cmd_pid" 2>/dev/null || true
	[ -z "$watchdog_pid" ] || stop_watchdog "$watchdog_pid"
	rm -f "$op_out" "$op_err"
	record_event op-failed "$ref" "$(printf '"reason":"caller-killed","op_exit":null,"op_seconds":%s' "$(($(date +%s) - op_started))")"
	exit 143
}
trap on_caller_kill TERM INT HUP
trap 'rm -f "$op_out" "$op_err"' EXIT
(umask 077 && : >"$op_out" && : >"$op_err")
run_bounded op_sa read "$ref" --no-newline >"$op_out" 2>"$op_err" || op_rc=$?
phase=after-op
trap on_kill TERM INT HUP
value="$(cat "$op_out")"

# Why a failed read failed, from op's stderr (op exits 1 for everything). The watchdog's kill (137) is a timeout whatever op printed.
# Patterns are what the real op prints (read 2026-12-04): a missing field "item 'v/i' does not have a field 'f'", a missing item
# "\"i\" isn't an item in the \"v\" vault", a missing vault "\"v\" isn't a vault in this account", a malformed token "error initializing
# client: Validation: (failed to session.DecodeSACredentials)". A bare "not found" is not a missing-item sign (DNS "host not found", a proxy's "404 page not found", a shell's "op: not found"). `error initializing client` alone also covers a network failure, so it is not an auth sign.
classify_failure() {
	op_class=unavailable
	op_exit_code=75
	if [ "$op_rc" -eq 137 ] || [ "$op_rc" -eq 126 ] || [ "$op_rc" -eq 127 ]; then
		# 137: the watchdog's kill. 126/127: the shell could not run `op` (a broken wrapper), whatever its "not found" text says.
		return 0
	elif [ "$op_rc" -eq 0 ]; then
		op_class=empty
		op_exit_code=1
		return 0
	fi
	# Leave out the shim's Connect-fallback note; what is left is the real op's own answer.
	real_err=$(grep -v '^op: 1Password Connect ' "$op_err" 2>/dev/null || true)
	if printf '%s\n' "$real_err" | grep -Eqi 'unauthorized|forbidden|invalid token|invalid service.account|not signed in|decodesacredentials|\((http )?40[13]\)|(http|status)[ :/]*40[13]'; then
		op_class=auth
		op_exit_code=77
	elif printf '%s\n' "$real_err" | grep -Eqi "does not have a field|isn't an item|isn't a vault|isn't a field|could not find (the )?(item|field|vault)|no such (item|field|vault)"; then
		op_class=missing
		op_exit_code=66
	fi
}
op_class=""
op_exit_code=""
if [ "$op_rc" -ne 0 ] || [ -z "$value" ]; then
	classify_failure
fi
rm -f "$op_out" "$op_err"
trap - EXIT
if [ "$op_rc" -eq 0 ] && [ -n "$value" ]; then
	tmp_file="$cache_file.$$"
	trap 'rm -f "$tmp_file"' EXIT
	(umask 077 && printf '%s' "$value" >"$tmp_file")
	mv -f "$tmp_file" "$cache_file"
	trap - EXIT
	printf '%s' "$value"
	exit 0
fi

# 137 is the watchdog's kill -9. A zero exit with no output counts as an error.
case "$op_rc" in
137) op_failure=timeout ;;
*) op_failure=error ;;
esac
op_detail=$(printf '"reason":"%s","class":"%s","op_exit":%s,"op_seconds":%s' "$op_failure" "$op_class" "$op_rc" "$(($(date +%s) - op_started))")

if [ -s "$cache_file" ]; then
	log "WARN: op read failed ($op_failure) for $ref; serving stale cached value"
	record_event op-failed-stale-served "$ref" "$op_detail"
	emit_cache
	exit 0
fi

log "ERROR: op read failed ($op_failure, $op_class) for $ref and no cached value is available"
record_event op-failed "$ref" "$op_detail"
exit "$op_exit_code"
