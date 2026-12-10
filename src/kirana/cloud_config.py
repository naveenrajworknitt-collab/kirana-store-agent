"""Explicit cloud configuration shared by the web app and MCP workers."""

import os

CLOUD_ENV = (
    "KIRANA_BACKEND", "GOOGLE_CLOUD_PROJECT", "KIRANA_FIRESTORE_DATABASE", "KIRANA_FIRESTORE_STORE",
    "KIRANA_PHOTO_BUCKET", "FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST",
    "GOOGLE_APPLICATION_CREDENTIALS",
)
DEFAULT_GEMINI_DAILY_LIMIT = 25


class PersistenceError(RuntimeError):
    """A cloud operation could not be completed safely."""


class PersistenceConflict(PersistenceError):
    """A concurrent writer committed first. The caller can retry from a fresh snapshot."""


class CommitUncertain(PersistenceError):
    """A commit could have succeeded before the acknowledgment was lost."""


def cloud_enabled() -> bool:
    return os.environ.get("KIRANA_BACKEND") == "firestore"


def inference_provider() -> str:
    provider = os.environ.get("KIRANA_NLU_PROVIDER", "fallback" if cloud_enabled() else "ollama")
    if provider not in {"ollama", "gemini", "fallback"}:
        raise ValueError("KIRANA_NLU_PROVIDER must be ollama, gemini, or fallback.")
    if os.environ.get("K_SERVICE") and provider == "ollama":
        raise ValueError("Cloud Run requires fallback or gemini inference.")
    return provider


def validate_web_config() -> None:
    if os.environ.get("KIRANA_BACKEND", "sqlite") not in {"sqlite", "firestore"}:
        raise RuntimeError("KIRANA_BACKEND must be sqlite or firestore.")
    if os.environ.get("K_SERVICE") and not cloud_enabled():
        raise RuntimeError("Cloud Run requires KIRANA_BACKEND=firestore.")
    if cloud_enabled():
        required = ["GOOGLE_CLOUD_PROJECT", "KIRANA_PHOTO_BUCKET", "KIRANA_OWNER_TOKEN"]
        if any(not os.environ.get(name, "").strip() for name in required):
            raise RuntimeError("Cloud mode requires GOOGLE_CLOUD_PROJECT, KIRANA_PHOTO_BUCKET, and KIRANA_OWNER_TOKEN.")
        if len(os.environ["KIRANA_OWNER_TOKEN"].strip()) < 32:
            raise RuntimeError("Cloud mode requires an owner token with at least 32 characters.")
        if os.environ.get("K_SERVICE") and any(
            os.environ.get(name) for name in ("FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST", "GOOGLE_APPLICATION_CREDENTIALS")
        ):
            raise RuntimeError("Cloud Run must use its service identity and live Google Cloud endpoints.")
    provider = inference_provider()
    if provider == "gemini" and not os.environ.get("GEMINI_API_KEY", "").strip():
        raise RuntimeError("Gemini mode requires GEMINI_API_KEY.")
    if cloud_enabled():
        limit = os.environ.get("KIRANA_GEMINI_DAILY_LIMIT", str(DEFAULT_GEMINI_DAILY_LIMIT))
        if not limit.isascii() or not limit.isdecimal() or len(limit) > 9:
            raise RuntimeError("KIRANA_GEMINI_DAILY_LIMIT must be a nonnegative integer.")
        if os.environ.get("K_SERVICE") and provider == "gemini" and int(limit) > DEFAULT_GEMINI_DAILY_LIMIT:
            raise RuntimeError("Set KIRANA_GEMINI_DAILY_LIMIT to at most 25 for Cloud Run.")
