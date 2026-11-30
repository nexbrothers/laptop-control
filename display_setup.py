"""Linux display fix that must run before pyautogui is imported.

GNOME (mutter) writes its Xauthority file with an empty display number, which
standard X programs treat as "any display". python-xlib (used by pyautogui)
only accepts an exact number match, so it finds no cookie and the X server
answers "Authorization required". To fix that, we write a private copy of the
file with the display number filled in and point XAUTHORITY at it.

Nothing happens on Windows/macOS, or when the file already has numbered entries.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import struct
import sys
import tempfile
import types
from pathlib import Path

log = logging.getLogger("phonepilot.display")

# (family, address, display_number, auth_name, auth_data)
XauthEntry = tuple[int, bytes, bytes, bytes, bytes]


def _read_entries(data: bytes) -> list[XauthEntry]:
    """Parse the binary Xauthority format: a 2-byte family, then four length-prefixed fields."""
    entries: list[XauthEntry] = []
    offset = 0
    while offset < len(data):
        (family,) = struct.unpack_from(">H", data, offset)
        offset += 2
        fields: list[bytes] = []
        for _ in range(4):
            (length,) = struct.unpack_from(">H", data, offset)
            offset += 2
            if offset + length > len(data):
                raise ValueError("truncated Xauthority file")
            fields.append(data[offset : offset + length])
            offset += length
        entries.append((family, fields[0], fields[1], fields[2], fields[3]))
    return entries


def _write_entries(entries: list[XauthEntry]) -> bytes:
    out = bytearray()
    for family, *fields in entries:
        out += struct.pack(">H", family)
        for field in fields:
            out += struct.pack(">H", len(field)) + field
    return bytes(out)


def _private_auth_path() -> Path:
    """A file only this user can read, preferably in the per-user runtime dir."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    folder = Path(runtime_dir) if runtime_dir and Path(runtime_dir).is_dir() else Path(tempfile.gettempdir())
    return folder / f"phonepilot-{os.getuid()}.xauth"


def _stub_mouseinfo_without_tkinter() -> None:
    """Stop pyautogui's optional `mouseinfo` helper from exiting the program.

    mouseinfo calls sys.exit() on Linux when tkinter is missing, and pyautogui
    imports it unconditionally. PhonePilot never uses mouseinfo, so when tkinter
    isn't installed we register an empty stand-in module instead.
    """
    try:
        import tkinter  # noqa: F401
    except ImportError:
        sys.modules.setdefault("mouseinfo", types.ModuleType("mouseinfo"))


def _fill_missing_session_env() -> None:
    """Services started at login (systemd) may lack DISPLAY / XAUTHORITY; find them."""
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not os.environ.get("DISPLAY"):
        sockets = sorted(Path("/tmp/.X11-unix").glob("X*"))
        if sockets:
            os.environ["DISPLAY"] = f":{sockets[0].name[1:]}"
            log.info("DISPLAY was not set; using %s", os.environ["DISPLAY"])
    current = os.environ.get("XAUTHORITY")
    if not current or not Path(current).is_file():
        # Newest GNOME/XWayland cookie first, then the classic locations.
        mutter = sorted(runtime_dir.glob(".mutter-Xwaylandauth.*"), key=lambda p: p.stat().st_mtime)
        classic = [p for p in (runtime_dir / "gdm/Xauthority", Path.home() / ".Xauthority") if p.is_file()]
        candidates = mutter[-1:] + classic
        if candidates:
            os.environ["XAUTHORITY"] = str(candidates[0])
            log.info("XAUTHORITY was not set; using %s", candidates[0].name)


def prepare_display() -> None:
    """Make the X display reachable for python-xlib on GNOME/Wayland desktops."""
    if platform.system() != "Linux":
        return
    _stub_mouseinfo_without_tkinter()
    _fill_missing_session_env()

    match = re.match(r"^[^:]*:(\d+)", os.environ.get("DISPLAY", ""))
    auth_file = Path(os.environ.get("XAUTHORITY") or Path.home() / ".Xauthority")
    if match is None or not auth_file.is_file():
        return

    try:
        entries = _read_entries(auth_file.read_bytes())
    except (OSError, ValueError, struct.error) as exc:
        log.debug("Could not read %s: %s", auth_file, exc)
        return

    number = match.group(1).encode()
    numbered = [(f, addr, number, name, data) for f, addr, num, name, data in entries if num == b""]
    if not numbered:
        return  # already in a form python-xlib understands

    target = _private_auth_path()
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(_write_entries(entries + numbered))
    except OSError as exc:
        log.warning("Could not write a fixed Xauthority file: %s", exc)
        return

    os.environ["XAUTHORITY"] = str(target)
    log.info("Using a display-numbered copy of %s for X access", auth_file.name)
