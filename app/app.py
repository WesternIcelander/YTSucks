"""YTSucks: paste a YouTube link, get an MP4."""

import asyncio
import datetime as dt
import importlib.metadata
import json
import logging
import os
import re
import sys
import time
import urllib.request
import uuid
from urllib.parse import quote
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

log = logging.getLogger("uvicorn.error")

DATA = Path(os.environ.get("DATA_DIR", "/data"))
DOWNLOAD_DIR = DATA / "downloads"
STATE_DIR = DATA / "state"
POT_URL = "http://127.0.0.1:4416"
PROVIDER_CURRENT = Path("/opt/ytsucks/provider/current")
PROVIDER_PID_FILE = Path("/run/pot-provider.pid")
API_TOKEN = os.environ.get("API_TOKEN", "")
RETENTION_HOURS = float(os.environ.get("RETENTION_HOURS", "24"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))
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
    video_id: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "queued"  # queued | downloading | processing | done | error
    progress: float = 0.0
    title: str | None = None
    file: Path | None = None
    error: str | None = None
    created: float = field(default_factory=time.time)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    def public(self) -> dict:
        return {
            "id": self.id,
            "video_id": self.video_id,
            "url": self.url,
            "quality": self.quality,
            "status": self.status,
            "progress": round(self.progress, 1),
            "title": self.title,
            "error": self.error,
            "file_url": f"/api/jobs/{self.id}/file" if self.status == "done" else None,
        }


jobs: dict[str, Job] = {}
latest_by_key: dict[str, str] = {}  # "<videoid>_<quality>" -> most recent job id
slots: asyncio.Semaphore
update_lock: asyncio.Lock
background: set[asyncio.Task] = set()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)


# --------------------------------------------------------------------- auth


def check_auth(request: Request) -> None:
    if not API_TOKEN:
        return
    header = request.headers.get("authorization", "")
    token = header[7:] if header.lower().startswith("bearer ") else ""
    token = token or request.query_params.get("token", "")
    if token != API_TOKEN:
        raise HTTPException(401, "Missing or wrong token")


# ----------------------------------------------------------------- download


def safe_filename(title: str | None, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", title or fallback).strip(" .")
    return (name[:150] or fallback) + ".mp4"


def build_cmd(job: Job) -> list[str]:
    q = job.quality
    sort = "res,vcodec:h264,acodec:m4a" if q == "best" else f"res:{q},vcodec:h264,acodec:m4a"
    return [
        "yt-dlp",
        "--no-playlist",
        "--newline",
        "--progress",
        "-f", "bv*+ba/b",
        "-S", sort,
        "--merge-output-format", "mp4",
        "--remux-video", "mp4",
        "-o", str(DOWNLOAD_DIR / f"%(id)s_{q}.%(ext)s"),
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
        async with slots:
            job.status = "downloading"
            proc = await asyncio.create_subprocess_exec(
                *build_cmd(job),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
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
            raise RuntimeError("\n".join(errors))
    except Exception as e:  # noqa: BLE001
        job.status, job.error = "error", str(e)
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


def normalize(url: str, quality: str | None) -> tuple[str, str, str]:
    """Validate input and return (url, quality, cache key)."""
    url = url.strip()
    quality = (quality or DEFAULT_QUALITY).lower().removesuffix("p")
    if not YOUTUBE_RE.match(url):
        raise HTTPException(400, "Only YouTube links are supported")
    if quality not in QUALITIES:
        raise HTTPException(400, f"quality must be one of {sorted(QUALITIES)}")
    m = VIDEO_ID_RE.search(url)
    key = f"{m.group(1) if m else url}_{quality}"
    return url, quality, key


def video_id_of(url: str) -> str | None:
    m = VIDEO_ID_RE.search(url)
    return m.group(1) if m else None


def find_job(url: str, quality: str | None) -> Job | None:
    """The usable job for this video+quality: in progress, finished with the file
    still on disk, or the last failure. Also adopts finished files left over from
    before a restart."""
    url, quality, key = normalize(url, quality)
    job = jobs.get(latest_by_key.get(key, ""))
    if job and (job.status != "done" or (job.file and job.file.exists())):
        return job
    on_disk = DOWNLOAD_DIR / f"{key}.mp4"
    if VIDEO_ID_RE.search(url) and on_disk.exists():
        try:
            title = json.loads(on_disk.with_suffix(".json").read_text()).get("title")
        except (OSError, ValueError):
            title = None
        job = Job(url=url, quality=quality, key=key, status="done", progress=100,
                  file=on_disk, title=title, video_id=video_id_of(url))
        job.done.set()
        jobs[job.id] = job
        latest_by_key[key] = job.id
        return job
    return None


def new_job(url: str, quality: str | None) -> Job:
    """Start a download, or reuse one that is running or already finished."""
    existing = find_job(url, quality)
    if existing and existing.status != "error":
        return existing
    url, quality, key = normalize(url, quality)
    job = Job(url=url, quality=quality, key=key, video_id=video_id_of(url))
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


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"ok": True}


@app.post("/api/jobs")
async def create_job(body: JobRequest, request: Request):
    check_auth(request)
    return new_job(resolve_url(body.url, body.vid), body.quality).public()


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
                       quality: str | None = None, download: bool = False,
                       stream: bool = False):
    """Status of a video at a given quality.

    - download=true: start the download if it isn't done or already running.
    - stream=true:   respond with JSON Lines, one object per status change,
                     until the download is done or fails (or immediately, if
                     there is nothing to wait for).

    When finished, `file_url` points to the endpoint that serves the MP4.
    """
    check_auth(request)
    url = resolve_url(url, vid)
    job = new_job(url, quality) if download else find_job(url, quality)
    _, q, _ = normalize(url, quality)

    def snapshot() -> dict:
        if job is None:
            return {"id": None, "video_id": video_id_of(url), "url": url,
                    "quality": q, "status": "not_downloaded",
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
                   quality: str | None = None):
    """One-shot: blocks until the MP4 is ready, then returns it. Handy for
    curl and iOS Shortcuts."""
    check_auth(request)
    job = new_job(resolve_url(url, vid), quality)
    await job.done.wait()
    return serve(job)


@app.post("/api/update")
async def trigger_update(request: Request):
    check_auth(request)
    if update_lock.locked():
        return {"started": False, "reason": "update already running"}
    spawn(run_update())
    return {"started": True}


async def _cmd_output(*cmd: str) -> str | None:
    try:
        p = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 10)
        return out.decode().strip().splitlines()[0] if out else None
    except Exception:  # noqa: BLE001
        return None


def _pkg(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _ping_provider() -> dict:
    try:
        with urllib.request.urlopen(f"{POT_URL}/ping", timeout=5) as r:
            body = r.read().decode()
        try:
            return {"reachable": True, **json.loads(body)}
        except ValueError:
            return {"reachable": True, "response": body[:200]}
    except Exception as e:  # noqa: BLE001
        return {"reachable": False, "error": str(e)}


@app.get("/api/status")
async def status():
    last = STATE_DIR / "update.json"
    return {
        "yt_dlp": await _cmd_output("yt-dlp", "--version"),
        "yt_dlp_ejs": _pkg("yt-dlp-ejs"),
        "pot_plugin": _pkg("bgutil-ytdlp-pot-provider"),
        "pot_provider": await asyncio.to_thread(_ping_provider),
        "deno": await _cmd_output("deno", "--version"),
        "ffmpeg": await _cmd_output("ffmpeg", "-version"),
        "ffmpeg_build": Path("/opt/ytsucks/ffmpeg/current").resolve().name,
        "updating": update_lock.locked(),
        "last_update": json.loads(last.read_text()) if last.exists() else None,
        "active_jobs": sum(j.status in ("queued", "downloading", "processing")
                           for j in jobs.values()),
    }


# --------------------------------------------------------- background loops


async def run_update() -> None:
    async with update_lock:
        # Take every download slot so nothing runs mid-upgrade.
        for _ in range(MAX_CONCURRENT):
            await slots.acquire()
        try:
            log.info("update: starting")
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(HERE / "updater.py"), "run",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            assert proc.stdout
            async for line in proc.stdout:
                log.info(line.decode(errors="replace").rstrip())
            await proc.wait()
        finally:
            for _ in range(MAX_CONCURRENT):
                slots.release()


async def provider_supervisor() -> None:
    """Run the bgutil PO token server (on Deno) and restart it whenever it exits.
    The updater restarts it by killing the PID in PROVIDER_PID_FILE."""
    while True:
        d = PROVIDER_CURRENT.resolve()
        nm = d / "node_modules"
        proc = await asyncio.create_subprocess_exec(
            "deno", "run", "--allow-env", "--allow-net",
            f"--allow-ffi={nm}", f"--allow-read={nm}",
            str(d / "src" / "main.ts"), "--host", "127.0.0.1", "--port", "4416",
            cwd=d, env={**os.environ, "DENO_DIR": str(d / ".deno"), "NO_COLOR": "1"},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        PROVIDER_PID_FILE.write_text(str(proc.pid))
        assert proc.stdout
        async for line in proc.stdout:
            log.info("[pot-provider] %s", line.decode(errors="replace").rstrip())
        rc = await proc.wait()
        log.warning("PO token provider exited (%s); restarting", rc)
        await asyncio.sleep(1)


async def update_scheduler() -> None:
    for _ in range(60):  # wait for the PO token provider to come up
        if (await asyncio.to_thread(_ping_provider))["reachable"]:
            break
        await asyncio.sleep(1)
    await run_update()
    while True:
        now = dt.datetime.now()
        nxt = now.replace(hour=UPDATE_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += dt.timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        await run_update()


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
    global slots, update_lock
    slots = asyncio.Semaphore(MAX_CONCURRENT)
    update_lock = asyncio.Lock()
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    spawn(provider_supervisor())
    spawn(update_scheduler())
    spawn(cleanup_loop())
