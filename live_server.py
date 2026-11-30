"""Live screen + touch control, served to a Telegram Mini App.

The Mini App (webapp/index.html) opens inside Telegram, connects to /ws and:
  * receives JPEG frames of the primary monitor (flow-controlled: the next
    frame is only sent after the phone has shown the previous one);
  * sends touch input: tap -> click, long-press -> right-click, drag -> scroll,
    plus typed text and key combos.

Security: the page itself is harmless, and nothing happens until the phone
proves who it is. Telegram signs the Mini App's `initData` with the bot token;
we check that signature and that the user is ALLOWED_USER_ID before accepting
any input. The server only listens on 127.0.0.1; the outside world reaches it
through the HTTPS tunnel (tunnel.py).

Like agent.py, this module has no Telegram bot code; it only needs the bot
token (to verify initData) and the TaskRunner (to show and stop AI tasks).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl

from aiohttp import WSMsgType, web

import actions
from agent import TaskRunner
from safety import log_action

log = logging.getLogger("phonepilot.live")

WEBAPP_DIR = Path(__file__).resolve().parent / "webapp"
INIT_DATA_MAX_AGE_SECONDS = 24 * 3600
AUTH_TIMEOUT_SECONDS = 10
ACK_TIMEOUT_SECONDS = 5       # send the next frame anyway if the phone never acked
MIN_FRAME_INTERVAL = 0.12     # seconds; ~8 frames/s at most
REFRESH_AFTER_INPUT = 0.15    # after a tap/key, show the result this soon
UNCHANGED_RESEND_SECONDS = 3  # resend an identical frame at least this often
MAX_SCROLL = 15
MAX_LIVE_TEXT = 2000
MAX_BACKSPACES = 500          # one live-typing edit can delete at most this much
CONFIRM_TIMEOUT_SECONDS = 120

# Ask the bot to start an AI task; returns an error message, or None if it started.
AskHandler = Callable[[str], Awaitable[str | None]]

# Events that control the laptop (paused while an AI task runs).
_INPUT_EVENTS = {"tap", "right", "scroll", "keys", "text", "edit"}

# Frame size/quality presets the phone can choose from.
QUALITY = {"low": (960, 50), "medium": (1280, 60), "high": (1600, 72)}


# --------------------------------------------------------------------------- #
# Telegram Mini App authentication
# --------------------------------------------------------------------------- #
def verify_init_data(init_data: str, bot_token: str, max_age: int = INIT_DATA_MAX_AGE_SECONDS) -> dict[str, Any] | None:
    """Check Telegram's signature on Mini App initData. Returns the user dict, or None.

    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received_hash = fields.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "{}"))
    except (ValueError, json.JSONDecodeError):
        return None
    if time.time() - auth_date > max_age or not isinstance(user, dict):
        return None
    return user


def translate_keys(keys: list[str]) -> list[str]:
    """Turn the page's OS-neutral key names into this laptop's keys.

    "mod" -> Cmd on macOS, Ctrl elsewhere; "close-window" -> Cmd+W / Alt+F4;
    "switch-app" -> Cmd+Tab / Alt+Tab.
    """
    if keys == ["close-window"]:
        return ["command", "w"] if actions.IS_MAC else ["alt", "f4"]
    if keys == ["switch-app"]:
        return ["command", "tab"] if actions.IS_MAC else ["alt", "tab"]
    mod = "command" if actions.IS_MAC else "ctrl"
    return [mod if key == "mod" else key for key in keys]


# --------------------------------------------------------------------------- #
# Server
# --------------------------------------------------------------------------- #
@dataclass
class _Viewer:
    ws: web.WebSocketResponse
    quality: str = "medium"
    frame: actions.Screenshot | None = None  # last frame sent, for mapping taps
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # "send a fresh frame soon"


class LiveServer:
    """aiohttp server for the Mini App page and its WebSocket."""

    def __init__(self, bot_token: str, allowed_user_id: int, runner: TaskRunner, port: int) -> None:
        self.bot_token = bot_token
        self.allowed_user_id = allowed_user_id
        self.runner = runner
        self.port = port
        self._app_runner: web.AppRunner | None = None
        self._viewer: _Viewer | None = None
        # Set by the bot: starts a plain-English AI task typed in the app.
        self.on_ask: AskHandler | None = None
        self._confirms: dict[str, asyncio.Future[bool]] = {}

    # ----------------------------------------------------- used by the bot
    @property
    def has_viewer(self) -> bool:
        return self._viewer is not None and not self._viewer.ws.closed

    async def push(self, text: str) -> None:
        """Show an AI progress message in the app, if it is open."""
        viewer = self._viewer
        if viewer is not None and not viewer.ws.closed:
            try:
                await viewer.ws.send_json({"type": "ai_msg", "text": text})
            except ConnectionResetError:
                pass

    async def ask_confirm(self, question: str) -> bool:
        """Show an Allow/Deny popup in the app and wait for the answer.

        Waits until answered (or cancelled by the caller, e.g. because the same
        question was answered in the chat). If the app closes, it simply keeps
        waiting so the chat question can still decide.
        """
        request_id = secrets.token_hex(6)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._confirms[request_id] = future
        try:
            viewer = self._viewer
            if viewer is not None and not viewer.ws.closed:
                await viewer.ws.send_json({"type": "confirm", "id": request_id, "text": question})
            return await future
        except asyncio.CancelledError:
            viewer = self._viewer
            if viewer is not None and not viewer.ws.closed:
                asyncio.get_running_loop().create_task(
                    viewer.ws.send_json({"type": "confirm_close", "id": request_id})
                )
            raise
        finally:
            self._confirms.pop(request_id, None)

    # ------------------------------------------------------------- lifecycle
    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._websocket)
        return app

    async def start(self) -> None:
        self._app_runner = web.AppRunner(self.build_app(), access_log=None)
        await self._app_runner.setup()
        # Localhost only: the HTTPS tunnel is the single way in from outside.
        await web.TCPSite(self._app_runner, "127.0.0.1", self.port).start()
        log.info("Live screen server listening on http://127.0.0.1:%d", self.port)

    async def stop(self) -> None:
        if self._viewer is not None:
            await self._viewer.ws.close()
        if self._app_runner is not None:
            await self._app_runner.cleanup()
            self._app_runner = None

    # ---------------------------------------------------------------- routes
    async def _index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEBAPP_DIR / "index.html", headers={"Cache-Control": "no-store"})

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024)
        await ws.prepare(request)

        user = await self._authenticate(ws)
        if user is None:
            return ws

        if self._viewer is not None:  # one viewer at a time: newest wins
            await self._viewer.ws.close(code=4000, message=b"Opened somewhere else")
        viewer = _Viewer(ws)
        self._viewer = viewer
        log_action("live", "connect", {"user": user.get("id")}, "ok")

        ready = asyncio.Event()
        ready.set()
        streamer = asyncio.create_task(self._stream(viewer, ready))
        status = asyncio.create_task(self._send_status(viewer))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    event = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "ack":
                    ready.set()
                else:
                    await self._handle_event(viewer, event)
        finally:
            streamer.cancel()
            status.cancel()
            if self._viewer is viewer:
                self._viewer = None
            log_action("live", "disconnect", {}, "ok")
        return ws

    async def _authenticate(self, ws: web.WebSocketResponse) -> dict[str, Any] | None:
        """First message must be {"type": "auth", "initData": "..."} from the allowed user."""
        try:
            msg = await ws.receive(timeout=AUTH_TIMEOUT_SECONDS)
            event = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
        except (asyncio.TimeoutError, json.JSONDecodeError, TypeError):
            event = {}
        user = None
        if isinstance(event, dict) and event.get("type") == "auth":
            user = verify_init_data(str(event.get("initData", "")), self.bot_token)
        if user is None or user.get("id") != self.allowed_user_id:
            log_action("live", "connect", {"user": (user or {}).get("id")}, "REJECTED")
            await ws.send_json({"type": "error", "text": "Not authorised. Open this from your PhonePilot bot."})
            await ws.close(code=4401, message=b"Not authorised")
            return None
        return user

    # ------------------------------------------------------------- streaming
    async def _stream(self, viewer: _Viewer, ready: asyncio.Event) -> None:
        """Capture and send frames, one at a time, only when the phone is ready."""
        last_jpeg: bytes | None = None
        last_raw: bytes | None = None
        last_sent = 0.0
        try:
            while not viewer.ws.closed:
                try:
                    await asyncio.wait_for(ready.wait(), ACK_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                ready.clear()
                viewer.wake.clear()
                started = time.monotonic()
                width, quality = QUALITY.get(viewer.quality, QUALITY["medium"])
                # With screen sharing, identical stream frames need no decoding at all.
                raw = actions.latest_stream_jpeg()
                if raw is not None and raw == last_raw and time.monotonic() - last_sent < UNCHANGED_RESEND_SECONDS:
                    ready.set()
                    await self._pause(viewer, started)
                    continue
                last_raw = raw
                try:
                    shot = await asyncio.to_thread(actions.take_screenshot, width)
                    jpeg = await asyncio.to_thread(shot.to_jpeg, quality)
                except actions.ActionError as exc:
                    await viewer.ws.send_json({"type": "toast", "text": f"⚠️ {exc}"})
                    await asyncio.sleep(3)
                    ready.set()
                    continue
                viewer.frame = shot
                if jpeg == last_jpeg and time.monotonic() - last_sent < UNCHANGED_RESEND_SECONDS:
                    ready.set()  # nothing new to show; don't waste mobile data
                else:
                    await viewer.ws.send_bytes(jpeg)
                    last_jpeg, last_sent = jpeg, time.monotonic()
                await self._pause(viewer, started)
        except (ConnectionResetError, asyncio.CancelledError):
            pass

    @staticmethod
    async def _pause(viewer: _Viewer, started: float) -> None:
        """Wait until the next frame is due, or less if an input just happened."""
        remaining = MIN_FRAME_INTERVAL - (time.monotonic() - started)
        if remaining > 0:
            try:
                await asyncio.wait_for(viewer.wake.wait(), remaining)
            except asyncio.TimeoutError:
                pass

    async def _send_status(self, viewer: _Viewer) -> None:
        """Tell the phone every second whether an AI task is running."""
        try:
            while not viewer.ws.closed:
                info = self.runner.info
                ai = None
                if info is not None:
                    ai = {"name": info.name, "detail": info.detail[:120], "step": info.step,
                          "description": info.step_description}
                await viewer.ws.send_json({"type": "status", "ai": ai})
                await asyncio.sleep(1)
        except (ConnectionResetError, asyncio.CancelledError):
            pass

    # ----------------------------------------------------------------- input
    def _to_screen(self, viewer: _Viewer, event: dict[str, Any]) -> tuple[int, int]:
        """Phone coordinates (0..1 across the picture) -> real screen coordinates."""
        frame = viewer.frame
        if frame is None:
            raise actions.ActionError("No screen picture yet.")
        nx = min(max(float(event["x"]), 0.0), 1.0)
        ny = min(max(float(event["y"]), 0.0), 1.0)
        return frame.to_screen(nx * (frame.width - 1), ny * (frame.height - 1))

    async def _handle_event(self, viewer: _Viewer, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "quality" and event.get("level") in QUALITY:
            viewer.quality = event["level"]
            return
        if kind == "stop":
            stopped = await self.runner.stop()
            log_action("live", "stop", {"task": stopped or "-"}, "ok")
            await viewer.ws.send_json({"type": "toast", "text": f"🛑 Stopped {stopped}." if stopped else "Nothing running."})
            return
        if kind == "confirm_answer":
            future = self._confirms.get(str(event.get("id")))
            if future is not None and not future.done():
                future.set_result(event.get("allowed") is True)
            return
        if kind == "ask":
            await self._handle_ask(viewer, event)
            return
        if kind not in _INPUT_EVENTS:
            return
        if self.runner.is_running:
            await viewer.ws.send_json({"type": "toast", "text": "🤖 The AI is working. Tap Stop first."})
            return
        try:
            result, logged = await self._do_input(viewer, kind, event)
        except (actions.ActionError, KeyError, TypeError, ValueError) as exc:
            log_action("live", kind, {}, f"error: {exc}")
            await viewer.ws.send_json({"type": "toast", "text": f"⚠️ {exc}"})
            return
        log_action("live", kind, logged, "ok")
        await viewer.ws.send_json({"type": "done", "text": result})
        # Show the result of the tap/key quickly instead of waiting for the next frame slot.
        asyncio.get_running_loop().call_later(REFRESH_AFTER_INPUT, viewer.wake.set)

    async def _handle_ask(self, viewer: _Viewer, event: dict[str, Any]) -> None:
        """Start a plain-English AI task typed in the app."""
        task = str(event.get("text", "")).strip()[:MAX_LIVE_TEXT]
        if not task:
            return
        if self.runner.is_running:
            await viewer.ws.send_json({"type": "toast", "text": "🤖 The AI is already working. Tap Stop first."})
            return
        if self.on_ask is None:
            await viewer.ws.send_json({"type": "toast", "text": "⚠️ The AI isn't available here."})
            return
        log_action("live", "ask", {"task": task}, "ok")
        error = await self.on_ask(task)
        if error:
            await viewer.ws.send_json({"type": "toast", "text": f"⚠️ {error}"})

    async def _do_input(self, viewer: _Viewer, kind: str, event: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Run one input event. Returns (result text, params for the log)."""
        # A /stop from earlier leaves the stop flag set; your own taps should still work.
        await asyncio.to_thread(actions.begin_new_task, 1.0)
        if kind in ("tap", "right", "scroll"):
            x, y = self._to_screen(viewer, event)
            if kind == "tap":
                return await asyncio.to_thread(actions.click, x, y), {"x": x, "y": y}
            if kind == "right":
                return await asyncio.to_thread(actions.right_click, x, y), {"x": x, "y": y}
            amount = max(-MAX_SCROLL, min(MAX_SCROLL, int(event["amount"])))
            if amount == 0:
                return "", {}
            await asyncio.to_thread(actions.move_mouse, x, y)
            return await asyncio.to_thread(actions.scroll, amount), {"x": x, "y": y, "amount": amount}
        if kind == "keys":
            keys = translate_keys([str(k) for k in event["keys"]][:5])
            return await asyncio.to_thread(actions.press_keys, keys), {"keys": "+".join(keys)}
        if kind == "edit":
            # Live typing: the phone sends "delete N characters, then type this".
            backspaces = max(0, min(MAX_BACKSPACES, int(event.get("backspace", 0))))
            text = str(event.get("text", ""))[:MAX_LIVE_TEXT]
            if backspaces:
                await asyncio.to_thread(actions.press_repeated, "backspace", backspaces)
            if text:
                await asyncio.to_thread(actions.type_text, text)
            return "", {"deleted": backspaces, "chars": len(text)}
        text = str(event["text"])[:MAX_LIVE_TEXT]
        # Typed text may be a password: only its length goes in the log.
        return await asyncio.to_thread(actions.type_text, text), {"chars": len(text)}
