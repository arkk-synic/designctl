#!/usr/bin/env bash
# End-to-end demo with an isolated store and a random port.
# Requires: python3, curl, jq (optional).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
PORT="${DESIGNCTL_PORT:-3901}"
export DESIGNCTL_STORE="$TMP/store"
export DESIGNCTL_TOKEN="demo-token"
export DESIGNCTL_PORT="$PORT"
export DESIGNCTL_URL="http://127.0.0.1:$PORT"
TOKEN="$DESIGNCTL_TOKEN"
CLI="$ROOT/bin/designctl"

python3 "$ROOT/designctl.py" >/dev/null 2>&1 &
SERVER=$!
trap 'kill $SERVER 2>/dev/null || true; rm -rf "$TMP"' EXIT
for _ in $(seq 1 50); do curl -s "$DESIGNCTL_URL/health" >/dev/null && break; sleep 0.1; done

echo "== create project/block"
$CLI init chip
$CLI block chip amp

echo "== agent A checks out and checks in rev1"
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 --create >/dev/null
mkdir -p "$DESIGNCTL_STORE/workspaces/T1/amp"
printf 'v1\n' > "$DESIGNCTL_STORE/workspaces/T1/amp/netlist.scs"
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m "v1"

echo "== agent B is rejected while A holds the lease"
$CLI checkout chip amp/netlist.scs --actor A --ticket T1 >/dev/null
$CLI checkout chip amp/netlist.scs --actor B --ticket T2 || true

echo "== stale base is rejected, then rev2 is accepted"
printf 'v2\n' >> "$DESIGNCTL_STORE/workspaces/T1/amp/netlist.scs"
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 0 -m stale || true
$CLI checkin chip amp/netlist.scs --actor A --ticket T1 --base 1 -m "v2"

echo "== snapshot + verified restore"
$CLI snapshot chip exp1 --actor A
$CLI restore chip exp1

echo "== evidence + human signoff"
$CLI evidence chip --ticket T1 --kind sim --payload '{"gain_db": 60.2}'
$CLI signoff chip exp1 --actor human --decision approved -m "reviewed"
echo "review: http://127.0.0.1:$PORT/review?project=chip"
echo "done"
