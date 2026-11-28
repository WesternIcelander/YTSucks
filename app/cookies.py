"""Share one cookies.txt between concurrent yt-dlp processes.

yt-dlp loads its cookie jar at start and rewrites the whole file on exit, so
parallel runs against one file lose each other's refreshed cookies (last
writer wins) and can read a half-written file. Instead:

- open():  under a lock, copy the master file to a private 0600 file and
           remember its parsed contents. yt-dlp only ever sees the copy.
- close(): under the lock, re-read the master as it is *now* and apply only
           this call's own changes (added, changed and removed cookies, keyed
           by domain/path/name). Changes other calls merged meanwhile stay;
           if two calls changed the same cookie, the later merge wins. The
           master is replaced atomically and only if something changed. The
           private copy is always deleted.

If the private copy no longer parses, or the master isn't writable, nothing
is merged. Cookie values are never logged. The lock is per process; the app
is the only writer of the master.
"""

import logging
import os
import tempfile
import threading
import uuid
from pathlib import Path

log = logging.getLogger("uvicorn.error")

Key = tuple[str, str, str]


def _key_and_norm(line: str) -> tuple[Key, tuple]:
    f = line.split("\t")
    if len(f) != 7:
        raise ValueError("not a Netscape cookie line")
    domain, sub, path, secure, expires, name, value = f
    bare = domain.removeprefix("#HttpOnly_")
    norm = (domain, sub.upper(), path, secure.upper(), expires.strip() or "0", name, value)
    return (bare, path, name), norm


def parse(text: str) -> tuple[list[str], dict[Key, tuple[str, tuple]]]:
    """-> (comment/header lines, {key: (original line, normalized fields)})"""
    header, cookies = [], {}
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            header.append(line)
            continue
        key, norm = _key_and_norm(line)
        cookies[key] = (line, norm)
    return header, cookies


def render(header: list[str], cookies: dict[Key, tuple[str, tuple]]) -> str:
    head = header or ["# Netscape HTTP Cookie File"]
    return "\n".join([*head, "", *(line for line, _ in cookies.values())]) + "\n"


class CookieJar:
    def __init__(self, master: Path, scratch: Path):
        self.master = master
        self.scratch = scratch
        self.lock = threading.Lock()
        self._warned_readonly = False

    def open(self) -> "CookieCall | None":
        """A private copy for one yt-dlp run, or None if there's no cookie file."""
        with self.lock:
            if not self.master.is_file():
                return None
            text = self.master.read_text(errors="replace")
            try:
                start = parse(text)[1]
            except ValueError:
                log.warning("cookies: %s is not a valid Netscape cookie file; ignoring it",
                            self.master)
                return None
            self.scratch.mkdir(parents=True, exist_ok=True)
            private = self.scratch / f"cookies-{uuid.uuid4().hex}.txt"
            fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(text)
        return CookieCall(self, private, start)

    def _merge(self, call: "CookieCall") -> None:
        try:
            after = parse(call.path.read_text(errors="replace"))[1]
        except (OSError, ValueError):
            log.warning("cookies: a yt-dlp run left an unreadable cookie file; not merging it")
            return
        start = call.start
        changed = {k: v for k, v in after.items() if k not in start or start[k][1] != v[1]}
        removed = [k for k in start if k not in after]
        if not changed and not removed:
            return

        with self.lock:
            real = self.master.resolve()
            if not os.access(real, os.W_OK) or not os.access(real.parent, os.W_OK):
                if not self._warned_readonly:
                    log.warning("cookies: %s is read-only; refreshed cookies are not saved", real)
                    self._warned_readonly = True
                return
            try:
                header, current = parse(real.read_text(errors="replace"))
            except (OSError, ValueError):
                log.warning("cookies: %s became unreadable; not merging", real)
                return
            current.update(changed)
            for k in removed:
                current.pop(k, None)
            mode = real.stat().st_mode & 0o777
            fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=".cookies-", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(render(header, current))
                os.chmod(tmp, mode)
                os.replace(tmp, real)
            except OSError:
                Path(tmp).unlink(missing_ok=True)
                raise


class CookieCall:
    def __init__(self, jar: CookieJar, path: Path, start: dict):
        self.jar, self.path, self.start = jar, path, start

    @property
    def args(self) -> list[str]:
        return ["--cookies", str(self.path)]

    def close(self) -> None:
        try:
            self.jar._merge(self)
        except Exception as e:  # noqa: BLE001
            log.warning("cookies: merge failed: %s", type(e).__name__)
        finally:
            self.path.unlink(missing_ok=True)
