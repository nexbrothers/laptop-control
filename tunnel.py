"""Give the local live-screen server a public HTTPS address.

Telegram Mini Apps must be served over HTTPS. Cloudflare's free "quick tunnel"
(`cloudflared tunnel --url http://127.0.0.1:PORT`) provides one without an
account: it prints a random https://<words>.trycloudflare.com address that
forwards to the laptop. The address changes every time PhonePilot starts; the
bot sends you the new one automatically.

The connection is encrypted between your phone and Cloudflare, and between
Cloudflare and your laptop. Cloudflare's servers sit in the middle.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path

import aiohttp

log = logging.getLogger("phonepilot.tunnel")

_URL = re.compile(rb"https://[a-z0-9-]+\.trycloudflare\.com")
START_TIMEOUT_SECONDS = 45
DNS_SETTLE_SECONDS = 10         # don't look the new name up before this
REACHABLE_TIMEOUT_SECONDS = 40  # then keep checking for up to this long


def find_cloudflared() -> str | None:
    """Path to the cloudflared program, also checking ~/.local/bin."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for candidate in (Path.home() / ".local/bin/cloudflared", Path("/usr/local/bin/cloudflared")):
        if candidate.is_file():
            return str(candidate)
    return None


class QuickTunnel:
    """A running `cloudflared` quick tunnel."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.url: str | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._drain: asyncio.Task[None] | None = None

    async def start(self) -> str:
        """Start the tunnel and return its https:// address. Raises RuntimeError on failure."""
        program = find_cloudflared()
        if program is None:
            raise RuntimeError("cloudflared is not installed (see README: Live screen).")
        self._process = await asyncio.create_subprocess_exec(
            program, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            self.url = await asyncio.wait_for(self._read_url(), START_TIMEOUT_SECONDS)
        except (asyncio.TimeoutError, RuntimeError):
            await self.stop()
            raise RuntimeError("cloudflared didn't report a tunnel address in time.") from None
        # Keep reading its output so the pipe never fills up and blocks it.
        self._drain = asyncio.create_task(self._drain_output())
        await self._wait_until_reachable(self.url)
        log.info("Live screen tunnel ready: %s", self.url)
        return self.url

    @staticmethod
    async def _wait_until_reachable(url: str) -> None:
        """Wait until the new address is published, before anyone opens it.

        A brand-new trycloudflare.com name needs a few seconds to appear in DNS.
        Looking it up too early makes resolvers (on the laptop or the phone)
        cache "not found" for a while, so we wait first, then check.
        """
        await asyncio.sleep(DNS_SETTLE_SECONDS)
        deadline = asyncio.get_running_loop().time() + REACHABLE_TIMEOUT_SECONDS
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    async with session.get(url) as response:
                        if response.status < 500:
                            return
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(3)
        log.warning("The tunnel address isn't reachable yet; /live may need a minute.")

    async def _read_url(self) -> str:
        assert self._process is not None and self._process.stderr is not None
        while True:
            line = await self._process.stderr.readline()
            if not line:
                raise RuntimeError("cloudflared exited")
            match = _URL.search(line)
            if match:
                return match.group(0).decode()

    async def _drain_output(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        while await self._process.stderr.readline():
            pass
        if self._process.returncode not in (None, 0):
            log.warning("cloudflared stopped (exit code %s); /live won't work until restart.",
                        self._process.returncode)

    async def stop(self) -> None:
        if self._drain is not None:
            self._drain.cancel()
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), 5)
            except asyncio.TimeoutError:
                self._process.kill()
        self._process = None
