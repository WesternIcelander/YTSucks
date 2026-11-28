"""YTSucks: paste a video link (YouTube or any site yt-dlp supports), get an MP4."""

import asyncio
import datetime as dt
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from urllib.parse import quote, urlsplit
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

import access as access_list
from cookies import CookieJar
from runtime import Runtime

log = logging.getLogger("uvicorn.error")

DATA = Path(os.environ.get("DATA_DIR", "/data"))
DOWNLOAD_DIR = DATA / "downloads"
STATE_DIR = DATA / "state"
RETENTION_HOURS = float(os.environ.get("RETENTION_HOURS", "24"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))
LOOKUP_CONCURRENCY = int(os.environ.get("LOOKUP_CONCURRENCY", "4"))
LOOKUP_CACHE_SECONDS = float(os.environ.get("LOOKUP_CACHE_SECONDS", "300"))
LOOKUP_TIMEOUT = float(os.environ.get("LOOKUP_TIMEOUT", "90"))
UPDATE_HOUR = int(os.environ.get("UPDATE_HOUR", "4"))
DEFAULT_QUALITY = os.environ.get("DEFAULT_QUALITY", "1080")
QUALITIES = {"360", "720", "1080", "1440", "2160", "best"}
YOUTUBE_RE = re.compile(
    r"^https?://([a-z0-9-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/", re.I
)
VIDEO_ID_FULL_RE = re.compile(r"[A-Za-z0-9_-]{11}")
VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/|/live/|/v/)([A-Za-z0-9_-]{11})")
# Off by default. Defence in depth: the generic extractor is disabled, but
# some extractors accept any host (e.g. self-hosted PeerTube instances), so
# without this check an API caller could make the server probe your LAN.
ALLOW_PRIVATE_URLS = os.environ.get("ALLOW_PRIVATE_URLS", "").lower() in ("1", "true", "yes")
ACTIVE = ("queued", "downloading", "processing")
HERE = Path(__file__).parent

app = FastAPI(title="YTSucks")


class Unsupported(Exception):
    """A link no dedicated yt-dlp extractor handles."""


@app.exception_handler(Unsupported)
async def unsupported_handler(request, exc: Unsupported):
    return JSONResponse({"error_type": "unsupported", "error": str(exc)}, status_code=422)


@dataclass
class Job:
    url: str
    quality: str
    key: str
    stem: str                       # file name (without extension) in DOWNLOAD_DIR
    preferav1: bool = False
    extractor: str | None = None    # yt-dlp extractor, e.g. "Youtube", "Vimeo"
    video_id: str | None = None     # that site's ID for the video
    canonical_url: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "queued"  # queued | downloading | processing | done | error
    progress: float = 0.0
    title: str | None = None
    file: Path | None = None
    error: str | None = None
    error_type: str | None = None
    created: float = field(default_factory=time.time)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def public(self) -> dict:
        return {
            "id": self.id,
            "extractor": self.extractor,
            "video_id": self.video_id,
            "canonical_url": self.canonical_url,
            "url": self.url,
            "quality": self.quality,
            "preferav1": self.preferav1,
            "status": self.status,
            "progress": round(self.progress, 1),
            "title": self.title,
            "error": self.error,
            "error_type": self.error_type,
            "file_url": f"/api/jobs/{self.id}/file" if self.status == "done" else None,
        }


jobs: dict[str, Job] = {}
latest_by_key: dict[str, str] = {}  # Target.key -> most recent job id
slots: asyncio.Semaphore          # downloads
lookup_slots: asyncio.Semaphore   # info + search, so they never wait behind downloads
runtime: Runtime
access: access_list.AccessList
background: set[asyncio.Task] = set()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)


# --------------------------------------------------------------------- auth


def check_auth(request: Request) -> None:
    """Allowed IP ranges need no token; everyone else needs a valid one.
    See access.py and /data/config/access.txt."""
    ip = access.client_ip(request.client.host if request.client else None,
                          request.headers.get("x-forwarded-for"))
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    token = token or request.query_params.get("token", "")
    if not access.allows(ip, token):
        raise HTTPException(401, "Missing or wrong token")


# ------------------------------------------------------------ identifying


@dataclass
class Identity:
    extractor: str | None
    video_id: str | None
    canonical_url: str | None = None

    @property
    def base(self) -> str | None:
        """Cache key for the video itself, or None if it isn't known yet."""
        return f"{self.extractor}:{self.video_id}" if self.extractor and self.video_id else None


# Learned from real extractions (downloads and /api/info): what a URL turned
# out to be, and each video's canonical link. Lets short links and links
# without an ID in them (resolved over the network once) match later.
known_urls: dict[str, Identity] = {}
known_videos: dict[str, Identity] = {}   # Identity.base -> full identity
_offline: dict[str, Identity] = {}       # identify.py results


def learn(url: str, d: dict) -> Identity | None:
    """Record what yt-dlp reported for `url` (an -J result or META line)."""
    if not d.get("extractor_key") or not d.get("id"):
        return None
    ident = Identity(d["extractor_key"], str(d["id"]), d.get("webpage_url") or None)
    known_videos[ident.base] = ident
    known_urls[url] = ident
    if len(known_urls) > 20000:
        known_urls.clear()
    return ident


async def identify(url: str) -> Identity:
    """Extractor and video ID of a URL, without network access when possible."""
    if YOUTUBE_RE.match(url) and (m := VIDEO_ID_RE.search(url)):
        return Identity("Youtube", m.group(1), f"https://www.youtube.com/watch?v={m.group(1)}")
    if url in known_urls:
        return known_urls[url]
    if url not in _offline:
        try:
            r = (await runtime.identify([url]))[0]
            ident = Identity(r.get("extractor"), r.get("id"))
        except Exception as e:  # noqa: BLE001
            log.warning("identify %s: %s", url, e)
            ident = Identity(None, None)
        if len(_offline) > 20000:
            _offline.clear()
        _offline[url] = ident
    ident = _offline[url]
    known = known_videos.get(ident.base or "")
    return known or ident


def require_supported(url: str, ident: "Identity") -> None:
    """Only links a site-specific extractor handles; no generic page scraping."""
    if ident.extractor == "Generic":
        raise Unsupported(f"Unsupported URL: {url} (no yt-dlp extractor for this site; "
                          "see https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md)")


async def check_destination(url: str) -> None:
    """Refuse URLs pointing at loopback, private or link-local addresses."""
    try:
        parts = urlsplit(url)
    except ValueError:
        raise HTTPException(400, "Not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(400, "Only http(s) links are supported")
    if ALLOW_PRIVATE_URLS:
        return
    host = parts.hostname
    try:
        addrs = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        except OSError:
            return  # doesn't resolve: yt-dlp will fail on its own
        addrs = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    for a in addrs:
        if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
            a = a.ipv4_mapped
        if not a.is_global:
            raise HTTPException(400, "Links to private or local addresses are not allowed "
                                     "(set ALLOW_PRIVATE_URLS=1 to permit them)")


def resolve_url(url: str | None, vid: str | None) -> str:
    """`vid` is a YouTube video ID shorthand; `url` is any link yt-dlp supports."""
    if url and vid:
        raise HTTPException(400, "Pass either url or vid, not both")
    if vid:
        if not VIDEO_ID_FULL_RE.fullmatch(vid.strip()):
            raise HTTPException(400, "vid must be an 11-character YouTube video ID")
        return f"https://www.youtube.com/watch?v={vid.strip()}"
    if url and url.strip():
        return url.strip()
    raise HTTPException(400, "Pass url or vid")


@dataclass
class Target:
    url: str
    quality: str
    preferav1: bool
    ident: Identity

    @property
    def key(self) -> str:
        base = self.ident.base or f"url:{self.url}"
        return f"{base}|{self.quality}{'|av1' if self.preferav1 else ''}"

    @property
    def stem(self) -> str:
        """A safe, stable file name for this key."""
        if self.ident.base:
            name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{self.ident.extractor}-{self.ident.video_id}")
        else:
            name = "url-" + hashlib.sha256(self.url.encode()).hexdigest()[:20]
        if len(name) > 100:
            name = name[:60] + "-" + hashlib.sha256(name.encode()).hexdigest()[:16]
        return f"{name}_{self.quality}{'_av1' if self.preferav1 else ''}"


async def target(url: str, quality: str | None, preferav1: bool = False) -> Target:
    """Validate a request and work out which video it's for."""
    quality = (quality or DEFAULT_QUALITY).lower().removesuffix("p")
    if quality not in QUALITIES:
        raise HTTPException(400, f"quality must be one of {sorted(QUALITIES)}")
    await check_destination(url)
    ident = await identify(url)
    require_supported(url, ident)
    return Target(url, quality, preferav1, ident)


# ----------------------------------------------------------------- download


def safe_filename(title: str | None, fallback: str, ext: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title or fallback).strip(" .")
    return (name[:150] or fallback) + ext


# Keep audio-only results (e.g. SoundCloud) in a fitting audio container;
# everything else goes into MP4.
REMUX_RULES = "mp3>mp3/m4a>m4a/aac>m4a/opus>opus/ogg>ogg/flac>flac/wav>wav/mp4"


# The slim base image has no /etc/mime.types, so don't rely on mimetypes alone.
MEDIA_TYPES = {".mp4": "video/mp4", ".m4a": "audio/mp4", ".mp3": "audio/mpeg",
               ".opus": "audio/ogg", ".ogg": "audio/ogg", ".flac": "audio/flac",
               ".wav": "audio/wav", ".webm": "video/webm", ".mkv": "video/x-matroska"}


def download_args(job: Job) -> list[str]:
    q = job.quality
    # Never re-encoded: the chosen streams are only remuxed into MP4. Default
    # prefers H.264 (plays everywhere; YouTube has it up to 1080p). preferav1
    # prefers AV1, then VP9, which is about half the size at 4K but needs a
    # newer decoder.
    vcodec = "av01" if job.preferav1 else "h264"
    sort = f"res,vcodec:{vcodec},acodec:m4a" if q == "best" else \
        f"res:{q},vcodec:{vcodec},acodec:m4a"
    return [
        "--no-playlist",
        "--playlist-items", "1",   # a link that is only a playlist: first video
        "--newline",
        "--progress",
        "--no-simulate",
        "-f", "bv*+ba/b",
        "-S", sort,
        "--merge-output-format", "mp4",
        "--remux-video", REMUX_RULES,
        "-o", str(DOWNLOAD_DIR / f"{job.stem}.%(ext)s"),
        "--progress-template",
        "download:PROG %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s",
        "--print", "video:META %(.{extractor_key,id,webpage_url,title})j",
        "--print", "after_move:FILE %(filepath)s",
        "--",
        job.url,
    ]


def _num(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def adopt_meta(job: Job, d: dict) -> None:
    """yt-dlp told us what the video really is: fill in the job and index it
    under its real key too, so other links to the same video find it."""
    job.title = d.get("title") or job.title
    ident = learn(job.url, d)
    if not ident:
        return
    job.extractor, job.video_id = ident.extractor, ident.video_id
    job.canonical_url = ident.canonical_url or job.canonical_url
    real = Target(job.url, job.quality, job.preferav1, ident).key
    if real != job.key and latest_by_key.get(real) not in jobs:
        latest_by_key[real] = job.id


async def run_job(job: Job) -> None:
    tail: list[str] = []
    try:
        async with slots, runtime.ytdlp(*download_args(job)) as proc:
            job.status = "downloading"
            phase, last_bytes = 0, 0.0
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if line.startswith("PROG "):
                    parts = line.split()[1:]
                    got = _num(parts[0]) if parts else None
                    total = next((v for v in map(_num, parts[1:]) if v), None)
                    if got is None:
                        continue
                    if got < last_bytes:  # a new stream (audio after video) started
                        phase += 1
                    last_bytes = got
                    pct = min(got / total * 100, 100) if total else 0
                    # Video + audio are two downloads; show them as one bar.
                    job.progress = min((min(phase, 1) * 100 + pct) / 2, 99)
                    if phase >= 1 and pct >= 100:
                        job.status = "processing"
                elif line.startswith("META "):
                    try:
                        adopt_meta(job, json.loads(line[5:]))
                    except ValueError:
                        pass
                elif line.startswith("FILE "):
                    job.file = Path(line[5:])
                    job.status = "processing"
                else:
                    tail = (tail + [line])[-15:]
            rc = await proc.wait()

        if rc == 0 and job.file and job.file.exists():
            job.status, job.progress = "done", 100
            # Remember what this file is so it survives restarts, under the
            # name it was started with and under its real extractor + ID.
            meta = json.dumps({
                "file": job.file.name, "title": job.title, "extractor": job.extractor,
                "video_id": job.video_id, "canonical_url": job.canonical_url})
            stems = {job.stem}
            if job.extractor and job.video_id:
                stems.add(Target(job.url, job.quality, job.preferav1,
                                 Identity(job.extractor, job.video_id)).stem)
            for stem in stems:
                (DOWNLOAD_DIR / f"{stem}.json").write_text(meta)
        else:
            errors = [l for l in tail if "ERROR" in l] or tail[-3:] or [f"yt-dlp exited {rc}"]
            raise YtdlpError("\n".join(errors))
    except Exception as e:  # noqa: BLE001
        job.status, job.error = "error", str(e)
        job.error_type = classify_error(str(e))
        log.warning("job %s failed: %s", job.id, e)
    finally:
        job.done.set()


def find_job(t: Target) -> Job | None:
    """The usable job for this video+quality: in progress, finished with the file
    still on disk, or the last failure. Also adopts finished files left over from
    before a restart."""
    job = jobs.get(latest_by_key.get(t.key, ""))
    if job and (job.status != "done" or (job.file and job.file.exists())):
        return job
    sidecar = DOWNLOAD_DIR / f"{t.stem}.json"
    try:
        meta = json.loads(sidecar.read_text())
        on_disk = DOWNLOAD_DIR / Path(meta["file"]).name
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not on_disk.exists():
        return None
    job = Job(url=t.url, quality=t.quality, key=t.key, stem=t.stem, preferav1=t.preferav1,
              status="done", progress=100, file=on_disk, title=meta.get("title"),
              extractor=meta.get("extractor") or t.ident.extractor,
              video_id=meta.get("video_id") or t.ident.video_id,
              canonical_url=meta.get("canonical_url") or t.ident.canonical_url)
    job.done.set()
    jobs[job.id] = job
    latest_by_key[t.key] = job.id
    return job


def new_job(t: Target) -> Job:
    """Start a download, or reuse one that is running or already finished."""
    existing = find_job(t)
    if existing and existing.status != "error":
        return existing
    job = Job(url=t.url, quality=t.quality, key=t.key, stem=t.stem, preferav1=t.preferav1,
              extractor=t.ident.extractor, video_id=t.ident.video_id,
              canonical_url=t.ident.canonical_url)
    jobs[job.id] = job
    latest_by_key[t.key] = job.id
    spawn(run_job(job))
    return job


def serve(job: Job) -> FileResponse:
    if job.status != "done" or not job.file or not job.file.exists():
        raise HTTPException(409 if job.status != "error" else 502, job.error or job.status)
    for f in (job.file, DOWNLOAD_DIR / f"{job.stem}.json"):  # postpone cleanup
        if f.exists():
            f.touch()
    ext = job.file.suffix or ".mp4"
    name = safe_filename(job.title, job.file.stem, ext)
    ascii_name = name.encode("ascii", "ignore").decode().replace('"', "") or f"video{ext}"
    # Plain filename= for curl -J and old clients, filename*= for unicode titles.
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=utf-8''{quote(name)}"
    media_type = (MEDIA_TYPES.get(ext.lower()) or mimetypes.guess_type(job.file.name)[0]
                  or "application/octet-stream")
    return FileResponse(job.file, media_type=media_type,
                        headers={"Content-Disposition": disposition})


# ------------------------------------------------------------------- routes


class JobRequest(BaseModel):
    url: str | None = None
    vid: str | None = None
    quality: str | None = None
    preferav1: bool = False


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}


@app.post("/api/jobs")
async def create_job(body: JobRequest, request: Request):
    check_auth(request)
    return new_job(await target(resolve_url(body.url, body.vid), body.quality,
                                body.preferav1)).public()


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, request: Request):
    check_auth(request)
    if job_id not in jobs:
        raise HTTPException(404, "No such job")
    return jobs[job_id].public()


@app.get("/api/jobs/{job_id}/file")
async def get_job_file(job_id: str, request: Request):
    check_auth(request)
    if job_id not in jobs:
        raise HTTPException(404, "No such job")
    return serve(jobs[job_id])


@app.get("/api/video")
async def video_status(request: Request, url: str | None = None, vid: str | None = None,
                       quality: str | None = None, preferav1: bool = False,
                       download: bool = False, stream: bool = False):
    """Status of a video at a given quality.

    - download=true: start the download if it isn't done or already running.
    - stream=true:   respond with JSON Lines, one object per status change,
                     until the download is done or fails (or immediately, if
                     there is nothing to wait for).

    When finished, `file_url` points to the endpoint that serves the MP4.
    """
    check_auth(request)
    t = await target(resolve_url(url, vid), quality, preferav1)
    job = new_job(t) if download else find_job(t)

    def snapshot() -> dict:
        if job is None:
            return {"id": None, "extractor": t.ident.extractor, "video_id": t.ident.video_id,
                    "canonical_url": t.ident.canonical_url, "url": t.url,
                    "quality": t.quality, "preferav1": preferav1, "status": "not_downloaded",
                    "progress": 0, "title": None, "error": None, "file_url": None}
        return job.public()

    if not stream:
        return snapshot()

    async def lines():
        last, last_sent = None, 0.0
        waiter = asyncio.ensure_future(job.done.wait()) if job else None
        try:
            while True:
                cur = json.dumps(snapshot())
                # Emit on change, plus a keepalive every 15 s for idle proxies.
                if cur != last or time.monotonic() - last_sent > 15:
                    yield cur + "\n"
                    last, last_sent = cur, time.monotonic()
                if job is None or job.status not in ACTIVE:
                    return
                await asyncio.wait({waiter}, timeout=0.5)
        finally:
            if waiter:
                waiter.cancel()

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/download")
async def download(request: Request, url: str | None = None, vid: str | None = None,
                   quality: str | None = None, preferav1: bool = False):
    """One-shot: blocks until the MP4 is ready, then returns it. Handy for
    curl and iOS Shortcuts."""
    check_auth(request)
    job = new_job(await target(resolve_url(url, vid), quality, preferav1))
    await job.done.wait()
    return serve(job)


@app.post("/api/update")
async def trigger_update(request: Request):
    check_auth(request)
    if runtime.update_lock.locked():
        return {"started": False, "reason": "update already running"}
    spawn(runtime.update())
    return {"started": True}


@app.get("/api/status")
async def status():
    last = STATE_DIR / "update.json"
    summary = json.loads(last.read_text()) if last.exists() else None
    return {
        **runtime.status(),
        "last_update": {k: summary[k] for k in ("time", "result")} if summary else None,
        "active_jobs": sum(j.status in ACTIVE for j in jobs.values()),
    }


@app.get("/api/status/update-log")
async def update_log(request: Request):
    check_auth(request)
    last = STATE_DIR / "update.json"
    return json.loads(last.read_text()) if last.exists() else None


# ----------------------------------------------------------- info & search


class YtdlpError(Exception):
    pass


# Checked in order; first match wins. Matched against yt-dlp's ERROR lines.
ERROR_PATTERNS = [
    ("unsupported", re.compile(r"unsupported url|is not a valid url|no suitable extractor", re.I)),
    ("age_restricted", re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users", re.I)),
    ("sign_in_required", re.compile(r"sign in to confirm|not a bot|sign in to|login required|logged[- ]in|"
                                    r"account credentials|cookies.*(needed|required)", re.I)),
    ("private", re.compile(r"private video|video is private", re.I)),
    ("unavailable", re.compile(r"unavailable|has been removed|no longer available|does not exist|"
                               r"terminated|copyright|members[- ]only|join this channel|"
                               r"not available in your country|blocked it|drm protected|drm-protected", re.I)),
    ("network", re.compile(r"unable to download|timed out|connection|network is unreachable|"
                           r"name resolution|getaddrinfo|http error 5\d\d|ssl|"
                           r"temporary failure|remote end closed", re.I)),
]
UPCOMING_RE = re.compile(r"live event will begin|premieres? in|will begin in|"
                         r"scheduled|has not started|starts in|upcoming", re.I)
ERROR_STATUS = {"unsupported": 422, "unavailable": 404, "private": 404, "age_restricted": 403,
                "sign_in_required": 403, "network": 502, "other": 502}


def classify_error(message: str) -> str:
    for kind, pattern in ERROR_PATTERNS:
        if pattern.search(message):
            return kind
    return "other"


def error_body(e: Exception) -> dict:
    msg = str(e) or type(e).__name__
    return {"error_type": classify_error(msg), "error": msg}


def thumbnail_of(d: dict) -> str | None:
    if d.get("thumbnail"):
        return d["thumbnail"]
    thumbs = [t for t in d.get("thumbnails") or [] if t.get("url")]
    if not thumbs:
        return None
    return max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0)
               or t.get("preference") or 0)["url"]


def live_status_of(d: dict) -> str | None:
    s = d.get("live_status")
    if s is None and d.get("is_live") is True:
        return "is_live"
    if s is None and d.get("duration"):
        return "not_live"  # flat search results omit it for ordinary videos
    return s


def canonical_url_of(d: dict) -> str | None:
    if d.get("webpage_url"):
        return d["webpage_url"]
    if d.get("id") and d.get("extractor_key") in (None, "Youtube"):
        return f"https://www.youtube.com/watch?v={d['id']}"
    return None


def info_shape(d: dict) -> dict:
    return {
        "id": d.get("id"),
        "extractor": d.get("extractor_key"),
        "video_id": d.get("id"),
        "canonical_url": canonical_url_of(d),
        "title": d.get("title"),
        "channel": d.get("channel"),
        "channel_id": d.get("channel_id"),
        "uploader": d.get("uploader"),
        "duration": d.get("duration"),
        "live_status": live_status_of(d),
        "thumbnail": thumbnail_of(d),
        "description": d.get("description"),
        "upload_date": d.get("upload_date"),
        "width": d.get("width"),
        "height": d.get("height"),
        "view_count": d.get("view_count"),
        "age_limit": d.get("age_limit"),
        "availability": d.get("availability"),
        # Music metadata (YouTube Music / auto-generated "Topic" uploads); null if absent.
        "track": d.get("track"),
        "artist": d.get("artist"),
        "artists": d.get("artists"),
        "album": d.get("album"),
        "release_year": d.get("release_year"),
        # Episode metadata (videos YouTube lists as part of a show); null if absent.
        "series": d.get("series"),
        "season_number": d.get("season_number"),
        "episode_number": d.get("episode_number"),
        "webpage_url": canonical_url_of(d),  # same as canonical_url; kept for old clients
    }


def search_entry(d: dict) -> dict:
    url = f"https://www.youtube.com/watch?v={d['id']}" if d.get("id") else d.get("url")
    return {
        "id": d.get("id"),
        "extractor": "Youtube",
        "video_id": d.get("id"),
        "canonical_url": url,
        "title": d.get("title"),
        "channel": d.get("channel"),
        "uploader": d.get("uploader"),
        "duration": d.get("duration"),
        "live_status": live_status_of(d),
        "thumbnail": thumbnail_of(d),
        "thumbnails": [{"url": t["url"], "width": t.get("width"), "height": t.get("height")}
                       for t in d.get("thumbnails") or [] if t.get("url")],
        "url": url,
    }


_cache: dict[str, tuple[float, dict]] = {}


def cache_get(key: str) -> dict | None:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < LOOKUP_CACHE_SECONDS:
        return hit[1]
    _cache.pop(key, None)
    return None


def cache_put(key: str, value: dict) -> None:
    if len(_cache) > 2000:
        cutoff = time.monotonic() - LOOKUP_CACHE_SECONDS
        for k in [k for k, (t, _) in _cache.items() if t < cutoff]:
            del _cache[k]
    _cache[key] = (time.monotonic(), value)


async def run_json(args: list[str], on_stage=None) -> dict:
    """Run yt-dlp with -J; report "[extractor] ..." stage lines as they come;
    return the parsed JSON or raise YtdlpError with yt-dlp's message."""
    async with lookup_slots, runtime.ytdlp(*args) as proc:
        assert proc.stdout
        result, errors, tail = None, [], []

        async def read():
            nonlocal result
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                if line.startswith("{"):
                    result = json.loads(line)
                elif line.startswith("ERROR:"):
                    errors.append(line.removeprefix("ERROR:").strip())
                elif line.startswith("[") and on_stage:
                    await on_stage(line)
                elif line:
                    tail[:] = (tail + [line])[-5:]
            await proc.wait()

        try:
            await asyncio.wait_for(read(), LOOKUP_TIMEOUT)
        except asyncio.TimeoutError:
            raise YtdlpError(f"yt-dlp timed out after {LOOKUP_TIMEOUT:.0f}s "
                             "(network or the site not responding)") from None
        if result is None:
            raise YtdlpError("\n".join(errors or tail or [f"yt-dlp exited {proc.returncode}"]))
        return result


def lookup_response(work, stream: bool, cache_key: str):
    """Shared plumbing for /api/info and /api/search.

    `work(on_stage)` does the lookup and returns the result dict. Without
    stream, returns the result (or a JSON error with a matching HTTP status).
    With stream, returns JSON Lines: {"type":"stage",...} lines, then one
    {"type":"result",...} or {"type":"error",...} line.
    """
    cached = cache_get(cache_key)

    if not stream:
        async def plain():
            if cached:
                return {**cached, "cached": True}
            try:
                result = await work(None)
            except Exception as e:  # noqa: BLE001
                body = error_body(e)
                return JSONResponse(body, status_code=ERROR_STATUS[body["error_type"]])
            cache_put(cache_key, result)
            return {**result, "cached": False}
        return plain()

    async def lines():
        if cached:
            yield json.dumps({"type": "result", "cached": True, **cached}) + "\n"
            return
        q: asyncio.Queue = asyncio.Queue()

        async def on_stage(line: str):
            await q.put({"type": "stage", "message": line})

        async def runner():
            try:
                result = await work(on_stage)
                cache_put(cache_key, result)
                await q.put({"type": "result", "cached": False, **result})
            except Exception as e:  # noqa: BLE001
                await q.put({"type": "error", **error_body(e)})

        if lookup_slots.locked():
            yield json.dumps({"type": "stage", "message": "queued"}) + "\n"
        task = asyncio.create_task(runner())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), 15)
                except asyncio.TimeoutError:
                    yield json.dumps({"type": "keepalive"}) + "\n"
                    continue
                yield json.dumps(item) + "\n"
                if item["type"] in ("result", "error"):
                    return
        finally:
            task.cancel()

    async def streaming():
        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return streaming()


@app.get("/api/info")
async def info(request: Request, url: str | None = None, vid: str | None = None,
               stream: bool = False):
    """Metadata for one video, without downloading it."""
    check_auth(request)
    url = resolve_url(url, vid)
    await check_destination(url)
    ident = await identify(url)
    require_supported(url, ident)

    async def work(on_stage):
        # A link that is only a playlist/channel: describe its first video.
        base = ["-J", "--no-quiet", "--no-playlist", "--playlist-items", "1"]
        try:
            d = await run_json([*base, "--", url], on_stage)
        except YtdlpError as e:
            # Upcoming streams/premieres have no formats yet, which yt-dlp
            # reports as an error; fetch their metadata anyway. (Not used
            # always: it also turns "video unavailable" into a warning.)
            if not UPCOMING_RE.search(str(e)):
                raise
            if on_stage:
                await on_stage("[ytsucks] not started yet; fetching metadata without formats")
            d = await run_json([*base, "--ignore-no-formats-error", "--", url], on_stage)
        if d.get("_type") == "playlist":
            entries = [e for e in d.get("entries") or [] if e]
            if not entries:
                raise YtdlpError("This link is a playlist with no videos")
            d = entries[0]
        learn(url, d)
        return info_shape(d)

    return await lookup_response(work, stream, f"info:{ident.base or url}")


@app.get("/api/search")
async def search(request: Request, q: str, n: int = 10, exclude_live: bool = False,
                 stream: bool = False):
    """YouTube search. `exclude_live` drops live and upcoming streams."""
    check_auth(request)
    q = q.strip()
    if not q:
        raise HTTPException(400, "q must not be empty")
    if not 1 <= n <= 50:
        raise HTTPException(400, "n must be between 1 and 50")

    async def work(on_stage):
        d = await run_json(["--flat-playlist", "-J", "--no-quiet", f"ytsearch{n}:{q}"], on_stage)
        results = [search_entry(e) for e in d.get("entries") or [] if e.get("id")]
        if exclude_live:
            results = [r for r in results if r["live_status"] not in ("is_live", "is_upcoming")]
        return {"query": q, "results": results}

    return await lookup_response(work, stream, f"search:{n}:{int(exclude_live)}:{q.lower()}")


# --------------------------------------------------------- background loops


async def update_scheduler() -> None:
    await asyncio.sleep(5)
    await runtime.update()
    while True:
        now = dt.datetime.now()
        nxt = now.replace(hour=UPDATE_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += dt.timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        await runtime.update()


async def cleanup_loop() -> None:
    while True:
        cutoff = time.time() - RETENTION_HOURS * 3600
        for f in DOWNLOAD_DIR.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
        for jid, j in list(jobs.items()):
            if j.created < cutoff and j.done.is_set():
                del jobs[jid]
                if latest_by_key.get(j.key) == jid:
                    del latest_by_key[j.key]
        await asyncio.sleep(1800)


@app.on_event("startup")
async def startup() -> None:
    global slots, lookup_slots, runtime, access
    access = access_list.from_env()
    slots = asyncio.Semaphore(MAX_CONCURRENT)
    lookup_slots = asyncio.Semaphore(LOOKUP_CONCURRENCY)
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    jar = CookieJar(DATA / "config" / "cookies.txt", DATA / "tmp" / "cookies")
    runtime = Runtime(jar, STATE_DIR)
    log.info("toolchain: %r", runtime.active)
    spawn(runtime.provider_port(runtime.active))  # warm up the provider
    spawn(update_scheduler())
    spawn(cleanup_loop())
