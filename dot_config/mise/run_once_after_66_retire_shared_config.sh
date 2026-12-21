#!/bin/sh
# Ignoring the old destination does not stop mise reading the copy left by a previous apply.
set -eu
old="$HOME/.config/mise/config.toml"
[ -e "$old" ] || [ -L "$old" ] || exit 0
if [ ! -f "$HOME/.config/mise/conf.d/00-personal.toml" ] || [ -L "$old" ] || [ ! -f "$old" ] ||
   ! cmp -s "$old" "$CHEZMOI_SOURCE_DIR/dot_config/mise/config.toml"; then
  printf '[retire_shared_config] ERROR: kept %s. Check local edits and the generated personal config before moving the old file out of mise.\n' "$old" >&2
  exit 1
fi
rm "$old"
printf '[retire_shared_config] INFO: removed the unchanged shared copy %s\n' "$old"
