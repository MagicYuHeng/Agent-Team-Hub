#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-58767}"
URL="http://127.0.0.1:$PORT/manage"

if command -v open >/dev/null 2>&1; then
  open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$URL" >/dev/null 2>&1 &
else
  echo "Open $URL in your browser."
fi
