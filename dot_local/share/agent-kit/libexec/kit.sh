# Shared by the kit wrappers in ../bin (sourced, never run): finds the installed kit and a node that can run it.
# Exit 3 means the kit is not installed here or no usable node is, the same code agent-traces uses.
kit="${AGENT_KIT:-$HOME/.local/share/agent-kit}"

# kit_refuse MESSAGE: say why on stderr, append one JSON line to ${XDG_STATE_HOME:-~/.local/state}/agent-kit/wrapper.jsonl (utc, wrapper, outcome refused, the
# message), exit 3. A log that cannot be written never changes the exit.
kit_refuse() {
  echo "$name: $1" >&2
  {
    dir="${XDG_STATE_HOME:-$HOME/.local/state}/agent-kit"
    escaped="$(printf '%s' "$1" | tr '\n\t' '  ' | tr -d '\000-\037' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')"
    mkdir -p "$dir" && printf '{"utc":"%s","wrapper":"%s","outcome":"refused","reason":"%s"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$escaped" >> "$dir/wrapper.jsonl"
  } 2>/dev/null || :
  exit 3
}

kit_node() {
  node="${AGENT_KIT_NODE:-}"
  [ -n "$node" ] || { [ -x "$HOME/.local/share/mise/shims/node" ] && node="$HOME/.local/share/mise/shims/node"; }
  [ -n "$node" ] || node="$(command -v node || true)"
  if [ ! -x "$node" ]; then
    kit_refuse "no node found (looked at AGENT_KIT_NODE, $HOME/.local/share/mise/shims/node and PATH); the kit needs node 22.19 or later"
  fi
  version="$("$node" -p 'process.versions.node' 2>/dev/null || true)"
  case "$version" in
    [0-9]*.[0-9]*.[0-9]*) ;;
    *) kit_refuse "could not read the node version from $node; the kit needs node 22.19 or later" ;;
  esac
  major="${version%%.*}"
  rest="${version#*.}"
  minor="${rest%%.*}"
  if [ "$major" -lt 22 ] || { [ "$major" -eq 22 ] && [ "$minor" -lt 19 ]; }; then
    kit_refuse "node $version at $node is too old; the kit needs node 22.19 or later (set AGENT_KIT_NODE to a newer node)"
  fi
}

kit_program() {
  program="$kit/node_modules/@cartwmic/agent-kit/dist/$1"
  if [ ! -f "$program" ]; then
    kit_refuse "the agent-kit install here has no $program; apply the dotfiles, then retry, or run: cd $kit && npm ci"
  fi
}
