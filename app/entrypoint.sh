#!/usr/bin/env bash
# Writes the shared yt-dlp config (used by downloads and the self-test), then
# starts the API. The API starts and supervises the PO token provider.
set -euo pipefail

mkdir -p "$DATA_DIR/downloads" "$DATA_DIR/state" "$DATA_DIR/config"

conf=/etc/yt-dlp.conf
{
  echo '--extractor-args "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416"'
  echo "--no-mtime"
  echo "--retries 5"
  echo "--fragment-retries 10"
  if [ -f "$DATA_DIR/config/cookies.txt" ]; then
    echo "--cookies $DATA_DIR/config/cookies.txt"
  fi
  if [ -n "${YTDLP_PROXY:-}" ]; then
    echo "--proxy \"${YTDLP_PROXY}\""
  fi
} > "$conf"

echo "[entrypoint] yt-dlp config:"
sed 's/--proxy .*/--proxy <redacted>/' "$conf"

exec uvicorn app:app --host 0.0.0.0 --port 8080 --proxy-headers --forwarded-allow-ips='*'
