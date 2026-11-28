#!/usr/bin/env python3
"""Toolchains: complete, immutable sets of yt-dlp tooling (stdlib only).

A toolchain is a directory that is never modified once built:

    <toolchain>/toolchain.json   manifest: versions of everything below
    <toolchain>/venv/            yt-dlp[default] (+ yt-dlp-ejs) and the bgutil plugin
    <toolchain>/bin/             yt-dlp, deno, ffmpeg, ffprobe (symlinks)

The bin/ links point into shared, content-addressed stores, so unchanged
components are reused between toolchains instead of copied:

    <store>/deno/<version>/deno
    <store>/ffmpeg/<build>/bin/{ffmpeg,ffprobe}
    <store>/provider/<version>-deno<deno version>/    bgutil PO token server

To update, the app builds a new toolchain next to the active one (stage()),
tests it with its own provider instance (selftest()), and only then switches
the active pointer. Running downloads keep using the toolchain they started
with, so updates never interrupt anything.

The image bakes one toolchain into /opt/ytsucks; updates live on the /data
volume so they survive container recreation.

    python toolchain.py bake    (image build only)
"""

import datetime as dt
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

BAKED_ROOT = Path("/opt/ytsucks")
DATA_ROOT = Path(os.environ.get("DATA_DIR", "/data")) / "tools"
ACTIVE_FILE = DATA_ROOT / "active.json"

CHANNEL = os.environ.get("YTDLP_CHANNEL", "nightly")
TEST_URL = os.environ.get("SELFTEST_URL", "https://www.youtube.com/watch?v=jNQXAC9IVRw")
FFMPEG_MAX_AGE_DAYS = float(os.environ.get("FFMPEG_MAX_AGE_DAYS", "7"))
PROVIDER_REPO = "Brainicism/bgutil-ytdlp-pot-provider"
FFMPEG_BASE = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
DENO_BASE = "https://dl.deno.land/"
PIP_PKGS = ("yt-dlp", "yt-dlp-ejs", "bgutil-ytdlp-pot-provider")
PY = f"{sys.version_info.major}.{sys.version_info.minor}"
ARM = platform.machine() in ("aarch64", "arm64")

Log = callable


def _print(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- helpers


def sh(cmd: list, *, log=_print, cwd=None, env=None, timeout=900, check=True) -> str:
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, env={**os.environ, **(env or {})},
                       timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True)
    if check and p.returncode != 0:
        tail = "\n".join(p.stdout.strip().splitlines()[-5:])
        raise RuntimeError(f"{Path(str(cmd[0])).name} exited {p.returncode}: {tail}")
    return p.stdout


def fetch(url: str, dest: Path | None = None) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": "ytsucks-updater"})
    with urllib.request.urlopen(req, timeout=60) as r:
        if dest is None:
            return r.read()
        with open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    return None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find(kind: str, name: str) -> Path | None:
    """A finished store entry, from the data store or the baked one."""
    for root in (DATA_ROOT, BAKED_ROOT):
        p = root / "store" / kind / name
        if (p / ".ok").exists():
            return p
    return None


def _fresh(store: Path, kind: str, name: str) -> Path:
    d = store / "store" / kind / name
    shutil.rmtree(d, ignore_errors=True)
    d.parent.mkdir(parents=True, exist_ok=True)
    return d


# -------------------------------------------------------------- toolchain


class Toolchain:
    def __init__(self, path: Path):
        self.path = path
        self.manifest = json.loads((path / "toolchain.json").read_text())

    id = property(lambda self: self.manifest["id"])
    bin = property(lambda self: self.path / "bin")
    provider_dir = property(lambda self: Path(self.manifest["provider_dir"]))
    plugin_version = property(lambda self: self.manifest["pip"].get("bgutil-ytdlp-pot-provider"))

    def components(self) -> tuple:
        m = self.manifest
        return (m["pip"], m["provider"], m["deno"], m["ffmpeg"])

    def env(self) -> dict:
        return {**os.environ, "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
                "DENO_NO_UPDATE_CHECK": "1", "NO_COLOR": "1"}

    def ytdlp(self, port: int) -> list[str]:
        """Start of a yt-dlp command line wired to this toolchain's provider."""
        conf = os.environ.get("YTDLP_CONFIG")  # written by entrypoint.sh
        return [str(self.bin / "yt-dlp"),
                *(["--config-locations", conf] if conf else []),
                "--extractor-args",
                f"youtubepot-bgutilhttp:base_url=http://127.0.0.1:{port}"]

    def provider_cmd(self, port: int) -> list[str]:
        d, nm = self.provider_dir, self.provider_dir / "node_modules"
        return [str(self.bin / "deno"), "run", "--allow-env", "--allow-net",
                f"--allow-ffi={nm}", f"--allow-read={nm}", str(d / "src" / "main.ts"),
                "--host", "127.0.0.1", "--port", str(port)]

    def provider_env(self) -> dict:
        return {**self.env(), "DENO_DIR": str(self.provider_dir / ".deno")}

    def __repr__(self) -> str:
        m = self.manifest
        return (f"<toolchain {m['id']}: yt-dlp {m['pip'].get('yt-dlp')}, plugin/provider "
                f"{m['provider']}, deno {m['deno']}, ffmpeg {m['ffmpeg']}>")


def load(path: Path) -> Toolchain | None:
    try:
        tc = Toolchain(path)
    except (OSError, ValueError, KeyError):
        return None
    # A venv only works with the Python it was made with.
    if tc.manifest.get("python") != PY or not (tc.bin / "yt-dlp").exists():
        return None
    return tc


def baked() -> Toolchain:
    tc = load(BAKED_ROOT / "toolchains" / "baked")
    assert tc, "baked toolchain missing"
    return tc


def active() -> Toolchain:
    try:
        tc = load(Path(json.loads(ACTIVE_FILE.read_text())["path"]))
    except (OSError, ValueError, KeyError):
        tc = None
    return tc or baked()


def set_active(tc: Toolchain) -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = ACTIVE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"path": str(tc.path), "id": tc.id}))
    os.replace(tmp, ACTIVE_FILE)


# ------------------------------------------------------------- components


def ensure_deno(ver: str, root: Path, log=_print) -> Path:
    if p := find("deno", ver):
        return p / "deno"
    log(f"deno: downloading {ver}")
    target = "aarch64-unknown-linux-gnu" if ARM else "x86_64-unknown-linux-gnu"
    name = f"deno-{target}.zip"
    d = _fresh(root, "deno", ver)
    with tempfile.TemporaryDirectory() as tmp:
        z = Path(tmp) / name
        fetch(f"{DENO_BASE}release/v{ver}/{name}", z)
        want = fetch(f"{DENO_BASE}release/v{ver}/{name}.sha256sum").decode().split()[0]
        if sha256(z) != want:
            raise RuntimeError("deno checksum mismatch")
        d.mkdir()
        with zipfile.ZipFile(z) as zf:
            zf.extract("deno", d)
    (d / "deno").chmod(0o755)
    (d / ".ok").touch()
    return d / "deno"


def latest_deno() -> str:
    return fetch(DENO_BASE + "release-latest.txt").decode().strip().lstrip("v")


def ensure_ffmpeg(current_build: str | None, root: Path, log=_print, force=False) -> str:
    """Return the ffmpeg build to use: the current one while it is younger than
    FFMPEG_MAX_AGE_DAYS, otherwise the newest yt-dlp FFmpeg build."""
    if current_build and not force and (p := find("ffmpeg", current_build)):
        if (time.time() - (p / ".ok").stat().st_mtime) / 86400 < FFMPEG_MAX_AGE_DAYS:
            return current_build
    asset = f"ffmpeg-master-latest-{'linuxarm64' if ARM else 'linux64'}-gpl.tar.xz"
    sums = fetch(FFMPEG_BASE + "checksums.sha256").decode()
    sha = next(l.split()[0] for l in sums.splitlines() if l.endswith(asset))
    build = sha[:12]
    if find("ffmpeg", build):
        return build
    log(f"ffmpeg: downloading build {build}")
    d = _fresh(root, "ffmpeg", build)
    with tempfile.TemporaryDirectory() as tmp:
        tar = Path(tmp) / asset
        fetch(FFMPEG_BASE + asset, tar)
        if sha256(tar) != sha:
            raise RuntimeError("ffmpeg checksum mismatch")
        with tarfile.open(tar) as t:
            t.extractall(Path(tmp) / "x", filter="data")
        src = next((Path(tmp) / "x").glob("*/bin"))
        (d / "bin").mkdir(parents=True)
        for tool in ("ffmpeg", "ffprobe"):  # skip ffplay (~180 MB, unused)
            shutil.move(str(src / tool), d / "bin" / tool)
    (d / ".ok").touch()
    return build


def make_readable(top: Path) -> None:
    """Give group and others read (and search/execute where the owner has it)
    on everything under top. npm tarballs keep their own modes, and some ship
    files as 0604: unreadable when the container runs as `-u 1000`, which
    puts the process in group root (gid 0) and so gets no access."""
    def fix(p: str, extra: int) -> None:
        mode = os.lstat(p).st_mode
        want = mode | extra | (0o011 if mode & 0o100 else 0)
        if want != mode:
            os.chmod(p, want & 0o7777)
    fix(str(top), 0o044)
    for dirpath, dirnames, filenames in os.walk(top):
        for n in dirnames:
            fix(os.path.join(dirpath, n), 0o044)
        for n in filenames:
            p = os.path.join(dirpath, n)
            if not os.path.islink(p):
                fix(p, 0o044)


def ensure_provider(ver: str, deno_ver: str, deno: Path, root: Path, log=_print) -> Path:
    """The bgutil server at `ver`, with deps installed by that exact Deno."""
    name = f"{ver}-deno{deno_ver}"
    if p := find("provider", name):
        return p
    log(f"provider: building {ver} with deno {deno_ver}")
    d = _fresh(root, "provider", name)
    with tempfile.TemporaryDirectory() as tmp:
        tgz = Path(tmp) / "src.tar.gz"
        fetch(f"https://github.com/{PROVIDER_REPO}/archive/refs/tags/{ver}.tar.gz", tgz)
        with tarfile.open(tgz) as t:
            t.extractall(Path(tmp) / "src", filter="data")
        shutil.move(str(next((Path(tmp) / "src").glob("*/server"))), d)
    # Drop devDependencies (TypeScript, swc, eslint...: ~130 MB the server
    # doesn't need). Everything left is still resolved from deno.lock.
    pkg = json.loads((d / "package.json").read_text())
    pkg.pop("devDependencies", None)
    (d / "package.json").write_text(json.dumps(pkg, indent=2))
    env = {"DENO_DIR": str(d / ".deno"), "DENO_NO_UPDATE_CHECK": "1", "NO_COLOR": "1"}
    try:
        sh([deno, "install"], cwd=d, env=env, log=log)
        sh([deno, "cache", "src/main.ts"], cwd=d, env=env, log=log)
        make_readable(d)
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    (d / ".ok").touch()
    return d


# ------------------------------------------------------------------ build


def pip_versions(venv: Path) -> dict[str, str]:
    out = sh([venv / "bin" / "python", "-m", "pip", "freeze"], check=False)
    return dict(sorted((n.lower(), v) for n, _, v in (l.partition("==") for l in out.splitlines())
                       if n.lower() in PIP_PKGS))


def build(root: Path, name: str, current: Toolchain | None, log=_print,
          force_ffmpeg: bool = False) -> Toolchain:
    """Build a complete toolchain at root/toolchains/<name> from the newest
    versions. Components that can't be updated right now (e.g. a download
    fails) are carried over from `current`."""
    # Built in place: venv scripts hard-code their absolute path, so the venv
    # can't be moved afterwards. The manifest is written last, and load()
    # ignores a directory without one.
    work = root / "toolchains" / name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        venv = work / "venv"
        sh([sys.executable, "-m", "venv", venv], log=log)
        spec = "yt-dlp[default]>=2025.1.1.dev0" if CHANNEL == "nightly" else "yt-dlp[default]"
        # The pre-release specifier enables nightlies for yt-dlp only. yt-dlp
        # pins its exact yt-dlp-ejs, so ejs follows yt-dlp.
        sh([venv / "bin" / "python", "-m", "pip", "install", "-q", "--no-cache-dir",
            "--disable-pip-version-check", spec, "bgutil-ytdlp-pot-provider"], log=log)
        pip = pip_versions(venv)
        plugin = pip["bgutil-ytdlp-pot-provider"]

        try:
            deno_ver = latest_deno()
            deno = ensure_deno(deno_ver, root, log)
        except Exception as e:  # noqa: BLE001
            if not current:
                raise
            log(f"deno: keeping {current.manifest['deno']} ({e})")
            deno_ver, deno = current.manifest["deno"], (current.bin / "deno").resolve()

        try:
            ffmpeg = ensure_ffmpeg(current and current.manifest["ffmpeg"], root, log,
                                   force=force_ffmpeg)
        except Exception as e:  # noqa: BLE001
            if not current:
                raise
            log(f"ffmpeg: keeping {current.manifest['ffmpeg']} ({e})")
            ffmpeg = current.manifest["ffmpeg"]

        provider_dir = ensure_provider(plugin, deno_ver, deno, root, log)

        b = work / "bin"
        b.mkdir()
        (b / "yt-dlp").symlink_to(venv / "bin" / "yt-dlp")
        (b / "deno").symlink_to(deno)
        for tool in ("ffmpeg", "ffprobe"):
            (b / tool).symlink_to(find("ffmpeg", ffmpeg) / "bin" / tool)

        (work / "toolchain.json").write_text(json.dumps({
            "id": name,
            "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "python": PY,
            "channel": CHANNEL,
            "pip": pip,
            "provider": plugin,
            "provider_dir": str(provider_dir),
            "deno": deno_ver,
            "ffmpeg": ffmpeg,
        }, indent=2))
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    tc = load(work)
    if not tc:
        raise RuntimeError("built toolchain failed to load")
    return tc


def stage(current: Toolchain, log=_print) -> Toolchain:
    name = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return build(DATA_ROOT, name, current, log)


def discard(tc: Toolchain) -> None:
    if tc.path.is_relative_to(DATA_ROOT):
        shutil.rmtree(tc.path, ignore_errors=True)


def prune(keep: list[Toolchain]) -> None:
    """Delete data-volume toolchains and store entries nothing in `keep` uses."""
    keep_paths = {tc.path for tc in keep}
    tcs = DATA_ROOT / "toolchains"
    for d in tcs.iterdir() if tcs.exists() else []:
        if d not in keep_paths:
            shutil.rmtree(d, ignore_errors=True)
    used = set()
    for tc in keep:
        for link in tc.bin.iterdir():
            used.add(link.resolve())
        used.add(tc.provider_dir)
    store = DATA_ROOT / "store"
    for kind in ("deno", "ffmpeg", "provider"):
        for d in (store / kind).iterdir() if (store / kind).exists() else []:
            if not any(u == d or u.is_relative_to(d) for u in used):
                shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- testing


def provider_version(port: int) -> str | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ping", timeout=3) as r:
            return json.loads(r.read()).get("version")
    except Exception:  # noqa: BLE001
        return None


def selftest(tc: Toolchain, port: int, log=_print, extra_args: list[str] = ()) -> bool:
    """Real download through this toolchain and its provider instance."""
    server = provider_version(port)
    if server != tc.plugin_version:
        log(f"self-test {tc.id}: plugin {tc.plugin_version} != provider {server}")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        p = subprocess.run(
            [*tc.ytdlp(port), *extra_args, "-v", "--no-playlist",
             "-f", "bv*[height<=360]+ba/b[height<=360]/b", "--merge-output-format", "mp4",
             "-o", f"{tmp}/t.%(ext)s", "--", TEST_URL],
            env=tc.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            timeout=300)
        ok = p.returncode == 0 and any(Path(tmp).glob("t.*"))
    if not ok:
        errors = [l for l in p.stdout.splitlines() if "ERROR" in l][-3:]
        log(f"self-test {tc.id}: download failed: {' | '.join(errors) or p.returncode}")
    elif "bgutil:http" not in p.stdout:
        log(f"self-test {tc.id}: download worked but the bgutil provider was not loaded")
        ok = False
    log(f"self-test {tc.id}: {'passed' if ok else 'FAILED'}")
    return ok


# ------------------------------------------------------------------- bake


if __name__ == "__main__" and sys.argv[1:] == ["bake"]:
    tc = build(BAKED_ROOT, "baked", None, force_ffmpeg=True)
    make_readable(BAKED_ROOT)  # the image may run as any uid/gid
    print(f"baked {tc}")
