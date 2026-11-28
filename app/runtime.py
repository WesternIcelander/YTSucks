"""Runs yt-dlp against the active toolchain, and swaps in updates without
interrupting anything.

- Every yt-dlp run borrows the active toolchain for its whole lifetime and
  talks to that toolchain's own PO token provider instance.
- An update builds a new toolchain next to the active one, starts a second
  provider instance for it on another port, and self-tests it there. Only if
  that passes does it become active. New runs use it immediately; runs still
  using the old toolchain finish on it, and its provider stops once the last
  one ends.
- Each yt-dlp run gets a private copy of cookies.txt (see cookies.py).
"""

import asyncio
import contextlib
import datetime as dt
import json
import logging
from pathlib import Path

import toolchain
from cookies import CookieJar

log = logging.getLogger("uvicorn.error")

PORTS = range(4416, 4432)
STREAM_LIMIT = 64 * 1024 * 1024  # yt-dlp -J prints the whole info dict as one line
# Only sites yt-dlp has a dedicated extractor for. The generic extractor
# (which scrapes any web page for media) is never used.
YTDLP_POLICY = ("--use-extractors", "default,-generic")


class Provider:
    def __init__(self, tc: toolchain.Toolchain, port: int):
        self.tc, self.port = tc, port
        self.proc: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.ready = asyncio.Event()
        self.stopping = False


class Runtime:
    def __init__(self, cookies: CookieJar, state_dir: Path):
        self.cookies = cookies
        self.state_dir = state_dir
        self.active = toolchain.active()
        self.providers: dict[str, Provider] = {}
        self.toolchains: dict[str, toolchain.Toolchain] = {self.active.id: self.active}
        self.users: dict[str, int] = {}
        self.staging: str | None = None
        self.update_lock = asyncio.Lock()

    # ----------------------------------------------------------- providers

    async def provider_port(self, tc: toolchain.Toolchain) -> int:
        """Port of tc's provider instance, starting it if needed."""
        p = self.providers.get(tc.id)
        if not p:
            used = {x.port for x in self.providers.values()}
            port = next(x for x in PORTS if x not in used)
            p = self.providers[tc.id] = Provider(tc, port)
            p.task = asyncio.create_task(self._supervise(p))
        try:
            await asyncio.wait_for(p.ready.wait(), 90)
        except asyncio.TimeoutError:
            raise RuntimeError(f"PO token provider for {tc.id} did not start") from None
        return p.port

    async def _supervise(self, p: Provider) -> None:
        while not p.stopping:
            p.proc = await asyncio.create_subprocess_exec(
                *p.tc.provider_cmd(p.port), cwd=p.tc.provider_dir, env=p.tc.provider_env(),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            asyncio.create_task(self._wait_ready(p))
            assert p.proc.stdout
            async for line in p.proc.stdout:
                log.info("[pot %s:%s] %s", p.tc.id, p.port, line.decode(errors="replace").rstrip())
            rc = await p.proc.wait()
            if not p.stopping:
                log.warning("PO token provider %s exited (%s); restarting", p.tc.id, rc)
                await asyncio.sleep(1)

    async def _wait_ready(self, p: Provider) -> None:
        for _ in range(360):
            if await asyncio.to_thread(toolchain.provider_version, p.port):
                p.ready.set()
                return
            if p.stopping:
                return
            await asyncio.sleep(0.25)

    async def _stop_provider(self, tc_id: str) -> None:
        p = self.providers.pop(tc_id, None)
        if not p:
            return
        p.stopping = True
        if p.proc and p.proc.returncode is None:
            p.proc.terminate()
        if p.task:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(p.task, 10)
        log.info("PO token provider %s stopped", tc_id)

    def _retire_if_idle(self, tc_id: str) -> None:
        if tc_id != self.active.id and tc_id != self.staging and not self.users.get(tc_id):
            self.toolchains.pop(tc_id, None)
            asyncio.create_task(self._stop_provider(tc_id))

    # ----------------------------------------------------------- running

    @contextlib.asynccontextmanager
    async def use(self, tc: toolchain.Toolchain | None = None):
        """Borrow a toolchain (the active one by default) and its provider port."""
        tc = tc or self.active
        self.users[tc.id] = self.users.get(tc.id, 0) + 1
        try:
            yield tc, await self.provider_port(tc)
        finally:
            self.users[tc.id] -= 1
            self._retire_if_idle(tc.id)

    async def identify(self, urls: list[str]) -> list[dict]:
        """Offline extractor + video ID for each URL (see identify.py). Uses the
        active toolchain's yt_dlp but not its PO token provider."""
        tc = self.active
        self.users[tc.id] = self.users.get(tc.id, 0) + 1
        try:
            proc = await asyncio.create_subprocess_exec(
                str(tc.path / "venv" / "bin" / "python"), "-I", str(Path(__file__).with_name("identify.py")),
                *urls, env=tc.env(), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), 30)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
            if proc.returncode != 0:
                raise RuntimeError(f"identify failed: {err.decode(errors='replace')[-300:]}")
            return json.loads(out)
        finally:
            self.users[tc.id] -= 1
            self._retire_if_idle(tc.id)

    @contextlib.asynccontextmanager
    async def ytdlp(self, *args: str):
        """Run yt-dlp (stdout+stderr merged) on the active toolchain with a
        private cookie copy. Kills it if the caller leaves early."""
        async with self.use() as (tc, port):
            call = await asyncio.to_thread(self.cookies.open)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *tc.ytdlp(port), *YTDLP_POLICY, *(call.args if call else []), *args,
                    env=tc.env(), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT, limit=STREAM_LIMIT)
                try:
                    yield proc
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
            finally:
                if call:
                    await asyncio.to_thread(call.close)

    # ----------------------------------------------------------- updates

    async def _selftest(self, tc: toolchain.Toolchain, logf) -> bool:
        try:
            async with self.use(tc) as (_, port):
                call = await asyncio.to_thread(self.cookies.open)
                try:
                    return await asyncio.to_thread(
                        toolchain.selftest, tc, port, logf, call.args if call else [])
                finally:
                    if call:
                        await asyncio.to_thread(call.close)
        except Exception as e:  # noqa: BLE001
            logf(f"self-test {tc.id}: {e}")
            return False

    def _activate(self, tc: toolchain.Toolchain) -> None:
        old = self.active
        self.active = tc
        toolchain.set_active(tc)
        log.info("update: now using %r", tc)
        self._retire_if_idle(old.id)

    async def update(self) -> dict:
        async with self.update_lock:
            lines: list[str] = []

            def logf(msg: str) -> None:
                log.info("update: %s", msg)
                lines.append(f"{dt.datetime.now().astimezone().isoformat(timespec='seconds')} {msg}")

            before = self.active
            logf(f"active: {before!r}")
            try:
                staged = await asyncio.to_thread(toolchain.stage, before, logf)
            except Exception as e:  # noqa: BLE001
                logf(f"staging failed: {e}")
                staged = None
            if staged and staged.components() == before.components():
                logf("already up to date")
                await asyncio.to_thread(toolchain.discard, staged)
                staged = None

            if staged is None:
                result = "up_to_date" if await self._selftest(before, logf) else "failing"
            else:
                logf(f"staged: {staged!r}")
                self.staging = staged.id
                self.toolchains[staged.id] = staged
                try:
                    if await self._selftest(staged, logf):
                        self._activate(staged)
                        result = "updated"
                    elif await self._selftest(before, logf):
                        logf("new toolchain rejected; keeping the current one")
                        result = "rejected"
                    else:
                        logf("current toolchain fails too (YouTube probably changed "
                             "something); switching to the newest anyway")
                        self._activate(staged)
                        result = "failing"
                finally:
                    self.staging = None
                    self._retire_if_idle(staged.id)
                if result == "rejected":
                    await self._stop_provider(staged.id)
                    await asyncio.to_thread(toolchain.discard, staged)

            in_use = [self.active, *self.toolchains.values()]
            await asyncio.to_thread(toolchain.prune, in_use)
            summary = {
                "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "result": result,
                "previous": before.manifest,
                "active": self.active.manifest,
                "log": lines,
            }
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / "update.json").write_text(json.dumps(summary, indent=2))
            logf(f"result: {result}")
            return summary

    def status(self) -> dict:
        return {
            "active": self.active.manifest,
            "providers": [{"toolchain": tc_id, "port": p.port, "ready": p.ready.is_set(),
                           "in_use": self.users.get(tc_id, 0)}
                          for tc_id, p in self.providers.items()],
            "updating": self.update_lock.locked(),
            "staging": self.staging,
        }
