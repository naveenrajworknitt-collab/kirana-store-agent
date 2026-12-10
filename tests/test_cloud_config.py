"""Cloud security configuration and Gemini's local HTTP contract."""

from unittest.mock import AsyncMock

import httpx
import pytest

from kirana.cloud_config import validate_web_config
from kirana.llm import HinglishNLU
from kirana.web import create_app


def test_cloud_run_refuses_local_storage_and_missing_owner_secret(monkeypatch):
    monkeypatch.setenv("K_SERVICE", "kirana")
    monkeypatch.delenv("KIRANA_BACKEND", raising=False)
    with pytest.raises(RuntimeError, match="Cloud Run requires"):
        validate_web_config()

    monkeypatch.setenv("KIRANA_BACKEND", "firestore")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-kirana")
    monkeypatch.setenv("KIRANA_PHOTO_BUCKET", "demo-kirana-photos")
    monkeypatch.delenv("KIRANA_OWNER_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="KIRANA_OWNER_TOKEN"):
        validate_web_config()

    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "x" * 32)
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8080")
    with pytest.raises(RuntimeError, match="live Google Cloud endpoints"):
        validate_web_config()


def test_gemini_configuration_has_no_key_in_errors(monkeypatch):
    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="Gemini mode requires GEMINI_API_KEY"):
        create_app()


def test_cloud_defaults_to_fallback_and_rejects_ollama_on_cloud_run(monkeypatch):
    monkeypatch.setenv("KIRANA_BACKEND", "firestore")
    monkeypatch.setenv("K_SERVICE", "kirana")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-kirana")
    monkeypatch.setenv("KIRANA_PHOTO_BUCKET", "demo-kirana-photos")
    monkeypatch.setenv("KIRANA_OWNER_TOKEN", "x" * 32)
    monkeypatch.delenv("KIRANA_NLU_PROVIDER", raising=False)
    for env_name in ("FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(env_name, raising=False)
    validate_web_config()
    assert HinglishNLU().provider == "fallback"

    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "ollama")
    with pytest.raises(ValueError, match="Cloud Run requires fallback or gemini"):
        validate_web_config()

    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-example")
    monkeypatch.setenv("KIRANA_GEMINI_DAILY_LIMIT", "26")
    with pytest.raises(RuntimeError, match="at most 25"):
        validate_web_config()


async def test_gemini_json_and_fallback(monkeypatch):
    monkeypatch.setenv("KIRANA_NLU_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-gemini-test")
    monkeypatch.delenv("KIRANA_BACKEND", raising=False)
    fake_url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
    response = httpx.Response(200, request=httpx.Request("POST", fake_url), json={
        "candidates": [{"content": {"parts": [{"text": '{"intent":"order","items":[{"product_hint":"maggi","quantity":2}]}'}]}}],
    })
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    parser = HinglishNLU()
    result = await parser.parse("2 Maggi")
    assert result.source == "gemini:gemini-3.1-flash-lite"
    assert result.items[0].quantity == 2
    args, kwargs = post.await_args
    assert args == (fake_url,)
    assert kwargs["headers"] == {"x-goog-api-key": "synthetic-gemini-test"}
    assert "synthetic-gemini-test" not in repr(kwargs["json"])
    assert kwargs["json"]["generationConfig"]["maxOutputTokens"] == 512

    post.side_effect = httpx.ReadTimeout("service timed out")
    assert (await parser.parse("2 Maggi")).source == "fallback"
    assert (await parser.parse("Haan confirm kar do", state="COMPLETED")).source == "rule-guard"
    assert post.await_count == 2
