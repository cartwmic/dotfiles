#!/bin/sh
# pod-rsh: run a command in the agent-host pod, in the shape rsync wants for its remote shell (`rsync -e "sh pod-rsh.sh" SRC pod:DEST`): the first
# argument is the host name rsync passes, which is dropped; the rest is the command. Standard input and output go through, so it also works by hand:
#   sh ~/.local/share/agent-host-copy/pod-rsh.sh pod true
# Used by agent-session-copy and steward-inputs-push. The way in is the homelab repo's scripts/agent-host/kubectl.sh (admin kubeconfig fetched at run time).
#
# Settings (environment; the defaults are the live pod):
#   AGENT_HOST_NAMESPACE  agent-host        AGENT_HOST_TARGET   deploy/agent-host
#   AGENT_HOST_CONTAINER  t3                AGENT_HOST_KUBECTL  ~/git/cartwmic-homelab-v2/scripts/agent-host/kubectl.sh
set -eu
shift
exec sh "${AGENT_HOST_KUBECTL:-${HOME:?HOME is not set}/git/cartwmic-homelab-v2/scripts/agent-host/kubectl.sh}" \
  -n "${AGENT_HOST_NAMESPACE:-agent-host}" exec -i "${AGENT_HOST_TARGET:-deploy/agent-host}" -c "${AGENT_HOST_CONTAINER:-t3}" -- "$@"
