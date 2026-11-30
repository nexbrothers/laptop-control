"""Start PhonePilot automatically every time you log in.

Run it with the same Python you use for PhonePilot (the one in .venv):

    python autostart.py install     # set it up
    python autostart.py status      # is it set up / running?
    python autostart.py uninstall   # remove it again
    python autostart.py show        # print what would be installed, change nothing

What it uses:
    Windows  Task Scheduler ("at log on"), or the Startup folder if that's not allowed
    macOS    a launchd LaunchAgent (~/Library/LaunchAgents)
    Linux    a systemd user service (~/.config/systemd/user)

PhonePilot needs your desktop (screen, mouse, keyboard), so it starts when you
LOG IN, not at bare boot. To have it ready after a reboot, enable automatic login.
"""

from __future__ import annotations

import os
import platform
import plistlib
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MAIN = BASE_DIR / "main.py"
LOG_DIR = BASE_DIR / "logs"
NAME = "PhonePilot"

SYSTEM = platform.system()

# Linux
SYSTEMD_UNIT_NAME = "phonepilot.service"
SYSTEMD_UNIT = Path.home() / ".config/systemd/user" / SYSTEMD_UNIT_NAME
# macOS
LAUNCHD_LABEL = "com.phonepilot.agent"
LAUNCHD_PLIST = Path.home() / "Library/LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
# Windows
WINDOWS_STARTUP_BAT = (
    Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
    / "Microsoft/Windows/Start Menu/Programs/Startup/PhonePilot.bat"
)


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a helper command, echoing it so beginners can see what happens."""
    print(f"  $ {' '.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True)


def _python() -> Path:
    """The interpreter to start PhonePilot with (on Windows the console-less pythonw)."""
    exe = Path(sys.executable)
    if SYSTEM == "Windows":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return exe


def _check_setup() -> None:
    """Refuse to install something that can't work."""
    if not (BASE_DIR / ".env").exists():
        sys.exit("❌ No .env file yet. Set up and test PhonePilot first (see README).")
    if sys.prefix == sys.base_prefix:
        print("⚠️  You're not running inside the virtual environment (.venv).")
        print("    Autostart will use this Python, which may not have the packages installed.")


# --------------------------------------------------------------------------- #
# Linux: systemd user service
# --------------------------------------------------------------------------- #
def _systemd_unit() -> str:
    return f"""[Unit]
Description=PhonePilot - control this laptop from Telegram
# Needs the desktop session (screen, mouse, keyboard).
After=graphical-session.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart="{_python()}" "{MAIN}"
WorkingDirectory={BASE_DIR}
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=15
# 78 = bad .env; restarting won't fix that.
RestartPreventExitStatus=78

[Install]
WantedBy=graphical-session.target
"""


def _linux_install() -> None:
    SYSTEMD_UNIT.parent.mkdir(parents=True, exist_ok=True)
    SYSTEMD_UNIT.write_text(_systemd_unit(), encoding="utf-8")
    print(f"✅ Wrote {SYSTEMD_UNIT}")
    _run(["systemctl", "--user", "daemon-reload"])
    result = _run(["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME])
    if result.returncode != 0:
        sys.exit(f"❌ systemctl failed: {result.stderr.strip()}")
    session = _run(["systemctl", "--user", "is-active", "graphical-session.target"]).stdout.strip()
    if session != "active":
        print("⚠️  Your desktop doesn't report a systemd graphical session, so the service may not")
        print("    start by itself. On such desktops, add this to your desktop's 'Startup")
        print(f"    Applications' instead:  \"{_python()}\" \"{MAIN}\"")
    print("✅ PhonePilot now starts when you log in. Logs: journalctl --user -u phonepilot -f")


def _linux_uninstall() -> None:
    _run(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME])
    SYSTEMD_UNIT.unlink(missing_ok=True)
    _run(["systemctl", "--user", "daemon-reload"])
    print("✅ Autostart removed.")


def _linux_status() -> None:
    if not SYSTEMD_UNIT.exists():
        print("❌ Autostart is not installed.")
        return
    enabled = _run(["systemctl", "--user", "is-enabled", SYSTEMD_UNIT_NAME]).stdout.strip()
    active = _run(["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME]).stdout.strip()
    print(f"📄 {SYSTEMD_UNIT}\n   enabled: {enabled}   running: {active}")


# --------------------------------------------------------------------------- #
# macOS: launchd LaunchAgent
# --------------------------------------------------------------------------- #
def _launchd_plist() -> bytes:
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [str(_python()), str(MAIN)],
            "WorkingDirectory": str(BASE_DIR),
            "RunAtLoad": True,
            # Restart if it exits with an error (e.g. no network at login), at most every 15 s.
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 15,
            "ProcessType": "Interactive",
            "StandardOutPath": str(LOG_DIR / "launchd.out.log"),
            "StandardErrorPath": str(LOG_DIR / "launchd.err.log"),
            "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"},
        }
    )


def _mac_domain() -> str:
    return f"gui/{os.getuid()}"


def _mac_install() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)
    _run(["launchctl", "bootout", _mac_domain(), str(LAUNCHD_PLIST)])  # replace an old copy
    LAUNCHD_PLIST.write_bytes(_launchd_plist())
    print(f"✅ Wrote {LAUNCHD_PLIST}")
    result = _run(["launchctl", "bootstrap", _mac_domain(), str(LAUNCHD_PLIST)])
    if result.returncode != 0:  # older macOS
        result = _run(["launchctl", "load", "-w", str(LAUNCHD_PLIST)])
    if result.returncode != 0:
        sys.exit(f"❌ launchctl failed: {result.stderr.strip()}")
    print("✅ PhonePilot now starts when you log in.")
    print(f"⚠️  macOS asks for permissions again for this Python: {_python()}")
    print("    Add it under System Settings → Privacy & Security → Accessibility AND Screen Recording.")


def _mac_uninstall() -> None:
    result = _run(["launchctl", "bootout", _mac_domain(), str(LAUNCHD_PLIST)])
    if result.returncode != 0:
        _run(["launchctl", "unload", "-w", str(LAUNCHD_PLIST)])
    LAUNCHD_PLIST.unlink(missing_ok=True)
    print("✅ Autostart removed.")


def _mac_status() -> None:
    if not LAUNCHD_PLIST.exists():
        print("❌ Autostart is not installed.")
        return
    loaded = _run(["launchctl", "print", f"{_mac_domain()}/{LAUNCHD_LABEL}"]).returncode == 0
    print(f"📄 {LAUNCHD_PLIST}\n   loaded: {'yes' if loaded else 'no'}")


# --------------------------------------------------------------------------- #
# Windows: Task Scheduler, falling back to the Startup folder
# --------------------------------------------------------------------------- #
def _windows_command() -> str:
    return f'"{_python()}" "{MAIN}"'


def _windows_bat() -> str:
    return f'@echo off\r\ncd /d "{BASE_DIR}"\r\nstart "" {_windows_command()}\r\n'


def _windows_install() -> None:
    result = _run([
        "schtasks", "/Create", "/TN", NAME, "/TR", _windows_command(),
        "/SC", "ONLOGON", "/RL", "LIMITED", "/IT", "/F",
    ])
    if result.returncode == 0:
        print("✅ Task Scheduler task 'PhonePilot' created; it starts when you log in.")
        return
    print(f"⚠️  Task Scheduler said: {result.stderr.strip() or result.stdout.strip()}")
    print("    (Creating log-on tasks often needs an administrator terminal.) Using the Startup folder instead.")
    WINDOWS_STARTUP_BAT.parent.mkdir(parents=True, exist_ok=True)
    WINDOWS_STARTUP_BAT.write_text(_windows_bat(), encoding="utf-8")
    print(f"✅ Wrote {WINDOWS_STARTUP_BAT}; PhonePilot starts when you log in.")


def _windows_uninstall() -> None:
    _run(["schtasks", "/Delete", "/TN", NAME, "/F"])
    WINDOWS_STARTUP_BAT.unlink(missing_ok=True)
    print("✅ Autostart removed.")


def _windows_status() -> None:
    task = _run(["schtasks", "/Query", "/TN", NAME]).returncode == 0
    bat = WINDOWS_STARTUP_BAT.exists()
    if not (task or bat):
        print("❌ Autostart is not installed.")
    if task:
        print("📅 Task Scheduler task 'PhonePilot' is installed.")
    if bat:
        print(f"📄 Startup folder entry: {WINDOWS_STARTUP_BAT}")


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def _show() -> None:
    """Print what `install` would set up, without changing anything."""
    if SYSTEM == "Linux":
        print(f"# {SYSTEMD_UNIT}\n{_systemd_unit()}")
    elif SYSTEM == "Darwin":
        print(f"# {LAUNCHD_PLIST}\n{_launchd_plist().decode()}")
    elif SYSTEM == "Windows":
        print(f"# Task Scheduler (at log on): {_windows_command()}")
        print(f"# or Startup folder file {WINDOWS_STARTUP_BAT}:\n{_windows_bat()}")


ACTIONS = {
    "Linux": {"install": _linux_install, "uninstall": _linux_uninstall, "status": _linux_status},
    "Darwin": {"install": _mac_install, "uninstall": _mac_uninstall, "status": _mac_status},
    "Windows": {"install": _windows_install, "uninstall": _windows_uninstall, "status": _windows_status},
}


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else ""
    if command == "show":
        _show()
        return 0
    if SYSTEM not in ACTIONS or command not in ACTIONS[SYSTEM]:
        print(__doc__)
        return 1
    if command == "install":
        _check_setup()
    ACTIONS[SYSTEM][command]()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
