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
started=$(date -u +%FT%TZ)
action=preview
if [[ ${3:-} == go ]]; then action=install; fi
detail=
step=fetch
scratch=
finish() {
    local status=$1
    if [[ -n $scratch ]]; then rm -rf -- "$scratch"; fi
    jq -cn --arg id "$name-$$" --arg utc "$started" --arg revision "$sha" --arg action "$action" \
        --arg step "$step" --arg detail "$detail" --argjson exit "$status" --argjson seconds "$SECONDS" \
        '{id:$id,utc:$utc,revision:$revision,action:$action,step:$step,detail:$detail,exit:$exit,seconds:$seconds}' >> "$N/actions.jsonl"
}
interrupted() {
    trap - EXIT "$1"
    finish "$2"
    kill -s "$1" "$$"
}
trap 'finish "$?"' EXIT
trap 'interrupted TERM 143' TERM
trap 'interrupted INT 130' INT
trap 'interrupted HUP 129' HUP
exec 9< "$N"
flock -n 9 || { step=name-in-use; echo "STOP: $name is in use. Wait or preview under a fresh name."; exit 1; }
umask "$original_mask"
undo_name=20261222-before-$name
if [[ -e ${UNDO_ROOT:-$HOME/.local/state/polish-undo-points}/$undo_name ]]; then
    step=name-in-use
    echo "STOP: $name already has a backup. Preview again with a fresh name and use it for installation."
    exit 1
fi
git -C "$S" fetch -q origin main
scratch=$(mktemp -d "$N/new.XXXXXXXX")
unpacked=$scratch/source
mkdir "$unpacked"
step=archive
tree=$(git -C "$S" rev-parse --verify "$sha^{tree}")
git -C "$S" archive "$tree" | tar -x -C "$unpacked"

step=holds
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
step=status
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
    [[ $f == all ]] || contains "$HOME/$f" "${args[@]}" || { step=skip; detail=$f; echo "STOP: $f in SKIP is not waiting"; exit 1; }
done
while IFS= read -r line; do
    d=${line:3}
    for path in "${args[@]}"; do
        if [[ $path == "$HOME/$d/"* ]]; then args+=(--leave-pending "$HOME/$d"); break; fi
    done
done < "$N/dirs.txt"
step=run
for s in "${run[@]}"; do
    if contains "$s" "${held[@]}"; then
        detail=$s
        echo "STOP: $s is held. Remove it from RUN and preview again."
        exit 1
    fi
done
scripts=()
while IFS= read -r line; do
    s=${line:3}
    source_path=$(chezmoi --source "$unpacked" source-path "$HOME/$s")
    case ${source_path##*/} in
        run_after_*|run_before_*)
            if contains "$s" "${held[@]}"; then
                step=held-automatic-script
                detail=$s
                echo "STOP: $s is held and can run automatically. Wait for its hold to be released."
                exit 1
            fi
            echo "automatic script controlled by dotfiles-apply: $s"
            if contains "$s" "${run[@]}"; then
                step=automatic-script
                detail=$s
                echo "STOP: $s cannot be run by name. Remove it from RUN and preview again. Only the installer can trigger automatic scripts."
                exit 1
            fi
            continue ;;
    esac
    if contains "$s" "${run[@]}"; then
        scripts+=("$HOME/$s")
        echo "selected script: $s"
    else
        echo "script left pending: $s"
        args+=(--leave-pending "$HOME/$s")
    fi
done < "$N/scripts.txt"
for s in "${run[@]}"; do
    contains "$HOME/$s" "${scripts[@]}" || { detail=$s; echo "STOP: $s is not waiting. Remove it from RUN and preview again."; exit 1; }
done
step=first
for f in "${first[@]}"; do
    contains "$HOME/$f" "${files[@]}" || { detail=$f; echo "STOP: $f is held or not selected"; exit 1; }
done
{
    echo "$tree"
    for s in "${scripts[@]}"; do echo "run $s"; done
    for f in "${first[@]}"; do echo "first $f"; done
    for f in "${save[@]}"; do echo "save $f"; done
} > "$N/plan.txt"
cat "$N/selected.txt"
if [[ ${3:-} != go ]]; then
    step=preview
    : > "$scratch/diff.txt"
    if (( ${#files[@]} )); then
        chezmoi --source "$unpacked" diff --exclude=scripts "${files[@]}" > "$scratch/diff.txt"
    fi
    rm -f -- "$N/preview-plan.txt"
    mv -T "$scratch/diff.txt" "$N/diff.txt"
    mv -T "$N/now.txt" "$N/preview.txt"
    mv -T "$N/holds.txt" "$N/preview-holds.txt"
    mv -T "$N/selected.txt" "$N/list.txt"
    mv -T "$N/plan.txt" "$N/preview-plan.txt"
    wc -l "$N/diff.txt"
    exit 0
fi
step=compare-preview
detail=plan
cmp "$N/plan.txt" "$N/preview-plan.txt" || { echo "STOP: tree, scripts, backup paths or first files changed. Repeat the preview."; exit 1; }
detail=status
cmp "$N/now.txt" "$N/preview.txt"
detail=holds
cmp "$N/holds.txt" "$N/preview-holds.txt"
detail=selection
cmp "$N/selected.txt" "$N/list.txt"
detail=
(( ${#files[@]} + ${#scripts[@]} )) || { step=nothing-to-install; echo "nothing to install"; exit 0; }
step=verify
verifier=$HOME/.local/user_scripts/verify_dotfiles.sh
if [[ ! -f $verifier || ! -x $verifier ]]; then
    detail="verifier missing or not executable"
    echo "STOP: restore $verifier before installing." | tee "$N/verify.txt"
    exit 1
fi
step=workflows
if ! list=$(t3 workflow list) || [[ -z $list ]]; then
    detail="lookup failed"
    echo "STOP: check t3 workflow list before retrying."
    exit 1
fi
if blockers=$(grep -E "^\S+ +(running|paused|waiting|queued|pending|starting) +(${BLOCK:-land|review|change|vouch|merge-gate})( |$)" <<< "$list"); then
    detail=$(awk '{print $1, $2, $3}' <<< "$blockers")
    echo "$detail"
    echo "STOP: a landing or review is open"
    exit 1
fi
step=undo
bash "$(dirname "$0")/undo-point.sh" "$undo_name" "$S" "${files[@]}" "${save[@]}"
date -u +%FT%TZ > "$N/start.txt"
step=apply
installed=()
for f in "${first[@]}"; do
    later=()
    for path in "${scripts[@]}"; do later+=(--leave-pending "$path"); done
    for path in "${files[@]}"; do
        if [[ $path != "$HOME/$f" ]] && ! contains "$path" "${installed[@]}"; then later+=(--leave-pending "$path"); fi
    done
    while IFS= read -r line; do later+=(--leave-pending "$HOME/${line:3}"); done < "$N/dirs.txt"
    dotfiles-apply --contains "$sha" --expected-tree "$tree" "${args[@]}" "${later[@]}" "$HOME/$f" >> "$N/apply-first.txt" 2>&1 || { tail -20 "$N/apply-first.txt"; echo "Preview again with a fresh name before retrying."; exit 1; }
    installed+=("$HOME/$f")
done
dotfiles-apply --contains "$sha" --expected-tree "$tree" "${args[@]}" "${files[@]}" "${scripts[@]}" > "$N/apply.txt" 2>&1 || { tail -20 "$N/apply.txt"; echo "Preview again with a fresh name before retrying."; exit 1; }
echo "apply exit 0"
if printf '%s\n' "${files[@]}" | grep -E '/\.local/share/agent-harness/(workflow_clients|change|seats)/.*\.(ts|json)$' >/dev/null && ! printf '%s\n' "${files[@]}" | grep '/\.t3/workflows/' >/dev/null; then
    touch "$HOME/.t3/workflows/land.ts"
fi
step=verify
chezmoi --source "$S" status
if "$verifier" > "$N/verify.txt" 2>&1; then
    grep -Fxq '[verify_dotfiles] PASS' "$N/verify.txt" || { detail="missing verification result"; exit 1; }
    echo "verify PASS"
else
    verification_exit=$?
    tail -20 "$N/verify.txt"
    if [[ $verification_exit != 1 ]] || ! grep -Fq '[verify_dotfiles] FAIL: managed files differ' "$N/verify.txt" ||
       ! grep -Fq '[verify_dotfiles] FAILED:' "$N/verify.txt" || [[ $(wc -l < "$N/verify.txt") != 2 ]]; then
        detail="verifier failed"
        echo "STOP: verification failed. Check $N/verify.txt and the saved backup."
        exit "$verification_exit"
    fi
    chezmoi --source "$S" status --exclude=scripts > "$N/remaining.txt"
    [[ -s $N/remaining.txt ]] || exit 1
    while IFS= read -r line; do
        contains "$HOME/${line:3}" "${args[@]}" || exit 1
    done < "$N/remaining.txt"
    echo "Only explicitly pending paths differ" | tee -a "$N/verify.txt"
fi
date -u +%FT%TZ > "$N/end.txt"
