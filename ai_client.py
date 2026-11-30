"""AI providers behind one small interface.

    ai = create_ai_client(config)
    reply_text = await ai.complete(system_prompt, prompt, image_jpeg=None)

`GeminiClient` uses Google's free Gemini API; `OllamaClient` uses a local
Ollama server (offline). If AI_PROVIDER=gemini and OLLAMA_MODEL is also set,
Ollama is used automatically whenever Gemini fails.

Only the system prompt, the step prompt (task + action history) and, from
Phase 3, a JPEG screenshot are ever sent. Never API keys or file contents.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
from abc import ABC, abstractmethod
from typing import Awaitable, Callable

import httpx

from config import Config

log = logging.getLogger("phonepilot.ai")

MAX_ATTEMPTS = 5            # tries per request when rate-limited / server busy
BASE_DELAY_SECONDS = 2.0    # first back-off delay; doubles each retry
MAX_DELAY_SECONDS = 60.0
TEMPERATURE = 0.2           # low = more predictable actions
OLLAMA_TIMEOUT_SECONDS = 180.0

# Receives a short "waiting because..." message before each retry.
OnRetry = Callable[[str], Awaitable[None]]

NO_SPEECH = "NO_SPEECH"
# Deliberately neutral: telling the model the clip is "a computer instruction"
# made it invent commands ("Open Edge") for silent clips. Models can still
# mishear, so the bot always shows the transcript and asks before running it.
TRANSCRIBE_PROMPT = (
    "Transcribe the speech in this audio clip word for word, in the language it is spoken. "
    "Do not guess, complete or invent anything. Reply with ONLY the transcribed words, no "
    f"quotes or comments. If there are no clearly spoken words, reply with exactly: {NO_SPEECH}"
)


class AIError(Exception):
    """The AI could not answer. The message is shown to the user as-is."""


class RetryableAIError(AIError):
    """A temporary problem (rate limit, busy server, network) worth retrying."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class AIClient(ABC):
    """Common interface: send a prompt (plus optional JPEG), get the reply text."""

    name: str = "AI"

    async def complete(
        self,
        system_prompt: str,
        prompt: str,
        image_jpeg: bytes | None = None,
        on_retry: OnRetry | None = None,
    ) -> str:
        """Ask the model, retrying temporary failures with exponential back-off.

        on_retry (optional) is told about each wait, so the user knows why it's slow.
        """
        return await self._with_retries(
            lambda: self._complete_once(system_prompt, prompt, image_jpeg), on_retry
        )

    async def transcribe(self, audio: bytes, mime_type: str, on_retry: OnRetry | None = None) -> str:
        """Turn a voice message into text. Raises AIError if unclear or unsupported."""
        text = await self._with_retries(lambda: self._transcribe_once(audio, mime_type), on_retry)
        text = text.strip().strip('"“”').strip()
        if not text or text.upper().startswith(NO_SPEECH):
            raise AIError("I couldn't make out a task in that voice message. Please try again or type it.")
        return text

    async def _transcribe_once(self, audio: bytes, mime_type: str) -> str:
        """One transcription request. Providers that can't hear audio keep this default."""
        raise AIError(f"{self.name} can't understand voice messages. Please type the task instead.")

    async def _with_retries(self, call: Callable[[], Awaitable[str]], on_retry: OnRetry | None) -> str:
        """Run `call`, retrying RetryableAIError with exponential back-off."""
        delay = BASE_DELAY_SECONDS
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return await call()
            except RetryableAIError as exc:
                if attempt == MAX_ATTEMPTS:
                    raise AIError(f"{exc} Gave up after {MAX_ATTEMPTS} tries.") from exc
                pause = min(exc.retry_after or delay, MAX_DELAY_SECONDS) + random.uniform(0, 0.5)
                log.warning("%s: %s Retrying in %.1fs (%d/%d)", self.name, exc, pause, attempt, MAX_ATTEMPTS)
                if on_retry is not None:
                    try:
                        await on_retry(f"{exc} Retrying in {pause:.0f}s ({attempt}/{MAX_ATTEMPTS - 1})…")
                    except Exception:  # noqa: BLE001 - a failed notice must not stop the retry
                        log.exception("on_retry callback failed")
                await asyncio.sleep(pause)
                delay = min(delay * 2, MAX_DELAY_SECONDS)
        raise AIError("No reply from the AI.")  # not reached; keeps type checkers happy

    @abstractmethod
    async def _complete_once(self, system_prompt: str, prompt: str, image_jpeg: bytes | None) -> str:
        """One request, no retries. Raise RetryableAIError for temporary problems."""


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #
_RETRY_DELAY = re.compile(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s")


class GeminiClient(AIClient):
    """Google Gemini through the official google-genai SDK."""

    name = "Gemini"

    def __init__(self, api_key: str, model: str) -> None:
        from google import genai  # imported here so Ollama-only setups don't need it

        self._client = genai.Client(api_key=api_key)
        self.model = model

    async def _complete_once(self, system_prompt: str, prompt: str, image_jpeg: bytes | None) -> str:
        from google.genai import errors, types

        parts = [types.Part.from_text(text=prompt)]
        if image_jpeg:
            parts.append(types.Part.from_bytes(data=image_jpeg, mime_type="image/jpeg"))
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=TEMPERATURE,
        )
        try:
            response = await self._client.aio.models.generate_content(
                model=self.model,
                contents=[types.Content(role="user", parts=parts)],
                config=config,
            )
        except errors.APIError as exc:
            raise self._translate_error(exc) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise RetryableAIError(f"Network problem reaching Gemini ({type(exc).__name__}).") from exc
        # .text is None when the reply was blocked or empty; the agent treats
        # that as an invalid reply and asks once more.
        return response.text or ""

    async def _transcribe_once(self, audio: bytes, mime_type: str) -> str:
        from google.genai import errors, types

        parts = [
            types.Part.from_text(text=TRANSCRIBE_PROMPT),
            types.Part.from_bytes(data=audio, mime_type=mime_type),
        ]
        try:
            response = await self._client.aio.models.generate_content(
                model=self.model,
                contents=[types.Content(role="user", parts=parts)],
                config=types.GenerateContentConfig(temperature=0.0),
            )
        except errors.APIError as exc:
            raise self._translate_error(exc) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise RetryableAIError(f"Network problem reaching Gemini ({type(exc).__name__}).") from exc
        return response.text or ""

    def _translate_error(self, exc: Exception) -> AIError:
        """Turn a Gemini API error into a friendly (and maybe retryable) AIError."""
        code = getattr(exc, "code", None)
        message = str(getattr(exc, "message", "") or exc)
        if code == 429:
            match = _RETRY_DELAY.search(str(getattr(exc, "details", "")))
            retry_after = float(match.group(1)) if match else None
            return RetryableAIError(
                "Gemini's free-tier rate limit was reached.", retry_after=retry_after
            )
        if code in (500, 502, 503, 504):
            return RetryableAIError("Gemini is busy right now.")
        if code == 400 and "api key" in message.lower():
            return AIError("Gemini rejected the API key. Check GEMINI_API_KEY in .env.")
        if code in (401, 403):
            return AIError("Gemini refused access. Check GEMINI_API_KEY in .env.")
        if code == 404:
            return AIError(
                f"Gemini model '{self.model}' isn't available for your key. Set GEMINI_MODEL "
                f"in .env to one that is, e.g. gemini-3.5-flash-lite or gemini-3.5-flash."
            )
        return AIError(f"Gemini error {code}: {message[:200]}")


# --------------------------------------------------------------------------- #
# Ollama
# --------------------------------------------------------------------------- #
class OllamaClient(AIClient):
    """A local model served by Ollama (https://ollama.com). Works offline."""

    name = "Ollama"

    def __init__(self, host: str, model: str) -> None:
        self.host = host.rstrip("/")
        self.model = model

    async def _complete_once(self, system_prompt: str, prompt: str, image_jpeg: bytes | None) -> str:
        user_message: dict[str, object] = {"role": "user", "content": prompt}
        if image_jpeg:
            user_message["images"] = [base64.b64encode(image_jpeg).decode("ascii")]
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system_prompt}, user_message],
            "format": "json",
            "stream": False,
            "options": {"temperature": TEMPERATURE},
        }
        try:
            async with httpx.AsyncClient(timeout=OLLAMA_TIMEOUT_SECONDS) as http:
                response = await http.post(f"{self.host}/api/chat", json=payload)
        except httpx.ConnectError as exc:
            raise AIError(f"Can't reach Ollama at {self.host}. Is it running? (start it with: ollama serve)") from exc
        except httpx.TimeoutException as exc:
            raise RetryableAIError("Ollama took too long to answer.") from exc
        except httpx.HTTPError as exc:
            raise RetryableAIError(f"Network problem reaching Ollama ({type(exc).__name__}).") from exc

        if response.status_code == 404:
            raise AIError(f"Ollama model '{self.model}' isn't installed. Run: ollama pull {self.model}")
        if response.status_code >= 500:
            raise RetryableAIError(f"Ollama server error {response.status_code}.")
        if response.status_code != 200:
            raise AIError(f"Ollama error {response.status_code}: {response.text[:200]}")
        try:
            return str(response.json().get("message", {}).get("content", ""))
        except ValueError as exc:
            raise AIError("Ollama sent a reply that isn't JSON.") from exc


# --------------------------------------------------------------------------- #
# Fallback + factory
# --------------------------------------------------------------------------- #
class FallbackClient(AIClient):
    """Try the primary provider; if it fails completely, use the backup."""

    def __init__(self, primary: AIClient, backup: AIClient) -> None:
        self.primary = primary
        self.backup = backup
        self.name = f"{primary.name} (backup: {backup.name})"

    async def complete(
        self,
        system_prompt: str,
        prompt: str,
        image_jpeg: bytes | None = None,
        on_retry: OnRetry | None = None,
    ) -> str:
        try:
            return await self.primary.complete(system_prompt, prompt, image_jpeg, on_retry)
        except AIError as primary_error:
            log.warning("%s failed (%s); trying %s", self.primary.name, primary_error, self.backup.name)
            if on_retry is not None:
                await on_retry(f"{self.primary.name} failed, switching to {self.backup.name}…")
            try:
                return await self.backup.complete(system_prompt, prompt, image_jpeg, on_retry)
            except AIError as backup_error:
                raise AIError(
                    f"{self.primary.name}: {primary_error} {self.backup.name}: {backup_error}"
                ) from backup_error

    async def _complete_once(self, system_prompt: str, prompt: str, image_jpeg: bytes | None) -> str:
        raise NotImplementedError  # complete() is overridden

    async def transcribe(self, audio: bytes, mime_type: str, on_retry: OnRetry | None = None) -> str:
        """Only the primary (Gemini) can hear audio; Ollama has no speech support."""
        return await self.primary.transcribe(audio, mime_type, on_retry)


def create_ai_client(config: Config) -> AIClient:
    """Build the AI client chosen in .env. Raises AIError if it isn't set up."""
    if config.ai_provider == "ollama":
        if not config.ollama_model:
            raise AIError("AI_PROVIDER is ollama but OLLAMA_MODEL is empty in .env (e.g. qwen2.5vl:7b).")
        return OllamaClient(config.ollama_host, config.ollama_model)

    if not config.gemini_api_key:
        raise AIError(
            "GEMINI_API_KEY is empty in .env. Get a free key at https://aistudio.google.com/apikey"
        )
    gemini = GeminiClient(config.gemini_api_key, config.gemini_model)
    if config.ollama_model:
        return FallbackClient(gemini, OllamaClient(config.ollama_host, config.ollama_model))
    return gemini
