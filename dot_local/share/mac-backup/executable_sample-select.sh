#!/bin/sh
# Pick the quarterly random sample (design r6 element 4; plan r3 T4).
#   sample-select.sh LISTING NFS_ROOT SNAPSHOT_EPOCH > selection.tsv
# LISTING is "rustic ls -l latest" output (paths relative to /, e.g. <root>/...).
# Picks files at random from every root in SAMPLE_ROOTS, up to SAMPLE_CAP_BYTES in
# total, always including one file under SAMPLE_REQUIRED, and keeps only files whose
# size on NFS equals the snapshot size and whose NFS mtime is not after the snapshot.
# Output lines: size<TAB>nfs_mtime<TAB>path. Exit 1 if fewer than SAMPLE_MIN_FILES.
set -eu
listing=$1; nfs=$2; snap_epoch=$3
roots=${SAMPLE_ROOTS:?set SAMPLE_ROOTS}
required=${SAMPLE_REQUIRED:?set SAMPLE_REQUIRED}
cap=${SAMPLE_CAP_BYTES:-314572800}
min=${SAMPLE_MIN_FILES:-20}
seed=${SAMPLE_SEED:-$(od -An -N4 -tu4 /dev/urandom | tr -d ' ')}

stat_sm() { stat -c '%s %Y' "$1" 2>/dev/null || stat -f '%z %m' "$1"; }

# Regular files only; skip names a restore glob could misread.
awk '/^-/ { s=$0; i=index(s, "\""); p=substr(s, i+1); sub(/"[ ]*$/, "", p)
            split(substr(s, 1, i-1), f, " "); print f[4] "\t" p }' "$listing" |
  grep -v '[][*?{}\\"]' > "$listing.files" || true

pick() { # $1 = root prefix, $2 = byte budget, $3 = max count
  # srand() needs a number: mawk (the kgate pod) ignores a text seed, so every root and every SAMPLE_SEED gave the same order.
  rseed=$(printf '%s%s' "$seed" "$1" | cksum | cut -d' ' -f1)
  awk -F'\t' -v r="$1/" -v seed="$rseed" 'BEGIN { srand(seed + 0) } index($2, r) == 1 { print rand() "\t" $0 }' "$listing.files" |
    sort -n | cut -f2- | while IFS="$(printf '\t')" read -r size path; do
      f="$nfs/$path"; [ -f "$f" ] || continue
      # shellcheck disable=SC2046
      set -- $(stat_sm "$f")
      [ "$1" = "$size" ] && [ "$2" -le "$snap_epoch" ] || continue
      printf '%s\t%s\t%s\n' "$size" "$2" "$path"
    done | awk -F'\t' -v b="$2" -v m="$3" '{ if (n >= m || t + $1 > b) next; t += $1; n++; print }'
}

nroots=$(echo "$roots" | wc -w | tr -d ' ')
share=$(( cap / (nroots + 1) ))
{ pick "$required" "$share" 1
  for r in $roots; do pick "$r" "$share" 50; done
} | awk -F'\t' '!seen[$3]++' > "$listing.sel"
n=$(wc -l < "$listing.sel" | tr -d ' ')
cat "$listing.sel"
for r in $roots; do
  grep -q "$(printf '\t')$r/" "$listing.sel" || echo "sample-select: no comparable file under $r" >&2
done
grep -q "$(printf '\t')$required/" "$listing.sel" || { echo "sample-select: no comparable file under $required" >&2; exit 1; }
[ "$n" -ge "$min" ] || { echo "sample-select: only $n comparable files (< $min)" >&2; exit 1; }
