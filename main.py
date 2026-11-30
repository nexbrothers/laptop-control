"""PhonePilot entry point: `python main.py` starts the Telegram bot."""

from __future__ import annotations

import logging
import os
import sys
import time
from typing import IO

from config import LOG_DIR, ConfigError, load_config
from safety import ACTION_LOG_FILE, setup_logging

LOCK_FILE = LOG_DIR / "phonepilot.lock"

log = logging.getLogger("phonepilot")

# "Bad configuration" (EX_CONFIG). Autostart doesn't keep restarting on this
# code, because restarting can't fix a wrong .env.
EXIT_CONFIG_ERROR = 78


LOCK_WAIT_SECONDS = 20


def _try_lock(handle: IO[str]) -> None:
    """Take the lock without waiting; raises OSError if another copy holds it."""
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def acquire_single_instance_lock() -> IO[str] | None:
    """Make sure only one PhonePilot runs on this computer.

    Two copies polling the same bot make Telegram reject both ("Conflict").
    Returns the open lock file (keep it open while running), or None if
    another copy already holds the lock. The OS releases it if we crash.
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_FILE, "a+", encoding="utf-8")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    told_user = False
    while True:
        try:
            _try_lock(handle)
            break
        except OSError:
            if time.monotonic() >= deadline:
                handle.seek(0)
                other_pid = handle.read().strip() or "unknown"
                handle.close()
                log.error(
                    "PhonePilot is already running on this computer (process %s). Stop that copy "
                    "first (Ctrl+C in its window, or `python autostart.py uninstall` if it was "
                    "autostarted).",
                    other_pid,
                )
                return None
            # A copy that was just stopped may still be closing (tunnel, live
            # viewer, goodbye message); give it a moment before giving up.
            if not told_user:
                log.info("Waiting for the previous PhonePilot to finish stopping…")
                told_user = True
            time.sleep(0.5)
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def main() -> int:
    """Load settings, build the bot and poll Telegram until Ctrl+C."""
    setup_logging()

    try:
        config = load_config()
    except ConfigError as exc:
        log.error("Configuration problem: %s", exc)
        return EXIT_CONFIG_ERROR

    lock = acquire_single_instance_lock()
    if lock is None:
        return 1

    try:
        # Imported here because pyautogui fails at import time without a desktop.
        from bot import PhonePilotBot
    except Exception as exc:  # noqa: BLE001 - explain any desktop/permission problem clearly
        log.error(
            "Could not access the mouse/keyboard/screen: %s\n"
            "Run PhonePilot inside your logged-in desktop session "
            "(see the macOS/Linux notes in README.md).",
            exc,
        )
        return 1

    application = PhonePilotBot(config).build_application()
    log.info("PhonePilot is running. Actions are logged to %s. Press Ctrl+C to quit.", ACTION_LOG_FILE)
    # drop_pending_updates: ignore commands sent while the laptop was off, so
    # nothing old suddenly runs when PhonePilot starts.
    application.run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
