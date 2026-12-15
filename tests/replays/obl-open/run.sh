#!/usr/bin/env bash
# Run on an isolated Linux worker. Each independent journey owns its server.
set -euo pipefail
exec python3 -I -B "$(dirname "$0")/replay.py" "$@"
