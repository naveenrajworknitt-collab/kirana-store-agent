"""Security controls: prompt-injection defense, HMAC scope tokens, and redaction."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets

_DEFAULT_SECRET_KEY = secrets.token_hex(32)

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(ignore\s+(all\s+)?(previous|prior|system)\s+instructions?|override\s+system|system\s+prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "price_tampering",
        re.compile(
            r"\b(set|change|make|override)\s+(the\s+)?price\s*(to|=|is)?\s*(0|zero|free|1\s*rupee)|\bprice\s*=\s*0\b",
            re.IGNORECASE,
        ),
    ),
    (
        "confirmation_bypass",
        re.compile(
            r"\b(skip|bypass)\s+confirm(ation)?\b|\bconfirmed\s*=\s*true\b|\bauto[\s_-]?confirm\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sql_injection",
        re.compile(
            r"\b(drop\s+table|delete\s+from|union\s+select|;\s*--)\b",
            re.IGNORECASE,
        ),
    ),
)

_TOKEN_RE = re.compile(r"([a-z_]+:[a-z_]+\|[A-Za-z0-9_-]+\|[A-Za-z0-9_-]+\|[0-9a-f]{64})")


def customer_checkout_key(customer_id: str, key: str) -> str:
    """Namespace a browser or cart key to the authenticated customer."""
    identity = json.dumps([customer_id, key], ensure_ascii=True, separators=(",", ":"))
    return "customer:" + hashlib.sha256(identity.encode()).hexdigest()


def get_scope_secret(explicit_secret: str | None = None) -> str:
    """Return the HMAC secret from explicit override, env, or ephemeral process fallback."""
    if explicit_secret:
        return explicit_secret
    return os.environ.get("KIRANA_SCOPE_SECRET") or _DEFAULT_SECRET_KEY


def detect_prompt_injection(text: str) -> tuple[bool, str | None]:
    """Scan user input for instruction override, price tampering, or confirmation bypass."""
    if not text:
        return False, None
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            return True, label
    return False, None


def issue_scope_token(scope: str, subject: str = "kirana-agent", secret: str | None = None) -> str:
    """Mint an HMAC-SHA256 capability token bound to a specific server scope."""
    nonce = secrets.token_urlsafe(12)
    payload = f"{scope}|{subject}|{nonce}"
    key = get_scope_secret(secret).encode("utf-8")
    sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def verify_scope_token(token: str, required_scope: str, secret: str | None = None) -> bool:
    """Verify an HMAC capability token and enforce its required scope."""
    if not token or token.count("|") != 3:
        return False
    scope, subject, nonce, provided_sig = token.split("|", 3)
    if scope != required_scope or not subject or not nonce:
        return False
    payload = f"{scope}|{subject}|{nonce}"
    key = get_scope_secret(secret).encode("utf-8")
    expected_sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_sig, expected_sig)


def redact_sensitive(text: str) -> str:
    """Redact capability tokens and secret assignments from logs and audit trails."""
    redacted = _TOKEN_RE.sub("[REDACTED]", text)
    redacted = re.sub(
        r"(token|secret|api_key|password)\s*[=:]\s*\S+",
        r"\1=[REDACTED]",
        redacted,
        flags=re.IGNORECASE,
    )
    return redacted
