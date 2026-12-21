#!/bin/sh
# Ignoring config.toml does not stop mise reading a copy left by an earlier apply.
set -eu
exec python3 "$CHEZMOI_SOURCE_DIR/scripts/mise-migrate.py" retire-shared-mise-config
