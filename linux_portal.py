"""Wayland screenshots through the desktop portal (used only by actions.py).

On Wayland, normal programs can't read the screen; mss gets a black image.
The supported route is xdg-desktop-portal's Screenshot API over D-Bus. GNOME
shows a permission dialog the first time; after you click "Allow" it remembers
the choice, so later screenshots happen silently in about half a second.

The portal saves the capture to a file (usually in ~/Pictures). We load it
into memory and delete the file straight away.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import unquote, urlparse

from jeepney import DBusAddress, MatchRule, message_bus, new_method_call
from jeepney.io.blocking import Proxy, open_dbus_connection
from PIL import Image

PORTAL_TIMEOUT_SECONDS = 30

_PORTAL = DBusAddress(
    "/org/freedesktop/portal/desktop",
    bus_name="org.freedesktop.portal.Desktop",
    interface="org.freedesktop.portal.Screenshot",
)


class PortalError(Exception):
    """The portal refused or failed. The message is shown to the user."""


def is_wayland_session() -> bool:
    """True when the desktop is running Wayland (GNOME, KDE, ... on modern distros).

    Services started at login may not have the usual variables, so we also
    look for a Wayland socket in the user's runtime folder.
    """
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" or os.environ.get("WAYLAND_DISPLAY"):
        return True
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    return any(runtime_dir.glob("wayland-[0-9]"))


def capture_screen() -> Image.Image:
    """Take a full-desktop screenshot via the portal and return it as an RGB image."""
    path = _request_screenshot_file()
    try:
        with Image.open(path) as image:
            return image.convert("RGB")
    finally:
        path.unlink(missing_ok=True)


def _request_screenshot_file() -> Path:
    """Ask the portal for a screenshot and return the file it saved."""
    token = f"phonepilot_{secrets.token_hex(6)}"
    try:
        with open_dbus_connection(bus="SESSION") as conn:
            # The portal answers with a Response signal on a path derived from our bus name.
            sender = (conn.unique_name or "").lstrip(":").replace(".", "_")
            rule = MatchRule(
                type="signal",
                interface="org.freedesktop.portal.Request",
                member="Response",
                path=f"/org/freedesktop/portal/desktop/request/{sender}/{token}",
            )
            Proxy(message_bus, conn).AddMatch(rule)
            with conn.filter(rule) as queue:
                options = {"handle_token": ("s", token), "interactive": ("b", False)}
                conn.send_and_get_reply(
                    new_method_call(_PORTAL, "Screenshot", "sa{sv}", ("", options))
                )
                signal = conn.recv_until_filtered(queue, timeout=PORTAL_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise PortalError(
            "The screenshot permission dialog is waiting on the laptop. "
            "Click \"Allow\" there once and try again."
        ) from exc
    except (OSError, KeyError) as exc:
        raise PortalError(f"Couldn't reach the desktop screenshot service ({exc}).") from exc

    code, results = signal.body
    if code == 1:
        raise PortalError(
            "The laptop refused the screenshot. Run /screenshot again and click "
            "\"Allow\" on the laptop's dialog."
        )
    if code != 0 or "uri" not in results:
        raise PortalError("The desktop screenshot service failed.")
    return Path(unquote(urlparse(results["uri"][1]).path))


# =========================================================================== #
# Screen-cast stream (no flashing)
# =========================================================================== #
# The Screenshot portal above makes GNOME flash the screen on every picture,
# which blinks constantly in the live view. The ScreenCast portal instead
# gives a continuous PipeWire video stream (like sharing your screen in a video
# call): no flash, more frames, less work. GStreamer turns it into JPEG frames.
#
# The first time, GNOME asks on the laptop which screen to share. We ask it to
# remember the choice (persist_mode=2) and save the restore token, so later
# starts are silent. While streaming, GNOME shows a "screen is being shared"
# icon in the top bar.
import logging  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections import deque  # noqa: E402
from io import BytesIO  # noqa: E402

_log = logging.getLogger("phonepilot.screencast")

_SCREENCAST = DBusAddress(
    "/org/freedesktop/portal/desktop",
    bus_name="org.freedesktop.portal.Desktop",
    interface="org.freedesktop.portal.ScreenCast",
)
_SESSION_INTERFACE = "org.freedesktop.portal.Session"
_SOURCE_MONITOR = 1
_CURSOR_EMBEDDED = 2
_PERSIST_UNTIL_REVOKED = 2


def _portal_request(conn, address: DBusAddress, method: str, signature: str, args: tuple,
                    options: dict, timeout: float) -> tuple[int, dict]:
    """Call a portal method that answers through a Request/Response signal."""
    token = f"phonepilot_{secrets.token_hex(6)}"
    options = {**options, "handle_token": ("s", token)}
    sender = (conn.unique_name or "").lstrip(":").replace(".", "_")
    rule = MatchRule(
        type="signal",
        interface="org.freedesktop.portal.Request",
        member="Response",
        path=f"/org/freedesktop/portal/desktop/request/{sender}/{token}",
    )
    Proxy(message_bus, conn).AddMatch(rule)
    with conn.filter(rule) as queue:
        conn.send_and_get_reply(new_method_call(address, method, signature, (*args, options)))
        signal = conn.recv_until_filtered(queue, timeout=timeout)
    code, results = signal.body
    return code, results


def _split_jpegs(buffer: bytearray) -> list[bytes]:
    """Cut complete JPEG images off the front of `buffer` (removing them from it)."""
    frames: list[bytes] = []
    while True:
        start = buffer.find(b"\xff\xd8")
        if start < 0:
            buffer.clear()
            return frames
        if start:
            del buffer[:start]
        end = _jpeg_end(buffer)
        if end is None:          # not complete yet; wait for more data
            return frames
        if end < 0:              # corrupt; skip this SOI and resync
            del buffer[:2]
            continue
        frames.append(bytes(buffer[:end]))
        del buffer[:end]


def _jpeg_end(buf: bytearray) -> int | None:
    """Length of the JPEG at the start of buf, None if incomplete, -1 if corrupt.

    Walks the structure instead of searching for FF D9, so those bytes inside a
    header table can't cut an image short.
    """
    i = 2
    while True:  # header segments (FF xx + 2-byte length) until Start Of Scan
        if i + 4 > len(buf):
            return None
        if buf[i] != 0xFF:
            return -1
        marker = buf[i + 1]
        if marker == 0xFF:       # padding byte
            i += 1
            continue
        i += 2 + int.from_bytes(buf[i + 2:i + 4], "big")
        if marker == 0xDA:
            break
    while True:  # image data: FF is followed by 00 or a restart marker, until FF D9
        j = buf.find(b"\xff", i)
        if j < 0 or j + 1 >= len(buf):
            return None
        if buf[j + 1] == 0xD9:
            return j + 2
        i = j + 2


class ScreenCast:
    """A running screen-cast of one monitor, keeping the latest frame as JPEG bytes."""

    def __init__(self, token_file: Path, max_fps: int = 5) -> None:
        self.token_file = token_file
        self.max_fps = max_fps
        self._conn = None
        self._session: str | None = None
        self._fd: int | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._latest: bytes | None = None
        self._latest_at = 0.0
        self._lock = threading.Lock()
        self._errors: deque[str] = deque(maxlen=20)

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self._latest

    def latest_image(self, max_width: int | None = None) -> Image.Image | None:
        """Decode the newest frame. With max_width, JPEG decodes at 1/2, 1/4… size
        directly when that's still wide enough, which is many times faster."""
        jpeg = self.latest_jpeg()
        if jpeg is None:
            return None
        with Image.open(BytesIO(jpeg)) as image:
            if max_width:
                image.draft("RGB", (max_width, max(1, round(max_width * image.height / image.width))))
            return image.convert("RGB")

    # --------------------------------------------------------------- start
    def start(self, dialog_timeout: float = 180.0) -> None:
        """Open the portal session (may show GNOME's dialog) and start streaming.

        Blocking; run it in a thread. Raises PortalError if it can't stream.
        """
        conn = open_dbus_connection(bus="SESSION", enable_fds=True)
        try:
            node_id = self._open_session(conn, dialog_timeout)
            reply = conn.send_and_get_reply(
                new_method_call(_SCREENCAST, "OpenPipeWireRemote", "oa{sv}", (self._session, {}))
            )
            self._fd = reply.body[0].to_raw_fd()
        except TimeoutError as exc:
            conn.close()
            raise PortalError("Nobody answered the screen-sharing dialog on the laptop.") from exc
        except (OSError, KeyError, IndexError) as exc:
            conn.close()
            raise PortalError(f"Screen sharing isn't available ({exc}).") from exc
        except PortalError:
            conn.close()
            raise
        self._conn = conn
        self._start_gstreamer(node_id)

    def _open_session(self, conn, dialog_timeout: float) -> int:
        code, results = _portal_request(
            conn, _SCREENCAST, "CreateSession", "a{sv}", (),
            {"session_handle_token": ("s", f"phonepilot_{secrets.token_hex(6)}")}, 30,
        )
        if code != 0:
            raise PortalError("The desktop refused to start screen sharing.")
        self._session = str(results["session_handle"][1])

        options = {
            "types": ("u", _SOURCE_MONITOR),
            "multiple": ("b", False),
            "cursor_mode": ("u", _CURSOR_EMBEDDED),
            "persist_mode": ("u", _PERSIST_UNTIL_REVOKED),
        }
        token = self._read_token()
        if token:
            options["restore_token"] = ("s", token)
        code, _ = _portal_request(conn, _SCREENCAST, "SelectSources", "oa{sv}", (self._session,), options, 30)
        if code != 0:
            raise PortalError("The desktop refused the screen-sharing options.")

        code, results = _portal_request(conn, _SCREENCAST, "Start", "osa{sv}", (self._session, ""), {}, dialog_timeout)
        if code == 1:
            raise PortalError("Screen sharing was cancelled on the laptop.")
        if code != 0:
            raise PortalError("Screen sharing failed to start.")
        new_token = results.get("restore_token", (None, None))[1]
        if new_token:
            self._save_token(str(new_token))
        streams = results["streams"][1]
        return int(streams[0][0])

    def _start_gstreamer(self, node_id: int) -> None:
        assert self._fd is not None
        command = [
            "gst-launch-1.0", "-q",
            "pipewiresrc", f"fd={self._fd}", f"path={node_id}", "do-timestamp=true",
            # Exactly max_fps pictures a second, whatever the screen does. Unlimited,
            # GNOME can send ~50/s, and encoding those would waste a CPU core.
            "!", "videorate", "!", f"video/x-raw,framerate={self.max_fps}/1",
            "!", "videoconvert",
            "!", "jpegenc", "quality=85",
            "!", "fdsink", "fd=1", "sync=false",
        ]
        try:
            self._process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(self._fd,), start_new_session=True,
            )
        except OSError as exc:
            self.stop()
            raise PortalError(f"GStreamer isn't installed ({exc}).") from exc
        threading.Thread(target=self._read_frames, name="screencast-frames", daemon=True).start()
        threading.Thread(target=self._read_errors, name="screencast-errors", daemon=True).start()

        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and self.latest_jpeg() is None:
            if not self.running:
                break
            time.sleep(0.05)
        if self.latest_jpeg() is None:
            details = " ".join(self._errors)[-300:]
            self.stop()
            raise PortalError(f"Screen sharing started but sent no picture. {details}".strip())
        _log.info("Screen sharing stream running (PipeWire node %s)", node_id)

    def _read_frames(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        buffer = bytearray()
        stdout = self._process.stdout
        while True:
            chunk = stdout.read1(1 << 16)
            if not chunk:
                break
            buffer += chunk
            frames = _split_jpegs(buffer)
            if frames:
                with self._lock:
                    self._latest, self._latest_at = frames[-1], time.monotonic()
        _log.info("Screen sharing stream ended")

    def _read_errors(self) -> None:
        assert self._process is not None and self._process.stderr is not None
        for line in self._process.stderr:
            self._errors.append(line.decode(errors="replace").strip())

    # ---------------------------------------------------------------- stop
    def stop(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._process = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._conn is not None:
            if self._session:
                session = DBusAddress(self._session, bus_name="org.freedesktop.portal.Desktop",
                                      interface=_SESSION_INTERFACE)
                try:
                    self._conn.send(new_method_call(session, "Close"))
                except OSError:
                    pass
            self._conn.close()
            self._conn = None
        with self._lock:
            self._latest = None

    # --------------------------------------------------------------- token
    def _read_token(self) -> str:
        try:
            return self.token_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _save_token(self, token: str) -> None:
        try:
            fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(token)
        except OSError as exc:
            _log.warning("Couldn't save the screen-sharing token: %s", exc)
