#!/bin/sh
# NAS Photos companion worker: runs the pinned dumbpipe binary for one signed release,
# records dumbpipe's exact PID and connect code for the starter, prints the QR code,
# and forwards stop signals cleanly.
set -eu

VER="${1:?version}"
TARGET="${2:?target}"
PID_FILE="${3:?pid file}"
EP_FILE="${4:?endpoint file}"

DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
BIN="$DIR/dumbpipe"
FIFO="/tmp/companion-tunnel-$$.fifo"
DP_PID=""

cleanup() {
  if [ -n "$DP_PID" ]; then
    kill -TERM "$DP_PID" 2>/dev/null || true
    wait "$DP_PID" 2>/dev/null || true
  fi
  rm -f "$FIFO" "$PID_FILE"
}
trap 'cleanup; exit 0' TERM INT
trap 'rm -f "$FIFO" "$PID_FILE"' EXIT

DP_SECRET="${IROH_SECRET:-}"
unset IROH_SECRET

DP_VER="$("$BIN" --version 2>/dev/null | head -n 1 || echo unknown)"
echo "NAS Photos companion v$VER ($DP_VER)"

rm -f "$FIFO" "$EP_FILE"
mkfifo "$FIFO"

IROH_SECRET="$DP_SECRET" "$BIN" listen-tcp --host "$TARGET" > "$FIFO" 2>&1 &
DP_SECRET=""
DP_PID=$!
printf '%s\n' "$DP_PID" > "$PID_FILE.part" && mv -f "$PID_FILE.part" "$PID_FILE"

shown=""
while IFS= read -r line; do
  printf '%s\n' "$line"
  case "$line" in
    *endpoint*)
      if [ -z "$shown" ]; then
        code="$(printf '%s\n' "$line" | grep -Eo 'endpoint[a-z2-7]{40,}' | head -n 1 || true)"
        if [ -n "$code" ]; then
          shown=1
          printf '%s\n' "$code" > "$EP_FILE.part" && mv -f "$EP_FILE.part" "$EP_FILE"
          if command -v qrencode >/dev/null 2>&1; then
            echo "Scan this with NAS Photos:"
            qrencode -t UTF8i -m 2 "$code" || true
          fi
        fi
      fi
      ;;
  esac
done < "$FIFO"

set +e
wait "$DP_PID"
rc=$?
DP_PID=""
exit "$rc"
