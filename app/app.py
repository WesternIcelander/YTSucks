"""YTSucks: paste a YouTube link, get an MP4."""

import asyncio
import datetime as dt
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import quote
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
ACTIVE = ("queued", "downloading", "processing")
HERE = Path(__file__).parent

app = FastAPI(title="YTSucks")


@dataclass
class Job:
    url: str
    quality: str
    key: str
    preferav1: bool = False
    video_id: str | None = None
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
            "video_id": self.video_id,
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
latest_by_key: dict[str, str] = {}  # "<videoid>_<quality>[_av1]" -> most recent job id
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


# ----------------------------------------------------------------- download


def safe_filename(title: str | None, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title or fallback).strip(" .")
    return (name[:150] or fallback) + ".mp4"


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
        "--newline",
        "--progress",
        "-f", "bv*+ba/b",
        "-S", sort,
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
        "-o", str(DOWNLOAD_DIR / f"%(id)s_{q}{'_av1' if job.preferav1 else ''}.%(ext)s"),
        "--progress-template",
        "download:PROG %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s",
        "--print", "after_move:FILE %(filepath)s",
        "--print", "after_move:TITLE %(title)s",
        "--",
        job.url,
    ]


def _num(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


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
                elif line.startswith("FILE "):
                    job.file = Path(line[5:])
                    job.status = "processing"
                elif line.startswith("TITLE "):
                    job.title = line[6:]
                else:
                    tail = (tail + [line])[-15:]
            rc = await proc.wait()

        if rc == 0 and job.file and job.file.exists():
            job.status, job.progress = "done", 100
            # Remember the title so it survives restarts.
            job.file.with_suffix(".json").write_text(json.dumps({"title": job.title}))
        else:
            errors = [l for l in tail if "ERROR" in l] or tail[-3:] or [f"yt-dlp exited {rc}"]
            raise YtdlpError("\n".join(errors))
    except Exception as e:  # noqa: BLE001
        job.status, job.error = "error", str(e)
        job.error_type = classify_error(str(e))
        log.warning("job %s failed: %s", job.id, e)
    finally:
        job.done.set()


def resolve_url(url: str | None, vid: str | None) -> str:
    """Accept either a full YouTube URL or a bare 11-character video ID."""
    if vid and url:
        raise HTTPException(400, "Pass either url or vid, not both")
    if vid:
        if not VIDEO_ID_FULL_RE.fullmatch(vid.strip()):
            raise HTTPException(400, "vid must be an 11-character YouTube video ID")
        return f"https://www.youtube.com/watch?v={vid.strip()}"
    if url:
        return url
    raise HTTPException(400, "Pass url or vid")


def normalize(url: str, quality: str | None,
              preferav1: bool = False) -> tuple[str, str, str]:
    """Validate input and return (url, quality, cache key)."""
    url = url.strip()
    quality = (quality or DEFAULT_QUALITY).lower().removesuffix("p")
    if not YOUTUBE_RE.match(url):
        raise HTTPException(400, "Only YouTube links are supported")
    if quality not in QUALITIES:
        raise HTTPException(400, f"quality must be one of {sorted(QUALITIES)}")
    m = VIDEO_ID_RE.search(url)
    key = f"{m.group(1) if m else url}_{quality}{'_av1' if preferav1 else ''}"
    return url, quality, key


def video_id_of(url: str) -> str | None:
    m = VIDEO_ID_RE.search(url)
    return m.group(1) if m else None


def find_job(url: str, quality: str | None, preferav1: bool = False) -> Job | None:
    """The usable job for this video+quality: in progress, finished with the file
    still on disk, or the last failure. Also adopts finished files left over from
    before a restart."""
    url, quality, key = normalize(url, quality, preferav1)
    job = jobs.get(latest_by_key.get(key, ""))
    if job and (job.status != "done" or (job.file and job.file.exists())):
        return job
    on_disk = DOWNLOAD_DIR / f"{key}.mp4"
    if VIDEO_ID_RE.search(url) and on_disk.exists():
        try:
            title = json.loads(on_disk.with_suffix(".json").read_text()).get("title")
        except (OSError, ValueError):
            title = None
        job = Job(url=url, quality=quality, key=key, preferav1=preferav1,
                  status="done", progress=100,
                  file=on_disk, title=title, video_id=video_id_of(url))
        job.done.set()
        jobs[job.id] = job
        latest_by_key[key] = job.id
        return job
    return None


def new_job(url: str, quality: str | None, preferav1: bool = False) -> Job:
    """Start a download, or reuse one that is running or already finished."""
    existing = find_job(url, quality, preferav1)
    if existing and existing.status != "error":
        return existing
    url, quality, key = normalize(url, quality, preferav1)
    job = Job(url=url, quality=quality, key=key, preferav1=preferav1,
              video_id=video_id_of(url))
    jobs[job.id] = job
    latest_by_key[key] = job.id
    spawn(run_job(job))
    return job


def serve(job: Job) -> FileResponse:
    if job.status != "done" or not job.file or not job.file.exists():
        raise HTTPException(409 if job.status != "error" else 502, job.error or job.status)
    for f in (job.file, job.file.with_suffix(".json")):  # postpone cleanup
        if f.exists():
            f.touch()
    name = safe_filename(job.title, job.file.stem)
    ascii_name = name.encode("ascii", "ignore").decode().replace('"', "") or "video.mp4"
    # Plain filename= for curl -J and old clients, filename*= for unicode titles.
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=utf-8''{quote(name)}"
    return FileResponse(job.file, media_type="video/mp4",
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
    return new_job(resolve_url(body.url, body.vid), body.quality, body.preferav1).public()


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
    url = resolve_url(url, vid)
    job = new_job(url, quality, preferav1) if download else find_job(url, quality, preferav1)
    _, q, _ = normalize(url, quality, preferav1)

    def snapshot() -> dict:
        if job is None:
            return {"id": None, "video_id": video_id_of(url), "url": url,
                    "quality": q, "preferav1": preferav1, "status": "not_downloaded",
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
    job = new_job(resolve_url(url, vid), quality, preferav1)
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
    ("age_restricted", re.compile(r"confirm your age|age[- ]restricted|inappropriate for some users", re.I)),
    ("sign_in_required", re.compile(r"sign in to confirm|not a bot|sign in to|login required|cookies.*(needed|required)", re.I)),
    ("private", re.compile(r"private video|video is private", re.I)),
    ("unavailable", re.compile(r"unavailable|has been removed|no longer available|does not exist|"
                               r"terminated|copyright|members[- ]only|join this channel|"
                               r"not available in your country|blocked it", re.I)),
    ("network", re.compile(r"unable to download|timed out|connection|network is unreachable|"
                           r"name resolution|getaddrinfo|http error 5\d\d|ssl|"
                           r"temporary failure|remote end closed", re.I)),
]
UPCOMING_RE = re.compile(r"live event will begin|premieres? in|will begin in|"
                         r"scheduled|has not started|starts in|upcoming", re.I)
ERROR_STATUS = {"unavailable": 404, "private": 404, "age_restricted": 403,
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


def info_shape(d: dict) -> dict:
    return {
        "id": d.get("id"),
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
        "webpage_url": d.get("webpage_url") or (
            f"https://www.youtube.com/watch?v={d['id']}" if d.get("id") else None),
    }


def search_entry(d: dict) -> dict:
    return {
        "id": d.get("id"),
        "title": d.get("title"),
        "channel": d.get("channel"),
        "uploader": d.get("uploader"),
        "duration": d.get("duration"),
        "live_status": live_status_of(d),
        "thumbnail": thumbnail_of(d),
        "thumbnails": [{"url": t["url"], "width": t.get("width"), "height": t.get("height")}
                       for t in d.get("thumbnails") or [] if t.get("url")],
        "url": f"https://www.youtube.com/watch?v={d['id']}" if d.get("id") else d.get("url"),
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
                             "(network or YouTube not responding)") from None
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
    url, _, _ = normalize(resolve_url(url, vid), None)

    async def work(on_stage):
        base = ["-J", "--no-quiet", "--no-playlist"]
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
        return info_shape(d)

    return await lookup_response(work, stream, f"info:{video_id_of(url) or url}")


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
