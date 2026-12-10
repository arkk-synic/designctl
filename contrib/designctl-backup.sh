#!/usr/bin/env bash
# Scheduled backup for a designctl store: consistent backup + verify + retention (+ optional mirror).
# Env: DESIGNCTL_STORE, DESIGNCTL_BACKUP_ROOT, DESIGNCTL_BACKUP_KEEP, DESIGNCTL_BACKUP_MIRROR
set -euo pipefail
REPO=${DESIGNCTL_REPO:-/mnt/ROCKY9DVD/projects/designctl}
STORE=${DESIGNCTL_STORE:-/mnt/ROCKY9DVD/design-store}
ROOT=${DESIGNCTL_BACKUP_ROOT:-/mnt/ROCKY9DVD/design-store-backups}
KEEP=${DESIGNCTL_BACKUP_KEEP:-48}
MIRROR=${DESIGNCTL_BACKUP_MIRROR:-}
ts=$(date +%Y%m%d-%H%M%S)
dest="$ROOT/$ts"
mkdir -p "$ROOT"
if [ -e "$dest/design.db" ]; then echo "backup already exists: $dest" >&2; exit 1; fi
export DESIGNCTL_STORE="$STORE" DESIGNCTL_TOKEN=backup
python3 "$REPO/bin/designctl" backup --to "$dest" > "$ROOT/.last-backup.json"
# keep the newest KEEP snapshots, drop older ones
mapfile -t all < <(find "$ROOT" -maxdepth 1 -mindepth 1 -type d -name '20*' -printf '%f\n' | sort)
if [ "${#all[@]}" -gt "$KEEP" ]; then
  for old in "${all[@]:0:${#all[@]}-KEEP}"; do rm -rf "$ROOT/$old"; done
fi
if [ -n "$MIRROR" ] && [ -d "$MIRROR" ]; then
  mkdir -p "$MIRROR"
  cp -a "$dest" "$MIRROR/"
  mapfile -t mall < <(find "$MIRROR" -maxdepth 1 -mindepth 1 -type d -name '20*' -printf '%f\n' | sort)
  if [ "${#mall[@]}" -gt "$KEEP" ]; then
    for old in "${mall[@]:0:${#mall[@]}-KEEP}"; do rm -rf "$MIRROR/$old"; done
  fi
fi
echo "designctl backup ok: $dest"
