# Shared by the kit wrappers in ../bin (sourced, never run): finds the installed kit and a node that can run it.
# Exit 3 means the kit is not installed here or no usable node is, the same code agent-traces uses.
kit="${AGENT_KIT:-$HOME/.local/share/agent-kit}"

kit_node() {
  node="${AGENT_KIT_NODE:-}"
  [ -n "$node" ] || { [ -x "$HOME/.local/share/mise/shims/node" ] && node="$HOME/.local/share/mise/shims/node"; }
  [ -n "$node" ] || node="$(command -v node || true)"
  if [ ! -x "$node" ]; then
    echo "$name: no node found (looked at AGENT_KIT_NODE, $HOME/.local/share/mise/shims/node and PATH); the kit needs node 22.19 or later" >&2
    exit 3
  fi
  version="$("$node" -p 'process.versions.node' 2>/dev/null || true)"
  case "$version" in
    [0-9]*.[0-9]*.[0-9]*) ;;
    *) echo "$name: could not read the node version from $node; the kit needs node 22.19 or later" >&2; exit 3 ;;
  esac
  major="${version%%.*}"
  rest="${version#*.}"
  minor="${rest%%.*}"
  if [ "$major" -lt 22 ] || { [ "$major" -eq 22 ] && [ "$minor" -lt 19 ]; }; then
    echo "$name: node $version at $node is too old; the kit needs node 22.19 or later (set AGENT_KIT_NODE to a newer node)" >&2
    exit 3
  fi
}

kit_program() {
  program="$kit/node_modules/@cartwmic/agent-kit/dist/$1"
  if [ ! -f "$program" ]; then
    echo "$name: the agent-kit install here has no $program; apply the dotfiles, then retry, or run: cd $kit && npm ci" >&2
    exit 3
  fi
}
