from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import httpx

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_CONNECT_TIMEOUT_SECONDS = 30.0
_READ_TIMEOUT_SECONDS = 600.0


@dataclass(frozen=True)
class TranscriptionResult:
    text: str | None


@dataclass(frozen=True)
class ChatMessage:
    content: str | None


@dataclass(frozen=True)
class ChatChoice:
    message: ChatMessage


@dataclass(frozen=True)
class ChatCompletionResult:
    choices: list[ChatChoice]


class AudioTranscriptionsResource:
    """Minimal synchronous client for ``POST /audio/transcriptions``."""

    def __init__(self, http_client: httpx.Client) -> None:
        self._http = http_client

    def create(
        self,
        *,
        file: BinaryIO,
        model: str,
        prompt: str | None = None,
    ) -> TranscriptionResult:
        raw_name = getattr(file, "name", None)
        filename = Path(str(raw_name)).name if raw_name else "audio.m4a"
        if not filename:
            filename = "audio.m4a"
        data = {"model": model}
        if prompt:
            data["prompt"] = prompt

        mime_type = (
            "audio/mp4" if Path(filename).suffix.lower() == ".m4a" else "application/octet-stream"
        )
        response = self._http.post(
            "/audio/transcriptions",
            data=data,
            files={"file": (filename, file, mime_type)},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or "text" not in payload:
            raise TypeError("transcription response JSON is missing 'text'")
        text = payload["text"]
        if text is not None and not isinstance(text, str):
            raise TypeError("transcription response 'text' must be a string or null")
        return TranscriptionResult(text=text)


class AudioResource:
    def __init__(self, http_client: httpx.Client) -> None:
        self.transcriptions = AudioTranscriptionsResource(http_client)


class ChatCompletionsResource:
    """Minimal synchronous client for ``POST /chat/completions``."""

    def __init__(self, http_client: httpx.Client) -> None:
        self._http = http_client

    def create(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
    ) -> ChatCompletionResult:
        response = self._http.post(
            "/chat/completions",
            json={"model": model, "messages": messages},
        )
        response.raise_for_status()
        payload = response.json()
        raw_choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(raw_choices, list) or not raw_choices:
            raise TypeError("chat completion response JSON is missing non-empty 'choices'")
        first = raw_choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        if not isinstance(message, dict):
            raise TypeError("chat completion choice is missing 'message'")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise TypeError("chat completion message 'content' must be a string or null")
        return ChatCompletionResult(choices=[ChatChoice(message=ChatMessage(content=content))])


class ChatResource:
    def __init__(self, http_client: httpx.Client) -> None:
        self.completions = ChatCompletionsResource(http_client)


class OpenAI:
    """Lightweight OpenAI REST client backed directly by ``httpx.Client``."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        normalized_base = (base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        headers = {"User-Agent": "stt-vault/0.1"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = httpx.Client(
            base_url=normalized_base,
            headers=headers,
            timeout=httpx.Timeout(_READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )
        self.audio = AudioResource(self._http)
        self.chat = ChatResource(self._http)

    def close(self) -> None:
        self._http.close()


__all__ = [
    "ChatChoice",
    "ChatCompletionResult",
    "ChatMessage",
    "DEFAULT_OPENAI_BASE_URL",
    "OpenAI",
    "TranscriptionResult",
]
