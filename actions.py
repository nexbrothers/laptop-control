"""Every action PhonePilot can perform on the laptop.

This is the ONLY module that touches the mouse, keyboard, screen or launches
programs. The Telegram bot (and later the AI agent or a WebSocket server) call
these plain, synchronous functions, normally through `asyncio.to_thread` so the
bot stays responsive while an action runs.

Each function either returns a short human-readable result string or raises
`ActionError` with a message that is safe to show to the user.
"""

from __future__ import annotations

import configparser
import functools
import itertools
import logging
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import webbrowser
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable, Iterator, ParamSpec, TypeVar
from urllib.parse import urlparse

from display_setup import prepare_display

# Must run before pyautogui is imported: it connects to the display on import.
prepare_display()

import mss  # noqa: E402
import mss.exception  # noqa: E402
import pyautogui  # noqa: E402
import pyperclip  # noqa: E402
from PIL import Image  # noqa: E402

try:  # Wayland screenshots on Linux (jeepney is only installed on Linux)
    import linux_portal  # noqa: E402
except ImportError:
    linux_portal = None  # type: ignore[assignment]

_log = logging.getLogger("phonepilot.actions.screen")

SYSTEM = platform.system()  # "Windows", "Darwin" (macOS) or "Linux"
IS_WINDOWS = SYSTEM == "Windows"
IS_MAC = SYSTEM == "Darwin"
IS_LINUX = SYSTEM == "Linux"

# Moving the mouse into any screen corner raises FailSafeException and stops
# whatever pyautogui is doing. Never turn this off.
pyautogui.FAILSAFE = True
# Small pause after every pyautogui call so apps can keep up.
pyautogui.PAUSE = 0.05

MAX_TYPE_LENGTH = 4000          # longest text /type will accept
TYPE_INTERVAL_SECONDS = 0.015   # delay between typed characters
COMMAND_TIMEOUT_SECONDS = 15    # timeout for helper programs (open, lock, ...)

# Set by /stop. Long-running actions check it between keystrokes.
stop_event = threading.Event()
# Held while an input action runs, so a new task can wait for a stopped one.
_input_lock = threading.RLock()

P = ParamSpec("P")
R = TypeVar("R")


# --------------------------------------------------------------------------- #
# Errors and shared helpers
# --------------------------------------------------------------------------- #
class ActionError(Exception):
    """An action failed. The message is shown to the user as-is."""


class StoppedError(ActionError):
    """The action was interrupted by /stop."""


class FailsafeError(StoppedError):
    """The mouse was moved into a screen corner (pyautogui failsafe)."""


def check_stop() -> None:
    """Raise StoppedError if /stop was requested."""
    if stop_event.is_set():
        raise StoppedError("Stopped by /stop.")


def begin_new_task(timeout: float = 5.0) -> None:
    """Wait for any stopped action to finish its current keystroke, then clear the stop flag.

    Blocking; call it with asyncio.to_thread.
    """
    if _input_lock.acquire(timeout=timeout):
        _input_lock.release()
    stop_event.clear()


def input_action(func: Callable[P, R]) -> Callable[P, R]:
    """Decorator for actions that use mouse/keyboard.

    Serialises them (one at a time), refuses to start after /stop, and turns
    pyautogui's failsafe exception into a friendly FailsafeError.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with _input_lock:
            check_stop()
            try:
                return func(*args, **kwargs)
            except pyautogui.FailSafeException as exc:
                stop_event.set()
                raise FailsafeError(
                    "Failsafe triggered: the mouse touched a screen corner, "
                    "so everything was stopped."
                ) from exc

    return wrapper


def _run_helper(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a short helper program and return its result (never raises on exit code)."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _spawn_detached(cmd: list[str]) -> None:
    """Start a GUI program in the background, detached from PhonePilot."""
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=not IS_WINDOWS,
    )


# --------------------------------------------------------------------------- #
# Screenshots
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Screenshot:
    """A capture of the primary monitor plus what is needed to map coordinates back.

    scale:        image pixels per real monitor pixel (1.0 = not resized)
    monitor_left/top: position of the primary monitor in the virtual desktop
    point_ratio:  real pixels per pyautogui unit (2.0 on Retina Macs, else 1.0)
    """

    image: Image.Image
    scale: float
    monitor_left: int
    monitor_top: int
    point_ratio: float

    @property
    def width(self) -> int:
        return self.image.width

    @property
    def height(self) -> int:
        return self.image.height

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        """Convert a point on this (possibly resized) image to pyautogui coordinates."""
        real_x = self.monitor_left + x / self.scale
        real_y = self.monitor_top + y / self.scale
        return round(real_x / self.point_ratio), round(real_y / self.point_ratio)

    def to_jpeg(self, quality: int = 85) -> bytes:
        """Encode as JPEG (small, good for sending to a phone)."""
        buffer = BytesIO()
        self.image.save(buffer, format="JPEG", quality=quality, optimize=True)
        return buffer.getvalue()

    def to_png(self) -> bytes:
        """Encode as PNG (lossless, good for sending to an AI)."""
        buffer = BytesIO()
        self.image.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def take_screenshot(max_width: int | None = None) -> Screenshot:
    """Capture the primary monitor, optionally shrinking it to `max_width` pixels wide."""
    if IS_LINUX and linux_portal is not None and linux_portal.is_wayland_session():
        image, left, top, point_ratio = _capture_wayland(max_width)
    else:
        image, left, top, point_ratio = _capture_mss()

    scale = 1.0
    if max_width and image.width > max_width:
        scale = max_width / image.width
        new_size = (max_width, max(1, round(image.height * scale)))
        # BILINEAR with reducing_gap: nearly as sharp as LANCZOS, much faster.
        image = image.resize(new_size, Image.Resampling.BILINEAR, reducing_gap=2.0)

    return Screenshot(
        image=image, scale=scale, monitor_left=left, monitor_top=top, point_ratio=point_ratio
    )


def _capture_mss() -> tuple[Image.Image, int, int, float]:
    """Windows, macOS and Linux X11: grab the primary monitor with mss."""
    try:
        with mss.mss() as sct:
            monitor = sct.monitors[1]  # index 0 is all monitors combined, 1 is the primary
            raw = sct.grab(monitor)
    except mss.exception.ScreenShotError as exc:
        raise ActionError(
            f"Could not capture the screen ({exc}). On macOS allow Screen Recording "
            f"(see README)."
        ) from exc

    image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    # macOS: mss captures real pixels but pyautogui works in "points" (half on Retina).
    point_ratio = 1.0
    if IS_MAC:
        logical_width = pyautogui.size().width
        if logical_width:
            point_ratio = raw.width / logical_width
    return image, int(monitor["left"]), int(monitor["top"]), point_ratio


def _capture_wayland(max_width: int | None = None) -> tuple[Image.Image, int, int, float]:
    """Linux Wayland: mss would return black, so ask the desktop portal instead.

    The portal captures the whole desktop. With one monitor that is the primary
    monitor; with several, the image spans all of them.
    """
    assert linux_portal is not None
    image = _screencast_frame(max_width)
    if image is None:  # stream not running (yet): fall back to a one-off screenshot
        try:
            image = linux_portal.capture_screen()
        except linux_portal.PortalError as exc:
            raise ActionError(str(exc)) from exc

    # pyautogui (via XWayland) may use a different size with display scaling.
    logical_width = pyautogui.size().width
    point_ratio = image.width / logical_width if logical_width else 1.0
    return image, 0, 0, point_ratio


# --------------------------------------------------------------------------- #
# Wayland screen-sharing stream (no screenshot flash)
# --------------------------------------------------------------------------- #
SCREENCAST_IDLE_SECONDS = 120     # stop sharing after this long without screenshots
SCREENCAST_FPS = 8                # pictures per second from the stream
SCREENCAST_RETRY_SECONDS = 300    # after a failure, wait this long before trying again
_SCREENCAST_TOKEN_FILE = Path(__file__).resolve().parent / ".screencast-token"

_cast_lock = threading.Lock()
_cast: "linux_portal.ScreenCast | None" = None
_cast_state = "off"               # off | starting | on | failed | cancelled
_cast_failed_at = 0.0
_cast_last_used = 0.0


def _screencast_enabled() -> bool:
    return os.environ.get("SCREENCAST", "on").strip().lower() not in ("off", "0", "false", "no")


def _screencast_frame(max_width: int | None = None) -> Image.Image | None:
    """Latest frame from the screen-sharing stream, starting it if needed.

    Returns None while the stream isn't available, so callers fall back to a
    normal screenshot. Starting happens in the background (the first time
    GNOME asks on the laptop which screen to share).
    """
    global _cast_state, _cast_last_used
    if linux_portal is None or not _screencast_enabled():
        return None
    with _cast_lock:
        _cast_last_used = time.monotonic()
        if _cast_state == "on" and _cast is not None and _cast.running:
            image = _cast.latest_image(max_width)
            if image is not None:
                return image
        if _cast_state == "on":  # the stream died; start again
            _cast_state = "off"
        retry_due = _cast_state == "failed" and time.monotonic() - _cast_failed_at > SCREENCAST_RETRY_SECONDS
        if _cast_state == "off" or retry_due:
            _cast_state = "starting"
            threading.Thread(target=_start_screencast, name="screencast-start", daemon=True).start()
    return None


def _start_screencast() -> None:
    global _cast, _cast_state, _cast_failed_at
    assert linux_portal is not None
    cast = linux_portal.ScreenCast(_SCREENCAST_TOKEN_FILE, max_fps=SCREENCAST_FPS)
    try:
        cast.start()
    except linux_portal.PortalError as exc:
        _log.warning("Screen sharing unavailable, using screenshots instead: %s", exc)
        with _cast_lock:
            # If you pressed Cancel, don't ask again until PhonePilot restarts.
            _cast_state = "cancelled" if "cancelled" in str(exc) else "failed"
            _cast_failed_at = time.monotonic()
        return
    with _cast_lock:
        _cast, _cast_state = cast, "on"
    threading.Thread(target=_stop_screencast_when_idle, name="screencast-idle", daemon=True).start()


def _stop_screencast_when_idle() -> None:
    """Stop sharing the screen when nothing has asked for a picture for a while."""
    global _cast, _cast_state
    while True:
        time.sleep(15)
        with _cast_lock:
            if _cast is None or _cast_state != "on":
                return
            if time.monotonic() - _cast_last_used > SCREENCAST_IDLE_SECONDS:
                _cast.stop()
                _cast, _cast_state = None, "off"
                _log.info("Screen sharing stopped (idle)")
                return


def latest_stream_jpeg() -> bytes | None:
    """The newest raw frame from the screen-sharing stream, or None if it isn't running."""
    with _cast_lock:
        if _cast_state == "on" and _cast is not None:
            return _cast.latest_jpeg()
    return None


def stop_screencast() -> None:
    """Stop the stream now (on shutdown)."""
    global _cast, _cast_state
    with _cast_lock:
        if _cast is not None:
            _cast.stop()
        _cast, _cast_state = None, "off"


# --------------------------------------------------------------------------- #
# Opening apps
# --------------------------------------------------------------------------- #
# Letters/digits in any language plus a few path characters. Shell characters
# such as & | ; < > ^ % " ` $ are rejected so a name can never chain commands.
_SAFE_APP_NAME = re.compile(r"^[\w .,+\-:()'/\\]+$")

# Friendly names -> what each OS actually calls the app.
_APP_ALIASES: dict[str, dict[str, list[str]]] = {
    "Windows": {
        "vscode": ["code"],
        "vs code": ["code"],
        "terminal": ["wt", "cmd"],
        "files": ["explorer"],
        "file explorer": ["explorer"],
        "calculator": ["calc"],
        "settings": ["ms-settings:"],
        "edge": ["msedge"],
    },
    "Darwin": {
        "chrome": ["Google Chrome"],
        "vscode": ["Visual Studio Code"],
        "vs code": ["Visual Studio Code"],
        "files": ["Finder"],
        "settings": ["System Settings", "System Preferences"],
    },
    "Linux": {
        "chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
        "vscode": ["code"],
        "vs code": ["code"],
        "terminal": ["gnome-terminal", "ptyxis", "konsole", "xfce4-terminal", "x-terminal-emulator"],
        "files": ["nautilus", "dolphin", "thunar", "nemo"],
        "calculator": ["gnome-calculator", "kcalc"],
        "settings": ["gnome-control-center", "systemsettings"],
    },
}

_LINUX_DESKTOP_DIRS: tuple[Path, ...] = (
    Path.home() / ".local/share/applications",
    Path.home() / ".local/share/flatpak/exports/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
    Path("/var/lib/snapd/desktop/applications"),
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
)


def _app_candidates(name: str) -> list[str]:
    """The given name followed by any OS-specific aliases for it."""
    aliases = _APP_ALIASES.get(SYSTEM, {}).get(name.lower(), [])
    candidates = [name, *aliases]
    if IS_LINUX:
        candidates += [name.lower(), name.lower().replace(" ", "-")]
    return list(dict.fromkeys(candidates))  # de-duplicate, keep order


def open_app(name: str) -> str:
    """Open an application by name, e.g. "notepad", "Safari", "firefox"."""
    name = name.strip()
    if not name:
        raise ActionError("Tell me which app to open, e.g. /open notepad")
    if not _SAFE_APP_NAME.match(name):
        raise ActionError("That app name contains characters I don't allow.")

    if IS_WINDOWS:
        return _open_app_windows(name)
    if IS_MAC:
        return _open_app_mac(name)
    return _open_app_linux(name)


def _open_app_windows(name: str) -> str:
    for candidate in _app_candidates(name):
        # `start` finds apps on PATH, registered "App Paths" and URIs like ms-settings:
        result = _run_helper(["cmd", "/c", "start", "", candidate])
        if result.returncode == 0:
            return f"Opened {name}."
    raise ActionError(f"Windows couldn't find an app called '{name}'.")


def _open_app_mac(name: str) -> str:
    for candidate in _app_candidates(name):
        if _run_helper(["open", "-a", candidate]).returncode == 0:
            return f"Opened {name}."
    raise ActionError(f"macOS couldn't find an app called '{name}'.")


def _open_app_linux(name: str) -> str:
    # 1) A program with that name on PATH (e.g. "firefox", "gnome-calculator").
    for candidate in _app_candidates(name):
        path = shutil.which(candidate)
        if path:
            _spawn_detached([path])
            return f"Opened {name}."

    # 2) An installed app whose menu entry matches (e.g. "Calculator", flatpaks).
    desktop_file = _find_desktop_entry(name)
    if desktop_file is not None:
        if shutil.which("gtk-launch"):
            _spawn_detached(["gtk-launch", desktop_file.stem])
        elif shutil.which("gio"):
            _spawn_detached(["gio", "launch", str(desktop_file)])
        else:
            _spawn_detached(["xdg-open", str(desktop_file)])
        return f"Opened {name}."

    raise ActionError(f"Couldn't find an app called '{name}'.")


def _iter_desktop_files() -> Iterator[Path]:
    for folder in _LINUX_DESKTOP_DIRS:
        if folder.is_dir():
            yield from folder.glob("*.desktop")


def _read_desktop_name(path: Path) -> str | None:
    """Return the visible Name= of a .desktop file, or None if it is hidden/broken."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
        entry = parser["Desktop Entry"]
    except (configparser.Error, KeyError, UnicodeDecodeError, OSError):
        return None
    if entry.get("NoDisplay", "false").lower() == "true":
        return None
    if entry.get("Hidden", "false").lower() == "true":
        return None
    return entry.get("Name")


def _find_desktop_entry(name: str) -> Path | None:
    """Find the best matching .desktop file for a friendly app name."""
    wanted = name.lower()
    partial_match: Path | None = None
    for path in _iter_desktop_files():
        stem = path.stem.lower()                    # e.g. "org.gnome.calculator"
        display_name = (_read_desktop_name(path) or "").lower()
        if not display_name:
            continue
        if wanted in (stem, stem.rsplit(".", 1)[-1], display_name):
            return path
        if partial_match is None and wanted in display_name:
            partial_match = path
    return partial_match


# --------------------------------------------------------------------------- #
# Browser
# --------------------------------------------------------------------------- #
_BARE_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:(?!\d)")


def open_url(url: str) -> str:
    """Open a web link in the default browser. Adds https:// if missing."""
    url = url.strip()
    if not url:
        raise ActionError("Tell me which link to open, e.g. /url youtube.com")
    if "://" not in url:
        # "javascript:..." or "mailto:..." have a scheme but no "//"; refuse them.
        # "localhost:3000" is fine because a port number follows the colon.
        if _BARE_SCHEME.match(url):
            raise ActionError("Only http:// and https:// links are allowed.")
        url = f"https://{url}"

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ActionError("Only http:// and https:// links are allowed.")

    if not webbrowser.open(url, new=2):
        raise ActionError("Couldn't find a web browser to open the link.")
    return f"Opened {url}"


# --------------------------------------------------------------------------- #
# Keyboard
# --------------------------------------------------------------------------- #
_PASTE_MODIFIER = "command" if IS_MAC else "ctrl"
_SUPER_KEY = "command" if IS_MAC else "win"
_OPTION_KEY = "option" if IS_MAC else "alt"

# Names people commonly type -> pyautogui key names.
_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "cmd": _SUPER_KEY,
    "command": _SUPER_KEY,
    "super": _SUPER_KEY,
    "meta": _SUPER_KEY,
    "windows": _SUPER_KEY,
    "win": _SUPER_KEY,
    "opt": _OPTION_KEY,
    "option": _OPTION_KEY,
    "return": "enter",
    "escape": "esc",
    "del": "delete",
    "ins": "insert",
    "spacebar": "space",
    "bksp": "backspace",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "page_up": "pageup",
    "page_down": "pagedown",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "plus": "+",
    "prtsc": "printscreen",
}


def _normalise_key(key: str) -> str:
    """Map one user-typed key name to a valid pyautogui key name."""
    name = key.strip().lower()
    name = _KEY_ALIASES.get(name, name)
    if name not in pyautogui.KEYBOARD_KEYS:
        raise ActionError(f"Unknown key '{key}'. Examples: ctrl, alt, shift, enter, tab, f5, a.")
    return name


def parse_key_combo(combo: str) -> list[str]:
    """Turn "ctrl+shift+t" into ["ctrl", "shift", "t"]. Use "plus" for the + key."""
    parts = [part for part in combo.split("+") if part.strip()]
    if not parts:
        raise ActionError("Tell me which keys to press, e.g. /key ctrl+c")
    return [_normalise_key(part) for part in parts]


def parse_key_sequence(text: str) -> list[list[str]]:
    """Turn "ctrl+l enter" into [["ctrl", "l"], ["enter"]] (combos separated by spaces)."""
    combos = [parse_key_combo(chunk) for chunk in text.split()]
    if not combos:
        raise ActionError("Tell me which keys to press, e.g. /key ctrl+c")
    return combos


@input_action
def press_keys(keys: list[str]) -> str:
    """Press one key or a combination together, e.g. ["ctrl", "c"]."""
    normalised = [_normalise_key(key) for key in keys]
    if not normalised:
        raise ActionError("No keys given.")
    if len(normalised) == 1:
        pyautogui.press(normalised[0])
    else:
        pyautogui.hotkey(*normalised)
    return f"Pressed {'+'.join(normalised)}"


@input_action
def press_repeated(key: str, times: int) -> str:
    """Press one key several times quickly (e.g. Backspace to delete text). Stoppable."""
    name = _normalise_key(key)
    for _ in range(max(0, times)):
        check_stop()
        pyautogui.press(name, _pause=False)
        time.sleep(0.008)
    return f"Pressed {name} ×{times}"


@input_action
def press_key_sequence(combos: list[list[str]]) -> str:
    """Press several combos one after another, e.g. ctrl+l then enter."""
    done: list[str] = []
    for combo in combos:
        check_stop()
        press_keys(combo)
        done.append("+".join(combo))
        time.sleep(0.1)
    return f"Pressed {', '.join(done)}"


@input_action
def type_text(text: str) -> str:
    """Type text into whatever window has focus.

    Plain ASCII is typed key by key (stoppable between keys). Other characters
    (Hindi, emoji, accents...) are pasted through the clipboard, because
    pyautogui can only type ASCII.
    """
    text = text.replace("\r\n", "\n")
    if not text:
        raise ActionError("Tell me what to type, e.g. /type hello world")
    if len(text) > MAX_TYPE_LENGTH:
        raise ActionError(f"That's too long; the limit is {MAX_TYPE_LENGTH} characters.")

    for is_ascii, chars in itertools.groupby(text, key=str.isascii):
        segment = "".join(chars)
        if is_ascii:
            _type_ascii(segment)
        else:
            check_stop()
            _paste_text(segment)
    return f"Typed {len(text)} characters."


def _type_ascii(segment: str) -> None:
    for char in segment:
        check_stop()
        pyautogui.write(char)
        time.sleep(TYPE_INTERVAL_SECONDS)


def _paste_text(segment: str) -> None:
    """Paste via the clipboard, then put back what was there before."""
    try:
        previous: str | None = pyperclip.paste()
    except pyperclip.PyperclipException:
        previous = None
    try:
        pyperclip.copy(segment)
    except pyperclip.PyperclipException as exc:
        raise ActionError(
            "Can't type non-English characters: no clipboard tool found "
            "(Linux: install xclip, or wl-clipboard on Wayland)."
        ) from exc

    pyautogui.hotkey(_PASTE_MODIFIER, "v")
    time.sleep(0.3)  # give the app time to read the clipboard before restoring it

    if previous is not None:
        try:
            pyperclip.copy(previous)
        except pyperclip.PyperclipException:
            pass


# --------------------------------------------------------------------------- #
# Mouse
# --------------------------------------------------------------------------- #
MAX_SCROLL_CLICKS = 50
MAX_WAIT_SECONDS = 30.0


def screen_size() -> tuple[int, int]:
    """Size of the screen in pyautogui coordinates (what click() expects)."""
    size = pyautogui.size()
    return int(size.width), int(size.height)


def _require_on_screen(x: int, y: int) -> tuple[int, int]:
    """Check the point is on screen, and nudge it off the exact corner pixels.

    The failsafe fires when the mouse sits exactly in a corner, so a click
    aimed there would wrongly stop the task. One pixel inwards is enough.
    """
    if not pyautogui.onScreen(x, y):
        width, height = screen_size()
        raise ActionError(f"({x}, {y}) is outside the screen ({width}×{height}).")
    width, height = screen_size()
    if x in (0, width - 1) and y in (0, height - 1):
        x = 1 if x == 0 else width - 2
    return x, y


@input_action
def click(x: int, y: int, button: str = "left", clicks: int = 1) -> str:
    """Click at screen coordinates. button is "left", "right" or "middle"."""
    x, y = _require_on_screen(x, y)
    pyautogui.click(x=x, y=y, clicks=clicks, interval=0.1, button=button)
    kind = {1: "Clicked", 2: "Double-clicked"}.get(clicks, f"Clicked {clicks}×")
    if button != "left":
        kind = f"{button.capitalize()}-clicked"
    return f"{kind} at ({x}, {y})"


def double_click(x: int, y: int) -> str:
    return click(x, y, clicks=2)


def right_click(x: int, y: int) -> str:
    return click(x, y, button="right")


@input_action
def move_mouse(x: int, y: int) -> str:
    x, y = _require_on_screen(x, y)
    pyautogui.moveTo(x, y, duration=0.2)
    return f"Moved mouse to ({x}, {y})"


@input_action
def scroll(amount: int) -> str:
    """Scroll the window under the mouse. Positive = up, negative = down."""
    if amount == 0:
        raise ActionError("Scroll amount can't be 0.")
    amount = max(-MAX_SCROLL_CLICKS, min(MAX_SCROLL_CLICKS, amount))
    pyautogui.scroll(amount)
    return f"Scrolled {'up' if amount > 0 else 'down'} {abs(amount)}"


def wait(seconds: float) -> str:
    """Pause (e.g. for a page to load). Stops early on /stop."""
    seconds = max(0.0, min(MAX_WAIT_SECONDS, seconds))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        check_stop()
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
    return f"Waited {seconds:g}s"


# --------------------------------------------------------------------------- #
# Shell commands (only ever run after the user approved them, see agent.py)
# --------------------------------------------------------------------------- #
COMMAND_RUN_TIMEOUT_SECONDS = 60
MAX_COMMAND_OUTPUT_CHARS = 3000


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    output: str          # stdout + stderr, shortened to MAX_COMMAND_OUTPUT_CHARS
    timed_out: bool

    @property
    def line_count(self) -> int:
        return len(self.output.splitlines())


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill a shell and everything it started."""
    if IS_WINDOWS:
        _run_helper(["taskkill", "/T", "/F", "/PID", str(proc.pid)])
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the shell runs in its own session/group
        except ProcessLookupError:
            pass
    proc.kill()


def run_command(cmd: str) -> CommandResult:
    """Run a shell command in your home folder and capture its output.

    Refuses anything on the safety blocklist (a second check; the agent checks
    first). Stops within ~0.2 s on /stop, and after 60 s at the latest.
    """
    from safety import check_command  # local import: safety must stay import-light

    reason = check_command(cmd)
    if reason:
        raise ActionError(f"Blocked: {reason}.")

    proc = subprocess.Popen(
        cmd,
        shell=True,
        cwd=Path.home(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=not IS_WINDOWS,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    deadline = time.monotonic() + COMMAND_RUN_TIMEOUT_SECONDS
    timed_out = False
    while True:
        try:
            output, _ = proc.communicate(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if stop_event.is_set():
                _kill_process_tree(proc)
                proc.communicate()
                raise StoppedError("Stopped by /stop.") from None
            if time.monotonic() > deadline:
                timed_out = True
                _kill_process_tree(proc)
                output, _ = proc.communicate()
                break

    output = (output or "").strip()
    if len(output) > MAX_COMMAND_OUTPUT_CHARS:
        output = f"{output[:MAX_COMMAND_OUTPUT_CHARS]}\n… (output shortened)"
    return CommandResult(exit_code=proc.returncode, output=output, timed_out=timed_out)


# --------------------------------------------------------------------------- #
# Lock
# --------------------------------------------------------------------------- #
_LINUX_LOCK_COMMANDS: tuple[list[str], ...] = (
    ["loginctl", "lock-session"],
    ["loginctl", "lock-sessions"],
    ["xdg-screensaver", "lock"],
    ["gnome-screensaver-command", "--lock"],
    ["cinnamon-screensaver-command", "--lock"],
    ["dm-tool", "lock"],
    ["xflock4"],
)


@input_action
def lock_screen() -> str:
    """Lock the laptop."""
    if IS_WINDOWS:
        result = _run_helper(["rundll32.exe", "user32.dll,LockWorkStation"])
        if result.returncode == 0:
            return "Laptop locked."
        raise ActionError("Windows refused to lock the screen.")

    if IS_MAC:
        # Control+Command+Q is the built-in macOS "Lock Screen" shortcut.
        pyautogui.hotkey("ctrl", "command", "q")
        return "Laptop locked."

    for cmd in _LINUX_LOCK_COMMANDS:
        if shutil.which(cmd[0]) and _run_helper(cmd).returncode == 0:
            return "Laptop locked."
    raise ActionError("Couldn't find a way to lock this Linux desktop.")
