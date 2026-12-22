#!/bin/sh
# A stale shim shadows the kit in shims-first shells.
set -eu
exec python3 "$CHEZMOI_SOURCE_DIR/scripts/mise-migrate.py" retire-workflows-shim
