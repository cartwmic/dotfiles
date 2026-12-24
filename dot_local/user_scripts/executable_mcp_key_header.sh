#!/bin/sh
#
# mcp_key_header.sh HEADER op://vault/item/field
#
# Print {"HEADER": "<the secret>"}: what Claude Code (headersHelper) and Codex (http_headers_helper) run when they connect to an MCP
# server, so the key is not in their settings. apply_harness_config.sh writes the call. The value comes from op_read_cached.sh next to
# this file, which keeps the one private copy. Personal profile only (docs/profiles.md).
#
# Both programs drop the server when the command fails or takes over 10 s. So a key that cannot be read prints {} and exits 0, and the
# server is used without the header. That is said on stderr and as one line, event "header-left-out", in the log op_read_cached.sh
# keeps ($XDG_STATE_HOME/agent-harness/op-read-cached.jsonl): the header, the reference and the exit code, never a value.

set -eu

if [ $# -ne 2 ]; then
	echo "Usage: mcp_key_header.sh HEADER op://vault/item/field" >&2
	exit 2
fi

rc=0
# 7 s for `op` leaves time to print an answer within the 10 s.
value=$(OP_READ_TIMEOUT_SECONDS="${OP_READ_TIMEOUT_SECONDS:-7}" "${0%/*}/op_read_cached.sh" "$2") || rc=$?

# A control character cannot stand in a header, nor unescaped in JSON.
case $value in
'' | *[[:cntrl:]]*)
	echo "[mcp_key_header.sh] WARN: no usable value for $2 (exit $rc); connecting without $1" >&2
	log_dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-harness"
	(umask 077 && mkdir -p "$log_dir" && printf '{"ts":"%s","event":"header-left-out","ref":"%s","header":"%s","exit":%s,"script":"mcp_key_header.sh"}\n' \
		"$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" "$1" "$rc" >>"$log_dir/op-read-cached.jsonl") 2>/dev/null || true
	echo '{}'
	;;
*)
	printf '{"%s": "%s"}\n' "$1" "$(printf '%s' "$value" | sed 's/[\\"]/\\&/g')"
	;;
esac
