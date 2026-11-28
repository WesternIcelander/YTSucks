# YTSucks

Paste a video link (YouTube, or any of the
[~1,800 sites yt-dlp has an extractor for](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)),
get an MP4. The API, yt-dlp, ffmpeg and the bgutil PO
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
Callers on your LAN can skip the token if you allow their IP range (see
[Access control](#access-control)).

### Running as a non-root user

Add `-u 1000:1000` (or `user: "1000:1000"` in `compose.yml`). Everything the
container writes, including its yt-dlp config and caches, lives in `/data`, so
that's the only thing the user needs to be able to write. A new named volume
works as is. For a bind mount (`-v /srv/ytsucks:/data`), make the directory
owned by that user. A volume that an earlier run created as root has to be
handed over once:

```bash
docker run --rm -v ytsucks-data:/data busybox chown -R 1000:1000 /data
```

If `/data` isn't writable, the container exits with a message that says so.

## What's inside

```
tini
└─ uvicorn (FastAPI app)                    :8080
   ├─ runtime.py     one bgutil PO token server (on Deno) per live toolchain,
   │                 on 127.0.0.1:4416+, restarted if it dies
   ├─ yt-dlp         one process per download/lookup, on the active toolchain
   ├─ toolchain.py   builds and tests new toolchains (daily, and at startup)
   └─ cookies.py     gives each yt-dlp run a private copy of cookies.txt
```

All data (downloads, updated toolchains, update state, optional
`config/cookies.txt`) lives in the `/data` volume.

## How updating works (without downtime)

All the tools yt-dlp uses make up a **toolchain**. It's a directory that never
changes once it's built:
- a venv with yt-dlp (nightly or stable), yt-dlp-ejs and the bgutil plugin;
- the bgutil PO token server from the GitHub release with the **same version
  as the plugin**, with its dependencies installed by Deno;
- a Deno binary, downloaded and checked against its checksum;
- ffmpeg/ffprobe from yt-dlp's static builds, checked against their checksum,
  and replaced once the current build is older than `FFMPEG_MAX_AGE_DAYS`.

The image includes one toolchain. An update runs at startup, daily at
`UPDATE_HOUR`, or when you call `POST /api/update`. Each update works like this:

1. **Stage.** Build a new toolchain in `/data/tools` from the newest versions,
   alongside the active one. Components that haven't changed are shared, not
   copied. If nothing changed, the new toolchain is discarded.
2. **Test.** Start a second PO token server for it on another port, then run
   a real download through it. The test checks that the plugin and server
   versions match, that the video downloads and merges, and that the provider
   was actually used.
3. **Swap.** If the test passes, the new toolchain becomes active. Downloads,
   info lookups and searches that start after that use it right away. Anything
   still running on the old toolchain finishes there, and the old toolchain's
   server stops when the last of those finishes.

A toolchain that fails the test is never used, unless the active one fails the
same test too. That usually means YouTube changed something, so the newest
toolchain is used, because fixes arrive there first.

Nothing waits during an update. The only interruption left is restarting the
container itself, which takes a few seconds. The active toolchain is stored on
`/data`, so a restart or a recreated container picks up where it left off.

`GET /api/status` shows the active toolchain, the running providers and the
last result (`updated`, `up_to_date`, `rejected` or `failing`).
`GET /api/status/update-log` has the full log of the last update.

### Limits

- **The base OS and Python of the image aren't updated in place.** To get those
  patches, run `docker build --pull -t ytsucks .` now and then, and recreate the
  container. If the Python version changes, older toolchains on `/data` stop
  being used, and the new image's own toolchain takes over.

## Access control

Put an access list in the volume at `/data/config/access.txt` (or point
`ACCESS_FILE` somewhere else). Each line has one entry, and `#` starts a comment:

```
token  3f9c0d5e…          # TogetherTunes
token  a71b22c9…          # iPhone shortcut
allow  192.168.1.0/24     # home LAN: no token needed
allow  2001:db8:1234::/48
proxy  172.18.0.2         # reverse proxy whose X-Forwarded-For is trusted
```

- **`allow <ip or CIDR>`**: callers in these ranges don't need a token.
- **`token <value>`**: anyone else must send one of these tokens, as
  `Authorization: Bearer <token>` or `?token=<token>`. `API_TOKEN`, if set,
  counts as one more token.
- **`proxy <ip or CIDR>`**: `X-Forwarded-For` is only read when the
  connection comes from one of these. The caller is the rightmost address in
  it that isn't itself a listed proxy. Anything a client wrote into the header
  is further left and ignored, so the header can't be used to fake an allowed IP.
- **`proxy *`** trusts `X-Forwarded-For` from **any** peer, and the caller is
  its rightmost entry. Use this only when nothing but your reverse proxy can
  reach the port, for example when it's published as
  `-p 127.0.0.1:8080:8080` with Caddy or nginx on the same host. If the port is
  reachable from elsewhere, anyone could claim an allowed IP.

Changes take effect immediately, with no restart needed. If no tokens and no
ranges are configured at all, the API is open. If the file exists but can't be
read, only `API_TOKEN` is accepted until it's fixed. `/`, `/healthz` and
`/api/status` never need a token. Token values are never logged.

**Which IP does the app see?** On Linux, Docker usually keeps the client's real
address for published ports. Connections handled by Docker's userland proxy
(for example from the host itself, or over IPv6 on some setups) appear to come
from the bridge gateway, such as `172.17.0.1`. With Docker Desktop (Mac or
Windows), every connection appears to come from `192.168.65.1`. **Don't
`allow` a gateway address**, because that can let everyone in. To see what the
app sees, check the client address in the container log
(`docker logs ytsucks | grep 'GET /'`). If you need the real addresses, use
`network_mode: host` or a reverse proxy listed as `proxy`.

## Cookies

If `/data/config/cookies.txt` exists, every yt-dlp run gets a **private copy**
of it. When a run finishes, only that run's changes (cookies it added, changed
or removed) are merged back into the master file, which is replaced
atomically. The lock only covers copying and merging, so yt-dlp runs still
happen in parallel. Changes from concurrent runs are all kept; when two runs
change the same cookie, the later merge wins. If a run leaves a malformed file,
or the master is read-only, the master isn't touched. Cookie values are never
logged.

## API

Every endpoint except `/`, `/healthz` and `/api/status` needs
`Authorization: Bearer <token>` or `?token=<token>`, unless the caller's IP is
in an `allow` range (see [Access control](#access-control)).

`url` can be a link to any site yt-dlp has a dedicated extractor for. yt-dlp's
generic extractor, which scrapes arbitrary web pages for media, is disabled:
other links (including direct links to media files) are refused right away
with `error_type` `unsupported` (HTTP 422), without fetching anything. For YouTube, you can pass the
11-character video ID as `vid` instead, for example `?vid=aqz-KE-bpKQ`.

### Which video a link is

Every download and info response says which video it's about:

| field | example | |
|---|---|---|
| `extractor` | `"Youtube"`, `"Vimeo"`, `"TikTok"` | the yt-dlp extractor (site) |
| `video_id` | `"aqz-KE-bpKQ"` | that site's ID for the video |
| `canonical_url` | `"https://www.youtube.com/watch?v=aqz-KE-bpKQ"` | the video's clean link |

Downloads are cached per extractor + video ID, so different links to the same
video (`youtu.be/…`, `youtube.com/watch?v=…&t=30`, `x.com/…/status/…` and
`twitter.com/…/status/…`, `player.vimeo.com/video/…` and `vimeo.com/…`) share
one download. YTSucks reads the ID from the link itself where it can, without
any network access. Some links don't contain one: short links such as
`vm.tiktok.com/…` and sites that use names (SoundCloud). For those the fields can be `null` until the video
has been fetched once (by a download or `/api/info`); after that the link is
remembered. `canonical_url` for sites other than YouTube is likewise only known
once fetched.

Links that point at a private, loopback or link-local address are refused,
because a few extractors accept any host (self-hosted PeerTube, for example)
and would fetch them from inside your network.
Set `ALLOW_PRIVATE_URLS=1` to allow them. (Only the link itself is checked, not
where the site redirects.) A link that is only a playlist or channel gives
its first video.

### Downloads

- `GET /api/video?vid=…&quality=720[&download=true][&stream=true]` returns the
  video's status. `download=true` starts or reuses a download. `stream=true`
  sends JSON Lines until it's `done` or `error`. Once it's done, `file_url`
  says where to get the file. Their `id` field is the job ID.
- `GET /api/jobs/{id}/file` serves the file, named after the video title. It
  is an MP4, except for audio-only sources (SoundCloud and the like), which
  keep their audio format (`.mp3`, `.m4a`, `.opus`…).
- `POST /api/jobs` with `{"vid"|"url", "quality", "preferav1"}` and `GET /api/jobs/{id}`
  manage jobs.
- `GET /download?vid=…` waits for the download, then returns the MP4 directly
  (for iOS Shortcuts and simple scripts).

`quality` can be `360`, `720`, `1080` (default), `1440`, `2160` or `best`.
H.264/AAC is preferred. Failed jobs include an `error_type` (see below).

YouTube only has H.264 up to 1080p, so above that you get VP9 (in an MP4).
`preferav1=1` (on every download endpoint) prefers AV1 instead, falling
back to VP9 when a video has no AV1 stream, at any quality. AV1 files are
much smaller (about half the size of VP9 at 4K), but older devices, and Apple
devices before M3/A17 Pro, may not play them smoothly. Nothing is ever
re-encoded. With and without the flag are cached as separate files.

```bash
curl -N -H "Authorization: Bearer $TOKEN" \
  "http://server:8080/api/video?vid=aqz-KE-bpKQ&quality=720&download=true&stream=true"
```

### Info: `GET /api/info?vid=…[&stream=true]`

Returns metadata without downloading anything (`yt-dlp -J`), for any
supported site. Fields a site doesn't provide are `null`.

```json
{"id": "aqz-KE-bpKQ", "extractor": "Youtube", "video_id": "aqz-KE-bpKQ",
 "canonical_url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
 "title": "Big Buck Bunny 60fps 4K - Official Blender Foundation Short Film",
 "channel": "Blender",
 "channel_id": "UCSMOQeBJ2RAnuFungnQOxLg", "uploader": "Blender", "duration": 635,
 "live_status": "not_live", "thumbnail": "https://i.ytimg.com/vi/…",
 "description": "…", "upload_date": "20141110", "width": 3840, "height": 2160,
 "view_count": 23600443, "age_limit": 0, "availability": "public",
 "track": null, "artist": null, "artists": null, "album": null, "release_year": null,
 "series": null, "season_number": null, "episode_number": null,
 "webpage_url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ", "cached": false}
```

`webpage_url` is the same as `canonical_url` and stays for older clients.

`track`, `artist`, `artists` (a list), `album` and `release_year` are filled in
for music uploads (YouTube Music and auto-generated "Topic" channels), and
`null` otherwise. Likewise `series`, `season_number` and `episode_number` are
set only for videos YouTube lists as episodes of a show.

`live_status` is `not_live`, `is_live`, `is_upcoming`, `was_live` or
`post_live`. Upcoming streams and premieres still return their metadata.
Results are cached for `LOOKUP_CACHE_SECONDS` (default 300).

### Search: `GET /api/search?q=…[&n=10][&exclude_live=true][&stream=true]`

Searches YouTube. `n` can be 1 to 50. `exclude_live=true` leaves out `is_live` and `is_upcoming`
results.

```json
{"query": "big buck bunny", "cached": false, "results": [
  {"id": "aqz-KE-bpKQ", "extractor": "Youtube", "video_id": "aqz-KE-bpKQ",
   "canonical_url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
   "title": "Big Buck Bunny 60fps 4K - Official Blender Foundation Short Film",
   "channel": "Blender", "uploader": "Blender", "duration": 635, "live_status": "not_live",
   "thumbnail": "https://i.ytimg.com/vi/…",
   "thumbnails": [{"url": "https://i.ytimg.com/vi/…", "width": 360, "height": 202}, …],
   "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ"}]}
```

`thumbnail` is the largest one. `thumbnails` lists every size yt-dlp reported.

`live_status` is `null` when YouTube doesn't report it for a result.

### Streaming and errors (info and search)

With `stream=true`, the response is JSON Lines. First come yt-dlp's progress
messages, each as `{"type": "stage", "message": "[youtube] …: Downloading webpage"}`.
`{"type": "keepalive"}` lines are sent every 15 s while nothing else happens.
The last line is either `{"type": "result", "cached": …, …the same fields as
above}` or `{"type": "error", "error_type": …, "error": …}`.

Without `stream`, an error comes back as `{"error_type": …, "error": …}` with
this HTTP status:

| `error_type` | HTTP | Meaning |
|---|---|---|
| `unsupported` | 422 | no yt-dlp extractor for this site (the generic one is disabled) |
| `unavailable` | 404 | removed, nonexistent, blocked, members-only, DRM-protected |
| `private` | 404 | private video |
| `age_restricted` | 403 | needs an age-verified account (cookies) |
| `sign_in_required` | 403 | "confirm you're not a bot", or the site needs a login (use cookies or a proxy) |
| `network` | 502 | network trouble, or a timeout after `LOOKUP_TIMEOUT` seconds |
| `other` | 502 | anything else (the `error` text explains it) |

The error type is worked out from yt-dlp's error message, which YouTube
occasionally rewords.

Info and search run up to `LOOKUP_CONCURRENCY` (default 4) at a time, separate
from downloads (`MAX_CONCURRENT`), so they never wait behind a long download.

### Admin

- `GET /api/status` (no token needed) shows the active toolchain versions,
  the running providers, whether an update is running, and the last result.
- `GET /api/status/update-log` shows the full log of the last update.
- `POST /api/update` runs an update now.

## Configuration

Settings are environment variables (see `.env.example`): `API_TOKEN`, `ACCESS_FILE`, `TZ`,
`UPDATE_HOUR`, `YTDLP_CHANNEL`, `RETENTION_HOURS`, `MAX_CONCURRENT`,
`DEFAULT_QUALITY`, `YTDLP_PROXY`, `FFMPEG_MAX_AGE_DAYS`, `LOOKUP_CONCURRENCY`,
`LOOKUP_CACHE_SECONDS`, `LOOKUP_TIMEOUT` and `ALLOW_PRIVATE_URLS`.

On a VPS or other datacenter IP, YouTube often demands sign-in. Set
`YTDLP_PROXY`, or put a cookies file from a throwaway account in the volume:
`docker cp cookies.txt ytsucks:/data/config/cookies.txt`. It's picked up on the next
yt-dlp run, with no restart needed.
