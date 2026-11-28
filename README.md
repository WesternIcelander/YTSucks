# YTSucks (single container)

Paste a YouTube link, get an MP4. The API, yt-dlp, ffmpeg and the bgutil PO
token provider all run in one Docker image, and the image keeps them up to date
itself. There's no sidecar, no compose stack and no host cron job.

## Run it (Ubuntu)

Install Docker if you don't have it (`curl -fsSL https://get.docker.com | sudo sh`),
then build and run:

```bash
docker build -t ytsucks .
docker run -d --name ytsucks --restart unless-stopped \
  -p 8080:8080 -v ytsucks-data:/data \
  -e API_TOKEN="$(openssl rand -hex 24)" -e TZ="$(timedatectl show -p Timezone --value)" \
  ytsucks
docker inspect ytsucks --format '{{range .Config.Env}}{{println .}}{{end}}' | grep API_TOKEN
```

Or copy `.env.example` to `.env`, edit it, and run `docker compose up -d --build`.

Open `http://server:8080` and paste the token under **Settings & status**.

## What's inside

```
tini
└─ uvicorn (FastAPI app)                    :8080
   ├─ bgutil PO token server on Deno        127.0.0.1:4416 (restarted if it dies)
   ├─ yt-dlp (one process per download)     uses Deno for JS challenges, ffmpeg to merge
   └─ updater.py (daily, and at startup)
```

All data (downloads, update state, optional `config/cookies.txt`) lives in the
`/data` volume.

## How updating works

The updater runs at startup, then daily at `UPDATE_HOUR`, or whenever you call
`POST /api/update`. Downloads wait while it runs.

| Component | How it's updated |
|---|---|
| yt-dlp (nightly or stable), yt-dlp-ejs | pip, inside the container |
| bgutil plugin | pip |
| bgutil provider server | downloads the GitHub release with the **same version as the plugin**, installs it with Deno, swaps it in and restarts it |
| Deno | `deno upgrade`. The provider restarts on the new binary. |
| ffmpeg | yt-dlp's static builds, with the checksum verified. Replaced once the installed build is older than `FFMPEG_MAX_AGE_DAYS`. |

After updating, a self-test checks three things: the plugin and provider
versions match, a real video downloads and merges, and the bgutil provider
actually loaded. If the test fails, **everything** rolls back to the previous
versions and the test runs again. If the old set fails too (usually YouTube
changed something), the newest versions stay, because fixes arrive there first.
The result is in `GET /api/status` and `/data/state/update.json`, with the full
log in `/data/state/update.log`.

### Limits of a self-updating image

- **The base OS and Python aren't updated in place.** To get those patches, run
  `docker build --pull -t ytsucks .` now and then, and recreate the container.
- **Runtime updates live in the container, not the image.** If you recreate the
  container, it starts from the versions baked into the image and catches up on
  its first update about 30 seconds later. A plain `docker restart` keeps them.

## API

Same as the multi-container version. Every endpoint except `/`, `/healthz` and
`/api/status` needs `Authorization: Bearer <token>` or `?token=<token>`.

Anywhere a `url` is accepted (query string or JSON body), you can pass the 11-character video ID as `vid` instead, for example `?vid=aqz-KE-bpKQ`. Responses include `video_id`. Their `id` field is the job ID.

- `GET /api/video?url=…&quality=720[&download=true][&stream=true]` returns the
  video's status. `download=true` starts or reuses a download. `stream=true`
  sends JSON Lines until it's `done` or `error`. Once it's done, `file_url`
  says where to get the MP4.
- `GET /api/jobs/{id}/file` serves the MP4, named after the video title.
- `POST /api/jobs` with `{"url", "quality"}` and `GET /api/jobs/{id}` manage jobs.
- `GET /download?url=…` waits for the download, then returns the MP4 directly
  (for iOS Shortcuts and simple scripts).
- `GET /api/status` shows versions, provider health and the last update.
- `POST /api/update` updates now.

```bash
curl -N -H "Authorization: Bearer $TOKEN" \
  "http://server:8080/api/video?vid=aqz-KE-bpKQ&quality=720&download=true&stream=true"
```

## Configuration

Settings are environment variables (see `.env.example`): `API_TOKEN`, `TZ`,
`UPDATE_HOUR`, `YTDLP_CHANNEL`, `RETENTION_HOURS`, `MAX_CONCURRENT`,
`DEFAULT_QUALITY`, `YTDLP_PROXY` and `FFMPEG_MAX_AGE_DAYS`.

On a VPS or other datacenter IP, YouTube often demands sign-in. Set
`YTDLP_PROXY`, or put a cookies file from a throwaway account in the volume:
`docker cp cookies.txt ytsucks:/data/config/cookies.txt && docker restart ytsucks`.
