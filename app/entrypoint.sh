#!/usr/bin/env bash
# Writes the shared yt-dlp config (used by downloads and the self-test), then
# starts the API. The API runs the PO token provider(s) itself.
set -euo pipefail

# Works as root or as any other user (docker run -u 1000:1000): everything
# that gets written lives under $DATA_DIR, which must be writable by that user.
if ! { mkdir -p "$DATA_DIR" && [ -w "$DATA_DIR" ]; }; then
  echo "[entrypoint] $DATA_DIR is not writable by uid $(id -u). If the volume was" \
       "created by an earlier run as another user, fix its ownership, e.g.:" \
       "docker run --rm -v <volume>:/data busybox chown -R $(id -u):$(id -g) /data" >&2
  exit 1
fi
mkdir -p "$DATA_DIR/downloads" "$DATA_DIR/state" "$DATA_DIR/config" "$DATA_DIR/tmp" \
         "$DATA_DIR/cache"
# A uid with no passwd entry gets HOME=/, which isn't writable. Point caches
# (yt-dlp's, and Deno's for the JS challenge solver) at the volume instead.
[ -w "${HOME:-/}" ] || export HOME="$DATA_DIR/tmp"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$DATA_DIR/cache}"
rm -rf "$DATA_DIR/tmp/cookies"  # private cookie copies left by a crash

# Passed to every yt-dlp call with --config-locations (see toolchain.py).
conf="$DATA_DIR/state/yt-dlp.conf"
export YTDLP_CONFIG="$conf"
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
