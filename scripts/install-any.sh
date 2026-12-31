#!/bin/bash
set -euo pipefail
original_mask=$(umask)
umask 077
name=$1
sha=$2
[[ $name =~ ^[[:alnum:]_.-]+$ ]] || exit 2
N=$HOME/tmp/apply-$name
S=$HOME/.local/share/chezmoi
holds=$HOME/.local/state/dotfiles-apply/install-holds
mkdir -p "$N"
umask "$original_mask"
git -C "$S" fetch -q origin main
unpacked=$(mktemp -d "$N/new.XXXXXXXX")
trap 'rm -rf -- "$unpacked"' EXIT
git -C "$S" archive "$sha" | tar -x -C "$unpacked"

cp "$holds" "$N/holds.txt"
mapfile -t held < "$N/holds.txt"
for f in "${held[@]}"; do
    echo "held: $f"
done
contains() {
    local wanted=$1 item
    shift
    for item; do
        [[ $item != "$wanted" ]] || return 0
    done
    return 1
}
read -ra skip <<< "${SKIP:-}"
read -ra run <<< "${RUN:-}"
read -ra first <<< "${FIRST:-}"
read -ra save <<< "${SAVE:-}"
chezmoi --source "$unpacked" status --exclude=scripts,dirs > "$N/now.txt"
chezmoi --source "$unpacked" status --include=scripts > "$N/scripts.txt"
chezmoi --source "$unpacked" status --include=dirs > "$N/dirs.txt"
files=()
args=()
: > "$N/selected.txt"
while IFS= read -r line; do
    f=${line:3}
    if [[ ${SKIP:-} == all ]] || contains "$f" "${skip[@]}" "${held[@]}"; then
        echo "left pending: $f"
        args+=(--leave-pending "$HOME/$f")
    else
        files+=("$HOME/$f")
        echo "$line" >> "$N/selected.txt"
    fi
done < "$N/now.txt"
for f in "${skip[@]}"; do
    [[ $f == all ]] || contains "$HOME/$f" "${args[@]}" || { echo "STOP: $f in SKIP is not waiting"; exit 1; }
done
while IFS= read -r line; do
    d=${line:3}
    for path in "${args[@]}"; do
        if [[ $path == "$HOME/$d/"* ]]; then args+=(--leave-pending "$HOME/$d"); break; fi
    done
done < "$N/dirs.txt"
scripts=()
while IFS= read -r line; do
    s=${line:3}
    if contains "$s" "${run[@]}" && ! contains "$s" "${held[@]}"; then
        scripts+=("$HOME/$s")
    else
        echo "script left pending: $s"
        args+=(--leave-pending "$HOME/$s")
    fi
done < "$N/scripts.txt"
(( ${#scripts[@]} == ${#run[@]} )) || { echo "STOP: a requested script is held or not waiting"; exit 1; }
for f in "${first[@]}"; do
    contains "$HOME/$f" "${files[@]}" || { echo "STOP: $f is held or not selected"; exit 1; }
done
cat "$N/selected.txt"
if [[ ${3:-} != go ]]; then
    : > "$N/diff.txt"
    if (( ${#files[@]} )); then
        chezmoi --source "$unpacked" diff --exclude=scripts "${files[@]}" > "$N/diff.txt"
    fi
    cp "$N/now.txt" "$N/preview.txt"
    cp "$N/holds.txt" "$N/preview-holds.txt"
    cp "$N/selected.txt" "$N/list.txt"
    wc -l "$N/diff.txt"
    exit 0
fi
cmp "$N/now.txt" "$N/preview.txt"
cmp "$N/holds.txt" "$N/preview-holds.txt"
cmp "$N/selected.txt" "$N/list.txt"
(( ${#files[@]} + ${#scripts[@]} )) || { echo "nothing to install"; exit 0; }
list=$(t3 workflow list)
if grep -E "^\S+ +(running|paused|waiting|queued|pending|starting) +(${BLOCK:-land|review|change|vouch|merge-gate}) " <<< "$list"; then
    echo "STOP: a landing or review is open"
    exit 1
fi
bash "$(dirname "$0")/undo-point.sh" "20261222-before-$name" "$S" "${files[@]}" "${save[@]}"
date -u +%FT%TZ > "$N/start.txt"
installed=()
for f in "${first[@]}"; do
    later=()
    for path in "${files[@]}"; do
        if [[ $path != "$HOME/$f" ]] && ! contains "$path" "${installed[@]}"; then later+=(--leave-pending "$path"); fi
    done
    while IFS= read -r line; do later+=(--leave-pending "$HOME/${line:3}"); done < "$N/dirs.txt"
    dotfiles-apply --contains "$sha" "${args[@]}" "${later[@]}" "$HOME/$f" >> "$N/apply-first.txt" 2>&1 || { tail -20 "$N/apply-first.txt"; exit 1; }
    installed+=("$HOME/$f")
done
dotfiles-apply --contains "$sha" "${args[@]}" "${files[@]}" "${scripts[@]}" > "$N/apply.txt" 2>&1 || { tail -20 "$N/apply.txt"; exit 1; }
echo "apply exit 0"
if printf '%s\n' "${files[@]}" | grep -E '/\.local/share/agent-harness/(workflow_clients|change|seats)/.*\.(ts|json)$' >/dev/null && ! printf '%s\n' "${files[@]}" | grep '/\.t3/workflows/' >/dev/null; then
    touch "$HOME/.t3/workflows/land.ts"
fi
date -u +%FT%TZ > "$N/end.txt"
chezmoi --source "$S" status
if "$HOME/.local/user_scripts/verify_dotfiles.sh" > "$N/verify.txt" 2>&1; then
    echo "verify PASS"
else
    tail -20 "$N/verify.txt"
    chezmoi --source "$S" status --exclude=scripts > "$N/remaining.txt"
    [[ -s $N/remaining.txt ]] || exit 1
    while IFS= read -r line; do
        contains "$HOME/${line:3}" "${args[@]}" || exit 1
    done < "$N/remaining.txt"
    echo "Only explicitly pending paths differ"
fi
