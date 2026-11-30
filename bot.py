"""Telegram front end for PhonePilot.

This module only translates Telegram messages into calls to `actions` and
`agent.TaskRunner`, and sends the results back. No mouse/keyboard code lives
here, so a different front end (e.g. a WebSocket server for an Android app)
can reuse everything else unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import socket
from io import BytesIO
from typing import Any, Callable

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    MenuButtonWebApp,
    Message,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatAction, ParseMode
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import actions
from agent import TaskBusyError, TaskRunner, run_ai_task
from ai_client import AIClient, AIError, create_ai_client
from config import Config
from live_server import LiveServer
from safety import is_authorized, log_action, log_unauthorized
from tunnel import QuickTunnel

log = logging.getLogger("phonepilot.bot")

# Screenshots sent to the phone are shrunk to this width (Telegram compresses anyway).
PHONE_SCREENSHOT_WIDTH = 1920

HELP_TEXT = (
    "🚀 <b>PhonePilot</b> — your laptop remote\n\n"
    "💬 <b>Just write what you want</b>, e.g. <i>open YouTube and search lofi music</i>. "
    "The AI does it step by step.\n"
    "🎤 <b>Or send a voice message</b> with the task.\n"
    "🛡️ Risky steps wait for your ✅ Allow / ❌ Deny.\n\n"
    "📱 /live — live screen: tap, scroll and type with your fingers\n"
    "📊 /status — what PhonePilot is doing now\n"
    "📸 /screenshot — see the screen\n"
    "📂 /open <i>app</i> — open an app, e.g. <code>/open firefox</code>\n"
    "⌨️ /type <i>text</i> — type text, e.g. <code>/type hello</code>\n"
    "🎹 /key <i>keys</i> — press keys, e.g. <code>/key ctrl+c</code>, "
    "<code>/key alt+tab</code>, <code>/key ctrl+l enter</code>\n"
    "🌐 /url <i>link</i> — open a link, e.g. <code>/url youtube.com</code>\n"
    "🔒 /lock — lock the laptop\n"
    "🛑 /stop — stop whatever is running right now\n"
    "❓ /help — show this message\n\n"
    "🆘 Emergency stop on the laptop: move the mouse into any screen corner."
)

BOT_COMMANDS: list[BotCommand] = [
    BotCommand("live", "Live screen: see and touch-control the laptop"),
    BotCommand("status", "What PhonePilot is doing now"),
    BotCommand("screenshot", "See the laptop screen"),
    BotCommand("open", "Open an app"),
    BotCommand("type", "Type text"),
    BotCommand("key", "Press keys, e.g. ctrl+c"),
    BotCommand("url", "Open a link in the browser"),
    BotCommand("lock", "Lock the laptop"),
    BotCommand("stop", "Stop the running task"),
    BotCommand("help", "Show help"),
]


CONFIRM_TIMEOUT_SECONDS = 120  # unanswered approval requests count as "Deny"
_CONFIRM_PREFIX = "confirm"
MAX_VOICE_SECONDS = 120        # longer voice notes are refused
PORT_RETRIES = 10              # live screen: tries to get its port ...
PORT_RETRY_SECONDS = 1.5       # ... this far apart (~15 s in total)


def _format_duration(seconds: float) -> str:
    """65.2 -> '1m 05s'."""
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


class OwnerChat:
    """Lets the AI-task code "reply" in the owner's chat without an incoming message.

    Used for tasks started from the live screen app. It has the same
    reply_text / reply_photo methods as a Telegram Message.
    """

    def __init__(self, bot: Any, chat_id: int) -> None:
        self.bot = bot
        self.chat_id = chat_id

    async def reply_text(self, text: str, reply_markup: Any = None) -> Message:
        return await self.bot.send_message(chat_id=self.chat_id, text=text, reply_markup=reply_markup)

    async def reply_photo(self, photo: Any, filename: str | None = None, caption: str | None = None,
                          reply_markup: Any = None) -> Message:
        return await self.bot.send_photo(chat_id=self.chat_id, photo=photo, filename=filename,
                                         caption=caption, reply_markup=reply_markup)


class Confirmations:
    """✅ Allow / ❌ Deny questions sent as Telegram inline buttons.

    `ask()` sends the question and waits; the button handler calls `resolve()`.
    """

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[bool]] = {}

    async def ask(
        self,
        message: Message | OwnerChat,
        question: str,
        photo: bytes | None = None,
        labels: tuple[str, str] = ("✅ Allow", "❌ Deny"),
        cancelled_status: str = "🛑 Task stopped.",
    ) -> bool:
        """Send the question (with an optional screenshot) and wait for a button press."""
        request_id = secrets.token_hex(6)
        yes_label, no_label = labels
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(yes_label, callback_data=f"{_CONFIRM_PREFIX}:{request_id}:y"),
                InlineKeyboardButton(no_label, callback_data=f"{_CONFIRM_PREFIX}:{request_id}:n"),
            ]]
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            if photo:
                sent = await message.reply_photo(
                    photo=BytesIO(photo), filename="screen.jpg",
                    caption=question[:1000], reply_markup=keyboard,
                )
            else:
                sent = await message.reply_text(question, reply_markup=keyboard)
            try:
                return await asyncio.wait_for(future, CONFIRM_TIMEOUT_SECONDS)
            except TimeoutError:
                await _mark_answered(sent, "⌛ No answer in 2 minutes, so denied.")
                return False
            except asyncio.CancelledError:
                # /stop while waiting: grey out the buttons in the background.
                asyncio.get_running_loop().create_task(_mark_answered(sent, cancelled_status))
                raise
        finally:
            self._pending.pop(request_id, None)

    def resolve(self, request_id: str, allowed: bool) -> bool:
        """Deliver a button press. Returns False if the request already expired."""
        future = self._pending.get(request_id)
        if future is None or future.done():
            return False
        future.set_result(allowed)
        return True


async def _mark_answered(message: Message, status: str) -> None:
    """Remove the buttons from a question and append the outcome."""
    try:
        if message.photo:
            await message.edit_caption(caption=f"{message.caption or ''}\n\n{status}"[:1024])
        else:
            await message.edit_text(f"{message.text or ''}\n\n{status}")
    except Exception:  # noqa: BLE001 - cosmetic only (message too old, deleted, ...)
        log.debug("Could not update confirmation message", exc_info=True)


def command_argument(message: Message | None) -> str:
    """Everything after the command word, keeping spaces and new lines inside it."""
    text = (message.text or "") if message else ""
    parts = text.split(maxsplit=1)
    return parts[1] if len(parts) > 1 else ""


class PhonePilotBot:
    """Holds the config and task runner, and owns all Telegram handlers."""

    def __init__(self, config: Config, runner: TaskRunner | None = None) -> None:
        self.config = config
        self.runner = runner or TaskRunner()
        self._ai: AIClient | None = None  # created on the first plain-English task
        self.confirmations = Confirmations()
        # Live screen (Telegram Mini App): local server + public HTTPS address.
        self.live: LiveServer | None = None
        self.tunnel: QuickTunnel | None = None
        self.live_url: str | None = None
        self.live_problem: str = ""
        self._live_task: asyncio.Task[None] | None = None
        self._app: Application | None = None

    def _get_ai(self) -> AIClient:
        """Create the AI client once. Raises AIError if .env isn't set up for it."""
        if self._ai is None:
            self._ai = create_ai_client(self.config)
        return self._ai

    # ------------------------------------------------------------------ setup
    def build_application(self) -> Application:
        """Create the Telegram application with every handler registered."""
        app = (
            ApplicationBuilder()
            .token(self.config.telegram_bot_token)
            # Handle messages in parallel so /stop is processed while a task runs.
            .concurrent_updates(True)
            .post_init(self._post_init)
            .post_stop(self._post_stop)
            .build()
        )

        # Group -1 runs before everything else: drop messages from strangers.
        app.add_handler(TypeHandler(Update, self.guard), group=-1)

        commands: dict[str, Callable[[Update, ContextTypes.DEFAULT_TYPE], Any]] = {
            "start": self.cmd_help,
            "help": self.cmd_help,
            "screenshot": self.cmd_screenshot,
            "open": self.cmd_open,
            "type": self.cmd_type,
            "key": self.cmd_key,
            "url": self.cmd_url,
            "lock": self.cmd_lock,
            "stop": self.cmd_stop,
            "status": self.cmd_status,
            "live": self.cmd_live,
        }
        for name, handler in commands.items():
            app.add_handler(CommandHandler(name, handler))

        app.add_handler(CallbackQueryHandler(self.on_confirm_button, pattern=f"^{_CONFIRM_PREFIX}:"))
        app.add_handler(MessageHandler(filters.COMMAND, self.unknown_command))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text))
        app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self.on_voice))
        app.add_error_handler(self.on_error)
        return app

    async def _post_init(self, app: Application) -> None:
        """Show the command list in Telegram's "/" menu and say hello."""
        self._app = app
        await app.bot.set_my_commands(BOT_COMMANDS)
        me = await app.bot.get_me()
        log.info("Connected to Telegram as @%s", me.username)
        await self._tell_owner(app, f"🟢 PhonePilot is online on {socket.gethostname()}. Send /help to begin.")
        if self.config.live_enabled:
            # The tunnel can take a while; don't hold up the bot for it.
            self._live_task = asyncio.create_task(self._start_live(app))
        else:
            self.live_problem = "Live screen is turned off (LIVE_SCREEN=off in .env)."

    async def _start_live(self, app: Application) -> None:
        """Start the live-screen server and its HTTPS address, then offer the button."""
        self.live = LiveServer(
            self.config.telegram_bot_token, self.config.allowed_user_id, self.runner, self.config.live_port
        )
        self.live.on_ask = self._ask_from_live
        # Right after a restart the old copy may still be releasing the port; keep trying briefly.
        for attempt in range(1, PORT_RETRIES + 1):
            try:
                await self.live.start()
                break
            except OSError as exc:
                if attempt == PORT_RETRIES:
                    self.live = None
                    self.live_problem = (
                        f"Live screen couldn't start: port {self.config.live_port} is in use by another "
                        f"program ({exc.strerror or exc}). Close it, or set another LIVE_PORT in .env."
                    )
                    log.warning(self.live_problem)
                    return
                if attempt == 1:
                    log.info("Port %d is busy (maybe the previous PhonePilot is still closing); retrying…",
                             self.config.live_port)
                await asyncio.sleep(PORT_RETRY_SECONDS)
        if self.config.live_public_url:
            self.live_url = self.config.live_public_url
        else:
            self.tunnel = QuickTunnel(self.config.live_port)
            try:
                self.live_url = await self.tunnel.start()
            except RuntimeError as exc:
                self.tunnel, self.live_problem = None, f"Live screen needs an HTTPS address: {exc}"
                log.warning(self.live_problem)
                return
        try:
            await app.bot.set_chat_menu_button(
                chat_id=self.config.allowed_user_id,
                menu_button=MenuButtonWebApp(text="📱 Live", web_app=WebAppInfo(url=self.live_url)),
            )
        except Exception as exc:  # noqa: BLE001 - the /live command still works without it
            log.info("Couldn't set the Live menu button (%s)", exc)
        try:
            await app.bot.send_message(
                chat_id=self.config.allowed_user_id,
                text="📱 Live screen is ready: see and control your laptop with your fingers.",
                reply_markup=self._live_keyboard(),
            )
        except Exception as exc:  # noqa: BLE001
            log.info("Couldn't send the live screen button (%s)", exc)

    def _live_keyboard(self) -> InlineKeyboardMarkup:
        assert self.live_url is not None
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("📱 Open live screen", web_app=WebAppInfo(url=self.live_url))]]
        )

    async def _post_stop(self, app: Application) -> None:
        """Let the owner know the laptop stopped listening (Ctrl+C, logout, shutdown).

        Runs after polling stops but before the HTTP connection is closed.
        """
        await self.runner.stop()
        if self._live_task is not None:
            self._live_task.cancel()
        if self.live_url:
            try:  # the address dies with us; put the normal "/" menu back
                await app.bot.set_chat_menu_button(chat_id=self.config.allowed_user_id, menu_button=MenuButtonCommands())
            except Exception:  # noqa: BLE001
                pass
        if self.tunnel is not None:
            await self.tunnel.stop()
        if self.live is not None:
            await self.live.stop()
        await asyncio.to_thread(actions.stop_screencast)  # remove GNOME's "sharing" icon
        await self._tell_owner(app, "🔴 PhonePilot went offline.")

    async def _tell_owner(self, app: Application, text: str) -> None:
        """Message ALLOWED_USER_ID. Fails quietly if they never pressed Start on the bot."""
        try:
            await asyncio.wait_for(
                app.bot.send_message(chat_id=self.config.allowed_user_id, text=text), timeout=10
            )
        except Exception as exc:  # noqa: BLE001 - a hello message is never worth crashing for
            log.info("Could not message the owner (%s). Press Start on the bot in Telegram.", exc)

    # --------------------------------------------------------------- security
    async def guard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Silently ignore anyone who is not ALLOWED_USER_ID."""
        user = update.effective_user
        if is_authorized(user.id if user else None, self.config.allowed_user_id):
            return
        message = update.effective_message
        log_unauthorized(
            user.id if user else None,
            user.username if user else None,
            message.text if message else None,
        )
        raise ApplicationHandlerStop  # no other handler runs, no reply is sent

    # ---------------------------------------------------------------- helpers
    async def _reply(self, update: Update, text: str, html: bool = False) -> None:
        if update.effective_message:
            await update.effective_message.reply_text(
                text, parse_mode=ParseMode.HTML if html else None
            )

    async def _start_action(
        self,
        update: Update,
        command: str,
        action_name: str,
        params: dict[str, Any],
        func: Callable[..., str],
        *args: Any,
    ) -> None:
        """Run a blocking action from `actions` as a stoppable background task."""
        message = update.effective_message
        source = f"telegram:/{command}"

        async def notify(text: str) -> None:
            if message:
                await message.reply_text(text)

        async def job() -> str:
            try:
                result = await asyncio.to_thread(func, *args)
            except asyncio.CancelledError:
                log_action(source, action_name, params, "stopped")
                raise
            except actions.ActionError as exc:
                log_action(source, action_name, params, f"error: {exc}")
                raise
            log_action(source, action_name, params, "ok")
            return f"✅ {result}"

        try:
            await self.runner.start(f"/{command}", job, notify)
        except TaskBusyError as exc:
            await self._reply(update, f"⏳ Still busy with {exc}. Send /stop first.")

    # --------------------------------------------------------------- commands
    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._reply(update, HELP_TEXT, html=True)

    async def cmd_screenshot(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if message is None:
            return
        await message.chat.send_action(ChatAction.UPLOAD_PHOTO)
        try:
            shot = await asyncio.to_thread(actions.take_screenshot, PHONE_SCREENSHOT_WIDTH)
            photo = await asyncio.to_thread(shot.to_jpeg)
        except actions.ActionError as exc:
            log_action("telegram:/screenshot", "screenshot", {}, f"error: {exc}")
            await message.reply_text(f"⚠️ {exc}")
            return
        log_action("telegram:/screenshot", "screenshot", {}, "ok")
        await message.reply_photo(
            photo=BytesIO(photo),
            filename="screen.jpg",
            caption=f"🖥️ Screen ({shot.width}×{shot.height})",
        )

    async def cmd_open(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        name = command_argument(update.effective_message).strip()
        if not name:
            await self._reply(update, "📂 Which app? e.g. /open notepad")
            return
        await self._start_action(update, "open", "open_app", {"name": name}, actions.open_app, name)

    async def cmd_type(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text = command_argument(update.effective_message)
        if not text:
            await self._reply(update, "⌨️ What should I type? e.g. /type hello world")
            return
        await self._start_action(update, "type", "type_text", {"text": text}, actions.type_text, text)

    async def cmd_key(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        raw = command_argument(update.effective_message).strip()
        if not raw:
            await self._reply(update, "🎹 Which keys? e.g. /key ctrl+c or /key alt+tab")
            return
        try:
            combos = actions.parse_key_sequence(raw)  # fail fast on typos
        except actions.ActionError as exc:
            await self._reply(update, f"⚠️ {exc}")
            return
        await self._start_action(
            update, "key", "press_keys", {"keys": raw}, actions.press_key_sequence, combos
        )

    async def cmd_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        link = command_argument(update.effective_message).strip()
        if not link:
            await self._reply(update, "🌐 Which link? e.g. /url youtube.com")
            return
        await self._start_action(update, "url", "open_url", {"url": link}, actions.open_url, link)

    async def cmd_lock(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._start_action(update, "lock", "lock_screen", {}, actions.lock_screen)

    async def cmd_live(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Send the button that opens the live screen Mini App."""
        message = update.effective_message
        if message is None:
            return
        if self.live_url:
            await message.reply_text(
                "📱 Tap to open the live screen.\n"
                "Tap = click · Hold = right-click · Drag = scroll · Pinch = zoom",
                reply_markup=self._live_keyboard(),
            )
        elif self.live_problem:
            await message.reply_text(f"⚠️ {self.live_problem}")
        else:
            await message.reply_text("⏳ The live screen is still starting. Try again in a few seconds.")

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Is a task running, and which step is it on?"""
        await self._reply(update, self.status_text())

    def status_text(self) -> str:
        """Plain-text status, e.g. for /status."""
        ai = self._ai.name if self._ai else self.config.ai_provider.capitalize()
        model = self.config.ollama_model if self.config.ai_provider == "ollama" else self.config.gemini_model
        footer = f"\n\n🧠 AI: {ai} ({model}) · max {self.config.max_steps} steps"
        info = self.runner.info
        if info is None:
            return f"😴 Idle. Send me a task!{footer}"
        lines = [f"⚙️ Working on {info.name}"]
        if info.detail:
            lines.append(f"📝 “{info.detail[:200]}”")
        if info.step:
            lines.append(f"🔹 Step {info.step} of max {self.config.max_steps}: {info.step_description}")
        else:
            lines.append("🔹 Getting started…")
        lines.append(f"⏱️ Running for {_format_duration(info.elapsed_seconds)}")
        lines.append("Send /stop to cancel.")
        return "\n".join(lines) + footer

    async def cmd_stop(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        stopped = await self.runner.stop()
        log_action("telegram:/stop", "stop", {"task": stopped or "-"}, "ok")
        if stopped:
            await self._reply(update, f"🛑 Stopped {stopped}.")
        else:
            await self._reply(update, "😴 Nothing is running.")

    # ------------------------------------------------------- other messages
    async def unknown_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self._reply(update, "🤔 I don't know that command. Send /help to see what I can do.")

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Any normal message is a plain-English task for the AI."""
        message = update.effective_message
        task = (message.text or "").strip() if message else ""
        if message is None or not task:
            return
        try:
            ai = self._get_ai()
        except AIError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        await self._start_ai_task(message, ai, task)

    async def on_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A voice note (or audio file): transcribe it with the AI, then run it as a task."""
        message = update.effective_message
        audio = (message.voice or message.audio) if message else None
        if message is None or audio is None:
            return
        if audio.duration and audio.duration > MAX_VOICE_SECONDS:
            await message.reply_text(f"🎤 Please keep voice tasks under {MAX_VOICE_SECONDS} seconds.")
            return
        if self.runner.is_running:
            await message.reply_text("⏳ Still busy with the current task. Send /stop first.")
            return
        try:
            ai = self._get_ai()
        except AIError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return

        await message.chat.send_action(ChatAction.TYPING)
        try:
            telegram_file = await audio.get_file()
            data = bytes(await telegram_file.download_as_bytearray())
            task = await ai.transcribe(data, audio.mime_type or "audio/ogg")
        except AIError as exc:
            log_action("telegram:voice", "transcribe", {"seconds": audio.duration}, f"error: {exc}")
            await message.reply_text(f"🎤❌ {exc}")
            return
        log_action("telegram:voice", "transcribe", {"seconds": audio.duration, "text": task}, "ok")
        # Speech recognition can mishear, and on silence it may even invent words,
        # so a voice task only runs after you've seen and approved the transcript.
        approved = await self.confirmations.ask(
            message, f"🎤 I heard:\n“{task}”\n\nRun this task?", labels=("▶️ Run it", "❌ Cancel")
        )
        log_action("telegram:voice", "confirmation", {"text": task}, "allowed" if approved else "denied")
        if approved:
            await self._start_ai_task(message, ai, task)

    async def _start_ai_task(self, message: Message | OwnerChat, ai: AIClient, task: str) -> None:
        """Run a plain-English task in the background, replying in the same chat.

        Progress also appears in the live screen app when it's open, and approval
        questions are asked in both places: whichever you answer first counts.
        """

        async def notify(text: str) -> None:
            await message.reply_text(text)
            if self.live is not None:
                await self.live.push(text)

        async def notify_photo(photo: bytes, caption: str) -> None:
            await message.reply_photo(photo=BytesIO(photo), filename="screen.jpg", caption=caption)
            if self.live is not None:
                await self.live.push(caption)

        async def confirm(question: str, photo: bytes | None) -> bool:
            return await self._confirm_anywhere(message, question, photo)

        async def job() -> None:
            await notify(f"🧠 On it! Looking at the screen with {ai.name}… (send /stop to cancel)")
            await run_ai_task(
                task,
                ai,
                self.config.max_steps,
                notify,
                on_step=self.runner.set_step,
                notify_photo=notify_photo,
                confirm=confirm,
            )

        try:
            await self.runner.start("AI task", job, notify, detail=task)
        except TaskBusyError as exc:
            await message.reply_text(f"⏳ Still busy with {exc}. Send /stop first.")

    async def _confirm_anywhere(self, message: Message | OwnerChat, question: str, photo: bytes | None) -> bool:
        """Ask in the chat and, if it's open, in the live screen app; first answer wins."""
        asks = {asyncio.create_task(
            self.confirmations.ask(message, question, photo, cancelled_status="📱 Answered on the live screen.")
        )}
        if self.live is not None and self.live.has_viewer:
            asks.add(asyncio.create_task(self.live.ask_confirm(question)))
        try:
            done, pending = await asyncio.wait(asks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:  # /stop while waiting
            for ask in asks:
                ask.cancel()
            raise
        for ask in pending:
            ask.cancel()
        return bool(next(iter(done)).result())

    async def _ask_from_live(self, task: str) -> str | None:
        """An AI task typed in the live screen app. Returns an error message or None."""
        try:
            ai = self._get_ai()
        except AIError as exc:
            return str(exc)
        if self._app is None:
            return "PhonePilot isn't connected to Telegram yet."
        chat = OwnerChat(self._app.bot, self.config.allowed_user_id)
        await chat.reply_text(f"📱 Task from the live screen: “{task}”")
        await self._start_ai_task(chat, ai, task)
        return None

    async def on_confirm_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle a ✅ Allow / ❌ Deny press (the guard already checked who pressed it)."""
        query = update.callback_query
        if query is None or not query.data:
            return
        try:
            _, request_id, answer = query.data.split(":")
        except ValueError:
            await query.answer()
            return
        allowed = answer == "y"
        delivered = self.confirmations.resolve(request_id, allowed)
        if not delivered:
            status = "⌛ This request has expired."
        else:
            status = "✅ Allowed" if allowed else "❌ Denied"
        await query.answer(status)
        if isinstance(query.message, Message):
            await _mark_answered(query.message, status)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Log errors. Brief network drops are retried automatically, so keep those short."""
        if isinstance(context.error, Conflict):
            log.error(
                "Telegram says another program is using this bot token right now (another "
                "PhonePilot window, the autostart service, or another computer). Stop the other "
                "copy; this one keeps retrying."
            )
            return
        if isinstance(context.error, (NetworkError, TimedOut)):
            log.warning("Telegram connection hiccup (%s); retrying automatically.", context.error)
            return
        log.error("Error while handling an update", exc_info=context.error)
