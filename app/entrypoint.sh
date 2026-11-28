#!/usr/bin/env bash
# Writes the shared yt-dlp config (used by downloads and the self-test), then
# starts the API. The API runs the PO token provider(s) itself.
set -euo pipefail

mkdir -p "$DATA_DIR/downloads" "$DATA_DIR/state" "$DATA_DIR/config" "$DATA_DIR/tmp"
rm -rf "$DATA_DIR/tmp/cookies"  # private cookie copies left by a crash

conf=/etc/yt-dlp.conf
{
  # The PO token provider port and the (private, per-run) cookie file are
  # passed on each yt-dlp command line by the app, not set here.
  echo "--no-mtime"
  echo "--retries 5"
  echo "--fragment-retries 10"
  if [ -n "${YTDLP_PROXY:-}" ]; then
    echo "--proxy \"${YTDLP_PROXY}\""
  fi
} > "$conf"

echo "[entrypoint] yt-dlp config:"
sed 's/--proxy .*/--proxy <redacted>/' "$conf"

# No --proxy-headers: X-Forwarded-For is only trusted from proxies listed
# in the access file (see access.py), so clients can't spoof their IP.
exec uvicorn app:app --host 0.0.0.0 --port 8080 --no-proxy-headers
