import io
import json

import httpx
import pytest

from stt_vault.processing.openai_client import OpenAI
from stt_vault.workers.worker_failure import classify_worker_failure


def test_openai_client_transcriptions_posts_multipart_with_auth_and_prompt() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["content_type"] = request.headers.get("content-type")
        captured["body"] = request.read()
        return httpx.Response(200, json={"text": "hello world"})

    client = OpenAI(
        api_key="sk-test",
        base_url="https://proxy.example/v1/",
        transport=httpx.MockTransport(handler),
    )

    audio = io.BytesIO(b"fake-m4a-bytes")
    audio.name = "/tmp/chunk-000001.m4a"
    result = client.audio.transcriptions.create(
        file=audio,
        model="gpt-4o-transcribe",
        prompt="speaker notes",
    )

    assert result.text == "hello world"
    assert captured["url"] == "https://proxy.example/v1/audio/transcriptions"
    assert captured["auth"] == "Bearer sk-test"
    assert "multipart/form-data" in str(captured["content_type"])
    body = captured["body"]
    assert isinstance(body, bytes)
    assert b"chunk-000001.m4a" in body
    assert b"gpt-4o-transcribe" in body
    assert b"speaker notes" in body
    assert b"fake-m4a-bytes" in body


def test_openai_client_chat_completions_parses_content_and_custom_base_url() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["json"] = json.loads(request.read().decode("utf-8"))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": true}'}}]})

    client = OpenAI(
        api_key="sk-test",
        base_url="https://api.example.com/custom/v1",
        transport=httpx.MockTransport(handler),
    )

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": "json"}, {"role": "user", "content": "go"}],
    )

    assert response.choices[0].message.content == '{"ok": true}'
    assert captured["url"] == "https://api.example.com/custom/v1/chat/completions"
    assert captured["json"] == {
        "model": "gpt-4o-mini",
        "messages": [{"role": "system", "content": "json"}, {"role": "user", "content": "go"}],
    }


def test_openai_client_http_errors_classify_as_provider_failure() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    client = OpenAI(api_key="sk-test", transport=httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": "hi"}],
        )

    assert classify_worker_failure(exc_info.value) == {
        "category": "provider",
        "message": "An external provider request failed",
    }
