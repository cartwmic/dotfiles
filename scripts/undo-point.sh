#!/bin/bash
set -euo pipefail; umask 077
name=$1; src=$2; shift 2
root=${UNDO_ROOT:-$HOME/.local/state/polish-undo-points}; stop=${UNDO_STOP:-$HOME/.local/state/dotfiles-apply/stop}
d=$root/$name; [ ! -e "$d" ] || { echo "exists: $d" >&2; exit 1; }
mkdir -p "$d/files"; chmod 700 "$root" "$d"
sha=$(git -C "$src" rev-parse HEAD)
{ echo '#!/bin/bash'; echo 'set -euo pipefail'
  printf 'mkdir -p %q; echo %q > %q\n' "$(dirname "$stop")" "undo point $name was restored; remove this file to apply again" "$stop"
  printf 'test -z "$(git -C %q status --porcelain)" || { echo "source checkout has edits: nothing restored"; exit 1; }\n' "$src"
  printf 'git -C %q reset -q --keep %s\n' "$src" "$sha"; } > "$d/restore.sh"
for f in "$@"; do
  if [ -L "$f" ]; then printf 'mkdir -p %q; ln -sfn %q %q; echo restored link %q\n' "$(dirname "$f")" "$(readlink "$f")" "$f" "$f" >> "$d/restore.sh"
  elif [ -d "$f" ]; then mkdir -p "$d/files$(dirname "$f")"; cp -a "$f" "$d/files$f"; diff -r --no-dereference "$f" "$d/files$f"
    printf 'rm -rf %q %q; mkdir -p %q; cp -a %q %q; [ ! -e %q ] || mv %q %q; mv %q %q; diff -r --no-dereference %q %q; rm -rf %q; echo restored folder %q\n' "$f.undo-tmp" "$f.undo-old" "$(dirname "$f")" "$d/files$f" "$f.undo-tmp" "$f" "$f" "$f.undo-old" "$f.undo-tmp" "$f" "$d/files$f" "$f" "$f.undo-old" "$f" >> "$d/restore.sh"
  elif [ -e "$f" ]; then mkdir -p "$d/files$(dirname "$f")"; cp -p "$f" "$d/files$f"; cmp "$f" "$d/files$f"
    printf 'cp -p %q %q && mv -f %q %q && cmp %q %q && echo restored %q\n' "$d/files$f" "$f.undo-tmp" "$f.undo-tmp" "$f" "$d/files$f" "$f" "$f" >> "$d/restore.sh"
  else printf 'rm -f %q; echo removed %q\n' "$f" "$f" >> "$d/restore.sh"; fi
done
chmod 700 "$d/restore.sh"; echo "saved $# files at $sha"; echo "way back: $d/restore.sh"
