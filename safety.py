"""Safety layer: who may control the laptop, what needs approval, and an audit log.

* Authorisation: only ALLOWED_USER_ID is obeyed.
* Risk rules: `risky_task_reason`, `check_command` and `assess_action` decide
  what is blocked outright and what needs the user's ✅ Allow / ❌ Deny.
  They are plain functions with no Telegram code, so any front end can use them.
* Audit log: every action, approval and rejection goes to logs/actions.log.

The blocklist is a safety net, not a guarantee. The real protection is that
every command and every risky action waits for your explicit approval.
"""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from typing import Any

from config import LOG_DIR

ACTION_LOG_FILE = LOG_DIR / "actions.log"
APP_LOG_FILE = LOG_DIR / "phonepilot.log"
LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# Longest text value written to the log for a single parameter.
_MAX_LOGGED_VALUE = 120

app_log = logging.getLogger("phonepilot")
action_log = logging.getLogger("phonepilot.actions")


def setup_logging() -> None:
    """Logging destinations.

    * console (when there is one)             - everything
    * logs/phonepilot.log                     - everything (useful when autostarted)
    * logs/actions.log                        - actions, approvals and security events
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(LOG_FORMAT, DATE_FORMAT)
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    if sys.stderr is not None:  # pythonw on Windows has no console
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)

    app_file = RotatingFileHandler(APP_LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    app_file.setFormatter(formatter)
    root.addHandler(app_file)

    # These log every HTTP request / SDK detail at INFO; that is just noise.
    for noisy in ("httpx", "httpx2", "google_genai", "google_genai.models"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    file_handler = RotatingFileHandler(
        ACTION_LOG_FILE, maxBytes=2_000_000, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    # The action logger propagates to the console too, so it appears in both.
    action_log.addHandler(file_handler)
    action_log.setLevel(logging.INFO)


def is_authorized(user_id: int | None, allowed_user_id: int) -> bool:
    """Return True only for the single Telegram user allowed in .env."""
    return user_id is not None and user_id == allowed_user_id


def log_unauthorized(user_id: int | None, username: str | None, text: str | None) -> None:
    """Record a rejected message. The sender gets no reply at all."""
    action_log.warning(
        "REJECTED message from user_id=%s username=%s text=%s",
        user_id,
        username,
        _shorten(text or ""),
    )


def log_action(source: str, action: str, params: dict[str, Any], outcome: str) -> None:
    """Write one action to the audit log.

    source:  where it came from, e.g. "telegram:/type" or "ai:step 3"
    action:  the action name, e.g. "type_text"
    params:  the action's parameters (long values are shortened)
    outcome: "ok", "error: ...", "stopped", ...
    """
    shown = {key: _shorten(str(value)) for key, value in params.items()}
    action_log.info("%s | %s %s | %s", source, action, shown, outcome)


def _shorten(value: str) -> str:
    """Cut long values so the log stays readable."""
    value = value.replace("\n", "\\n")
    if len(value) <= _MAX_LOGGED_VALUE:
        return value
    return f"{value[:_MAX_LOGGED_VALUE]}… ({len(value)} chars)"


# --------------------------------------------------------------------------- #
# Risk rules
# --------------------------------------------------------------------------- #
# Words in a task that make the whole task need approval before it starts.
_RISKY_TASK_WORDS = re.compile(
    r"\b(delet\w*|eras\w*|wip(?:e|es|ed|ing)|remov\w*|send\w*|sent|pay\w*|buy\w*|bought|"
    r"purchas\w*|checkout|transfer\w*|shut\s*down\w*|format\w*|uninstall\w*)\b",
    re.IGNORECASE,
)

# Words in a click label / the AI's reasoning that mark a "point of no return".
_DECISIVE_WORDS = re.compile(
    r"\b(delete|remove|erase|discard|send|post|publish|pay|buy|purchase|place order|checkout|"
    r"transfer|confirm|submit|uninstall|format|shut\s*down|restart|empty trash)\b",
    re.IGNORECASE,
)

# Hints that the AI is about to type a secret.
_SECRET_HINTS = re.compile(
    r"pass(word|code|phrase)|\bpin\b|\botp\b|one[- ]time code|\bcvv\b|\bcvc\b|"
    r"\bsecret\b|card number|credit card|debit card|\bssn\b|api key",
    re.IGNORECASE,
)
_CARD_NUMBER = re.compile(r"\b(?:\d[ -]?){13,19}\b")

# Commands that are refused outright, even if you would approve them.
# Matched against the lower-cased command with spaces collapsed.
_BLOCKED_COMMANDS: tuple[tuple[str, str], ...] = (
    (r"\brm\s+(?:-\S+\s+)*-[a-z]*r[a-z]*\b", "recursive delete (rm -r / rm -rf)"),
    (r"\brm\b.*--recursive", "recursive delete (rm --recursive)"),
    (r"\b(?:del|erase)\b.*\s/s\b", "recursive delete (del /s)"),
    (r"\b(?:rd|rmdir)\b.*\s/s\b", "recursive delete (rmdir /s)"),
    (r"\bremove-item\b.*-r(?:ecurse)?\b", "recursive delete (Remove-Item -Recurse)"),
    (r"\bfind\b.*\s-delete\b", "mass delete (find -delete)"),
    (r"\bshred\b", "shred"),
    (r"(?:^|[;&|(]\s*)format(?:\.com)?\s", "formatting a drive"),
    (r"\bformat-volume\b|\bclear-disk\b|\binitialize-disk\b|\bdiskpart\b", "disk tools"),
    (r"\bmkfs(?:\.\w+)?\b|\bwipefs\b|\bfdisk\b|\bparted\b", "disk formatting tools"),
    (r"\bdd\b.*\bof=/dev/", "writing raw data to a disk (dd)"),
    (r">\s*/dev/(?:sd|hd|nvme|disk|mmcblk)", "overwriting a disk device"),
    (r"\b(?:shutdown|poweroff|halt|reboot)\b", "shutdown / reboot"),
    (r"\binit\s+[06]\b", "shutdown / reboot (init)"),
    (r"\bsystemctl\s+(?:poweroff|reboot|halt|kexec)\b", "shutdown / reboot (systemctl)"),
    (r"\b(?:stop|restart)-computer\b", "shutdown / reboot (PowerShell)"),
    (r"\breg(?:\.exe)?\s+delete\b|\bremove-itemproperty\b", "deleting registry keys"),
    (r"\b(?:curl|wget|iwr|irm|invoke-webrequest|invoke-restmethod)\b.*\|\s*(?:sudo\s+)?(?:ba|z|da|k|fi)?sh\b",
     "running a downloaded script (curl | sh)"),
    (r"\b(?:curl|wget)\b.*\|\s*(?:python\d?|perl|ruby|node|php)\b", "running a downloaded script"),
    (r"\b(?:iex|invoke-expression)\b", "Invoke-Expression"),
    (r"\bbase64\s+(?:-d|--decode)\b.*\|\s*(?:ba|z)?sh\b", "running a hidden (base64) script"),
    (r":\(\)\s*\{.*\};\s*:", "fork bomb"),
    (r"\bch(?:mod|own|grp)\b.*\s-[a-z]*r[a-z]*\b.*\s(?:/|~|\$home)\s*$", "changing permissions of everything"),
    (r"\b(?:sudo|doas|pkexec|runas)\b|\bsu\s*(?:-|root)?\s*$", "admin rights (sudo/su)"),
    (r"\bkill(?:all)?\s+-9\s+-1\b", "killing every process"),
    (r"\bcrontab\s+-r\b", "deleting all scheduled jobs"),
    (r"\bbcdedit\b|\bvssadmin\b.*\bdelete\b|\bcipher\b.*\s/w\b|\bwmic\b.*\bdelete\b",
     "dangerous Windows system tools"),
    (r"\bmv\b.*\s/dev/null\b", "moving files into /dev/null"),
)
_BLOCKED_COMMAND_RES = tuple((re.compile(p), why) for p, why in _BLOCKED_COMMANDS)

_TYPING_SECRET_ACTIONS = frozenset({"type_text"})
_DECISIVE_ACTIONS = frozenset({"click", "double_click", "press_keys", "type_text"})


@dataclass(frozen=True)
class Verdict:
    """What the safety rules say about one action."""

    blocked: str | None = None   # reason; the action must not run at all
    confirm: str | None = None   # question to ask the user before running it
    sensitive: bool = False      # hide the typed text in chat messages and logs


def risky_task_reason(task: str) -> str | None:
    """Return the risky word in a task (e.g. "delete"), or None if it looks harmless."""
    match = _RISKY_TASK_WORDS.search(task)
    return match.group(0).lower() if match else None


def check_command(cmd: str) -> str | None:
    """Return why a shell command is blocked, or None if it may be offered for approval."""
    normalised = re.sub(r"\s+", " ", cmd.strip().lower())
    for pattern, why in _BLOCKED_COMMAND_RES:
        if pattern.search(normalised):
            return why
    return None


def _risky_keys(keys: list[str]) -> str | None:
    names = {key.strip().lower() for key in keys}
    if names & {"delete", "del"}:
        return "+".join(keys)
    if names & {"cmd", "command"} and "backspace" in names:  # macOS: move to Trash
        return "+".join(keys)
    # Alt+F4 / Cmd+Q aren't asked about: closing an app is usually what the task
    # wants, and apps ask about unsaved work themselves.
    return None


def assess_action(action: str, params: dict[str, Any], thought: str, last_label: str = "") -> Verdict:
    """Decide whether an AI action is blocked, needs approval, or can run directly.

    last_label is the label of the most recent click, so typing right after
    clicking a "Password" box is recognised as typing a secret.
    """
    if action == "run_command":
        cmd = str(params.get("cmd", ""))
        reason = check_command(cmd)
        if reason:
            return Verdict(blocked=f"{reason}: {cmd}")
        return Verdict(confirm=f"💻 Run this command on the laptop?\n\n{cmd}")

    context = " ".join(filter(None, [thought, str(params.get("label") or "")]))

    if action in _TYPING_SECRET_ACTIONS:
        text = str(params.get("text", ""))
        if _SECRET_HINTS.search(f"{context} {last_label}") or _CARD_NUMBER.search(text):
            return Verdict(
                confirm="🔑 The AI wants to type what looks like a password or other secret "
                "(hidden here). Allow it?",
                sensitive=True,
            )

    if action == "press_keys":
        combo = _risky_keys([str(k) for k in params.get("keys", [])])
        if combo:
            return Verdict(confirm=f"⌨️ The AI wants to press {combo}, which can delete or close things. Allow it?")

    if action in _DECISIVE_ACTIONS:
        match = _DECISIVE_WORDS.search(context)
        if match:
            what = params.get("label") or thought or action
            return Verdict(
                confirm=f"⚠️ This step may be hard to undo ({match.group(0).lower()}): {what}. Allow it?"
            )

    return Verdict()


def mask_params(params: dict[str, Any]) -> dict[str, Any]:
    """Copy of params with typed text hidden, for logs and chat messages."""
    return {key: ("••••••" if key == "text" else value) for key, value in params.items()}
