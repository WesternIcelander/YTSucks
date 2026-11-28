#!/usr/bin/env python3
"""Self-updater for the single-container build (stdlib only).

    python updater.py run    update everything, self-test, roll back on failure
    python updater.py bake   at image build: install the PO token provider that
                             matches the installed plugin, plus ffmpeg

Components and where they live:
    yt-dlp, yt-dlp-ejs, bgutil plugin   pip, in /opt/venv
    bgutil PO token provider (server)   /opt/ytsucks/provider/<version>, run with Deno
    Deno                                /usr/local/bin/deno
    ffmpeg / ffprobe                    /opt/ytsucks/ffmpeg/<build>/bin

Each component can be snapshotted and restored, so a failed self-test rolls
the whole set back to the last working combination.
"""

import datetime as dt
import fcntl
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

OPT = Path("/opt/ytsucks")
PROVIDER_DIR = OPT / "provider"
FFMPEG_DIR = OPT / "ffmpeg"
SNAP_DIR = OPT / "snapshots"
DENO = Path("/usr/local/bin/deno")
STATE = Path(os.environ.get("STATE_DIR", "/data/state"))
PID_FILE = Path("/run/pot-provider.pid")
POT_URL = "http://127.0.0.1:4416"

CHANNEL = os.environ.get("YTDLP_CHANNEL", "nightly")
TEST_URL = os.environ.get("SELFTEST_URL", "https://www.youtube.com/watch?v=jNQXAC9IVRw")
FFMPEG_MAX_AGE_DAYS = float(os.environ.get("FFMPEG_MAX_AGE_DAYS", "7"))
PROVIDER_REPO = "Brainicism/bgutil-ytdlp-pot-provider"
FFMPEG_BASE = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
PIP_PKGS = ("yt-dlp", "yt-dlp-ejs", "bgutil-ytdlp-pot-provider")

_logfile = None


def log(msg: str) -> None:
    line = f"[update {dt.datetime.now().astimezone().isoformat(timespec='seconds')}] {msg}"
    print(line, flush=True)
    if _logfile:
        _logfile.write(line + "\n")
        _logfile.flush()


def sh(cmd: list[str], *, cwd=None, env=None, timeout=900, check=True) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})}, timeout=timeout,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if _logfile and p.stdout:
        _logfile.write(p.stdout)
        _logfile.flush()
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}... exited {p.returncode}")
    return p


def fetch(url: str, dest: Path | None = None) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": "ytsucks-updater"})
    with urllib.request.urlopen(req, timeout=60) as r:
        if dest is None:
            return r.read()
        with open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    return None


def activate(link: Path, target: Path) -> None:
    """Atomically point `link` at `target`."""
    tmp = link.with_name(link.name + ".tmp")
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(target)
    os.replace(tmp, link)


def current(link: Path) -> str | None:
    return link.resolve().name if link.exists() else None


# --------------------------------------------------------------------- pip


def pip_versions() -> dict[str, str]:
    out = sh([sys.executable, "-m", "pip", "freeze"], check=False).stdout
    want = set(PIP_PKGS)
    return dict(sorted(
        (name.lower(), ver) for name, _, ver in
        (l.partition("==") for l in out.splitlines()) if name.lower() in want))


def pip_upgrade() -> None:
    # A pre-release specifier enables nightlies for yt-dlp only, not its deps.
    # yt-dlp[default] pins an exact yt-dlp-ejs, so ejs follows yt-dlp.
    spec = "yt-dlp[default]>=2025.1.1.dev0" if CHANNEL == "nightly" else "yt-dlp[default]"
    sh([sys.executable, "-m", "pip", "install", "-q", "-U", spec])
    sh([sys.executable, "-m", "pip", "install", "-q", "-U", "bgutil-ytdlp-pot-provider"])


def pip_restore(versions: dict[str, str]) -> None:
    if versions and versions != pip_versions():
        sh([sys.executable, "-m", "pip", "install", "-q",
            *[f"{k}=={v}" for k, v in versions.items()]])


# ---------------------------------------------------------------- provider


def provider_build(ver: str) -> None:
    """Download the provider server for `ver` and install its deps with Deno."""
    d = PROVIDER_DIR / ver
    if (d / ".ok").exists():
        return
    log(f"provider: building {ver}")
    PROVIDER_DIR.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(d, ignore_errors=True)
    with tempfile.TemporaryDirectory(dir=PROVIDER_DIR) as tmp:
        tgz = Path(tmp) / "src.tar.gz"
        fetch(f"https://github.com/{PROVIDER_REPO}/archive/refs/tags/{ver}.tar.gz", tgz)
        with tarfile.open(tgz) as t:
            t.extractall(Path(tmp) / "src", filter="data")
        server = next((Path(tmp) / "src").glob("*/server"))
        shutil.move(str(server), d)
    # Drop devDependencies (TypeScript, swc, eslint...: ~130 MB the server
    # doesn't need). Everything left is still resolved from deno.lock.
    pkg = json.loads((d / "package.json").read_text())
    pkg.pop("devDependencies", None)
    (d / "package.json").write_text(json.dumps(pkg, indent=2))
    env = {"DENO_DIR": str(d / ".deno"), "DENO_NO_UPDATE_CHECK": "1", "NO_COLOR": "1"}
    try:
        sh([str(DENO), "install"], cwd=d, env=env)
        sh([str(DENO), "cache", "src/main.ts"], cwd=d, env=env)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    (d / ".ok").touch()


def provider_activate(ver: str) -> None:
    activate(PROVIDER_DIR / "current", PROVIDER_DIR / ver)


def provider_ping() -> str | None:
    try:
        with urllib.request.urlopen(f"{POT_URL}/ping", timeout=3) as r:
            return json.loads(r.read()).get("version")
    except Exception:  # noqa: BLE001
        return None


def provider_restart(expect: str | None) -> bool:
    """Ask the app's supervisor to restart the server (by killing it), then
    wait until it answers with the expected version."""
    try:
        os.kill(int(PID_FILE.read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    for _ in range(60):
        time.sleep(1)
        v = provider_ping()
        if v and (expect is None or v == expect):
            return True
    log(f"provider: did not come back as {expect}")
    return False


# -------------------------------------------------------------------- deno


def deno_version() -> str:
    return sh([str(DENO), "--version"], check=False).stdout.split()[1]


def deno_snapshot() -> str:
    ver = deno_version()
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    snap = SNAP_DIR / f"deno-{ver}"
    if not snap.exists():
        shutil.copy2(DENO, snap)
    return ver


def deno_restore(ver: str) -> None:
    if ver != deno_version():
        tmp = DENO.with_name("deno.tmp")
        shutil.copy2(SNAP_DIR / f"deno-{ver}", tmp)
        os.replace(tmp, DENO)


def deno_upgrade() -> None:
    sh([str(DENO), "upgrade", "--quiet"], env={"NO_COLOR": "1"})


# ------------------------------------------------------------------ ffmpeg


def ffmpeg_asset() -> str:
    arch = "linuxarm64" if platform.machine() in ("aarch64", "arm64") else "linux64"
    return f"ffmpeg-master-latest-{arch}-gpl.tar.xz"


def ffmpeg_update(force: bool = False) -> None:
    """Install the newest yt-dlp FFmpeg build if the installed one is older than
    FFMPEG_MAX_AGE_DAYS (master builds change daily; merging doesn't need that)."""
    link = FFMPEG_DIR / "current"
    marker = link / ".ok"
    if not force and marker.exists():
        age_days = (time.time() - marker.stat().st_mtime) / 86400
        if age_days < FFMPEG_MAX_AGE_DAYS:
            return
    asset = ffmpeg_asset()
    sums = fetch(FFMPEG_BASE + "checksums.sha256").decode()
    sha = next(l.split()[0] for l in sums.splitlines() if l.endswith(asset))
    build = sha[:12]
    d = FFMPEG_DIR / build
    if not (d / ".ok").exists():
        log(f"ffmpeg: installing build {build}")
        FFMPEG_DIR.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(d, ignore_errors=True)
        with tempfile.TemporaryDirectory(dir=FFMPEG_DIR) as tmp:
            tar = Path(tmp) / asset
            fetch(FFMPEG_BASE + asset, tar)
            h = hashlib.sha256()
            with open(tar, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != sha:
                raise RuntimeError("ffmpeg checksum mismatch")
            with tarfile.open(tar) as t:
                t.extractall(Path(tmp) / "x", filter="data")
            (d / "bin").mkdir(parents=True)
            src = next((Path(tmp) / "x").glob("*/bin"))
            for tool in ("ffmpeg", "ffprobe"):  # skip ffplay (~180 MB, unused)
                shutil.move(str(src / tool), d / "bin" / tool)
        (d / ".ok").touch()
    else:
        (d / ".ok").touch()  # same build is still the newest; reset its age
    activate(link, d)


def ffmpeg_restore(build: str | None) -> None:
    if build and (FFMPEG_DIR / build).exists():
        activate(FFMPEG_DIR / "current", FFMPEG_DIR / build)


# --------------------------------------------------------------- self-test


def selftest() -> bool:
    plugin = pip_versions().get("bgutil-ytdlp-pot-provider")
    server = provider_ping()
    if plugin != server:
        log(f"self-test: plugin {plugin} != provider {server}")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        p = sh(["yt-dlp", "-v", "--no-playlist", "-f", "bv*[height<=360]+ba/b[height<=360]/b",
                "--merge-output-format", "mp4", "-o", f"{tmp}/t.%(ext)s", "--", TEST_URL],
               timeout=300, check=False)
        ok = p.returncode == 0 and any(Path(tmp).glob("t.*"))
    if ok and "bgutil:http" not in p.stdout:
        log("self-test: download worked but the bgutil provider was not loaded")
        ok = False
    log(f"self-test: {'passed' if ok else 'FAILED'}")
    return ok


# --------------------------------------------------------------- commands


def snapshot() -> dict:
    return {"pip": pip_versions(), "provider": current(PROVIDER_DIR / "current"),
            "deno": deno_snapshot(), "ffmpeg": current(FFMPEG_DIR / "current")}


def restore(s: dict) -> None:
    pip_restore(s["pip"])
    if s["provider"]:
        provider_activate(s["provider"])
    deno_restore(s["deno"])
    ffmpeg_restore(s["ffmpeg"])
    provider_restart(s["provider"])


def step(name: str, fn, *args) -> None:
    try:
        fn(*args)
    except Exception as e:  # noqa: BLE001 - one failing step shouldn't stop the rest
        log(f"{name}: update failed: {e}")


def prune() -> None:
    """Keep only what the current and previous snapshot could need."""
    keep_provider = {current(PROVIDER_DIR / "current")}
    keep_ffmpeg = {current(FFMPEG_DIR / "current")}
    last = STATE / "update.json"
    if last.exists():
        prev = json.loads(last.read_text()).get("before", {})
        keep_provider.add(prev.get("provider"))
        keep_ffmpeg.add(prev.get("ffmpeg"))
    for base, keep in ((PROVIDER_DIR, keep_provider), (FFMPEG_DIR, keep_ffmpeg)):
        for d in base.iterdir() if base.exists() else []:
            if d.is_dir() and not d.is_symlink() and d.name not in keep:
                shutil.rmtree(d, ignore_errors=True)
    snaps = sorted(SNAP_DIR.glob("deno-*"), key=lambda p: p.stat().st_mtime)
    for p in snaps[:-2]:
        p.unlink(missing_ok=True)


def cmd_run() -> int:
    global _logfile
    STATE.mkdir(parents=True, exist_ok=True)
    lock = open(STATE / "update.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[update] another update is running")
        return 0
    _logfile = open(STATE / "update.log", "w")

    log(f"channel={CHANNEL}")
    before = snapshot()
    log(f"before: {before}")

    step("pip", pip_upgrade)
    plugin = pip_versions().get("bgutil-ytdlp-pot-provider")
    if plugin:
        step("provider", provider_build, plugin)
        if (PROVIDER_DIR / plugin / ".ok").exists():
            provider_activate(plugin)
    step("deno", deno_upgrade)
    step("ffmpeg", ffmpeg_update)

    after = snapshot()
    log(f"after:  {after}")
    if after["provider"] != before["provider"] or after["deno"] != before["deno"]:
        provider_restart(after["provider"])

    if selftest():
        result = "ok"
    elif before != after:
        log("rolling back to previous versions")
        restore(before)
        if selftest():
            result = "rolled_back"
            # Rebuild a rejected provider from scratch next time, in case the
            # build itself was bad rather than the release.
            if after["provider"] and after["provider"] != before["provider"]:
                (PROVIDER_DIR / after["provider"] / ".ok").unlink(missing_ok=True)
        else:
            log("previous versions fail too (YouTube probably changed something); keeping newest")
            restore(after)
            result = "failing"
    else:
        result = "failing"

    STATE.joinpath("update.json").write_text(json.dumps({
        "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "result": result, "before": before, "after": after, "installed": snapshot(),
    }, indent=2))
    prune()
    log(f"result: {result}")
    return 0 if result != "failing" else 1


def cmd_bake() -> int:
    plugin = pip_versions()["bgutil-ytdlp-pot-provider"]
    provider_build(plugin)
    provider_activate(plugin)
    ffmpeg_update(force=True)
    return 0


if __name__ == "__main__":
    sys.exit({"run": cmd_run, "bake": cmd_bake}[sys.argv[1]]())
