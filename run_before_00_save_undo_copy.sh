#!/bin/sh
# Before a whole `chezmoi apply` writes a new version's files, keep the present ones for dotfiles-undo. Personal profile only (.chezmoiignore).
# dotfiles-apply saves its own copy earlier, and this then does nothing. The source's copy of the command runs, because the first apply has none installed.
# dotfiles-update writes the files first and runs this script afterwards, alone (--include=scripts): the files on disk are then already the new ones, so
# no copy is kept, only the record that they are installed.
# A failed save is said loudly and never stops the apply: a container applies this way at every start.
set -eu
applied=
case " ${CHEZMOI_ARGS:-} " in *" --include=scripts "* | *" --include scripts "* | *" -i scripts "*) applied=--applied ;; esac
python3 "$CHEZMOI_SOURCE_DIR/dot_local/bin/executable_dotfiles-undo" save $applied ||
  echo "[save_undo_copy] ERROR: no copy of the present setup was kept, so dotfiles-undo cannot come back to it (~/.local/state/dotfiles-undo/log.jsonl says why). The apply goes on." >&2
