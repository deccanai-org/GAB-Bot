"""Credential detection: real values are redacted; documentation mentions are left alone."""

from __future__ import annotations

import logging

from gab_faq.redact import (
    REDACTED_SECRET,
    contains_secret,
    redact_secrets,
    sanitize_for_storage,
    scan_secrets,
)


# Synthetic values — not real credentials.
FAKE_OPENAI = "sk-" + ("a" * 24)
FAKE_ANTHROPIC = "sk-ant-" + ("b" * 20)
FAKE_GEMINI = "AIza" + ("C" * 35)
FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
FAKE_BEARER = "Bearer " + ("xY9" * 12)


def _fake_discord_bot_token() -> str:
    """Runtime-only Discord-shaped fixture (never a contiguous token literal in the repo)."""
    part1 = "M" + ("x" * 23)
    part2 = "y" * 6
    part3 = "z" * 27
    return f"{part1}.{part2}.{part3}"


FAKE_PASSWORD_LINE = "password: Hunter2!secret"
FAKE_SESSION = "sessionid=abc123DEF456ghi789jkl"
FAKE_URL = "https://api.example.com/v1?api_key=supersecretkey99&q=1"


def test_synthetic_api_keys_jwts_and_tokens_are_redacted():
    blob = "\n".join(
        [
            f"openai {FAKE_OPENAI}",
            f"anthropic {FAKE_ANTHROPIC}",
            f"gemini {FAKE_GEMINI}",
            f"jwt {FAKE_JWT}",
            FAKE_BEARER,
            f"bot {_fake_discord_bot_token()}",
            FAKE_PASSWORD_LINE,
            FAKE_SESSION,
            FAKE_URL,
        ]
    )
    assert contains_secret(blob)
    cleaned = redact_secrets(blob)
    assert FAKE_OPENAI not in cleaned
    assert FAKE_ANTHROPIC not in cleaned
    assert FAKE_GEMINI not in cleaned
    assert FAKE_JWT not in cleaned
    assert "xY9xY9xY9" not in cleaned
    assert _fake_discord_bot_token() not in cleaned
    assert "Hunter2!secret" not in cleaned
    assert "abc123DEF456ghi789jkl" not in cleaned
    assert "supersecretkey99" not in cleaned
    assert cleaned.count(REDACTED_SECRET) >= 5


def test_benign_docs_mentioning_credentials_are_not_flagged():
    docs = [
        "Ask your lead for an API key from the provider console.",
        "Never share your password with anyone.",
        "Session tokens expire after 24 hours.",
        "JWT tokens encode claims but Gigi will not mint them.",
        "Set password: your_password in the local .env example only.",
        "Use Bearer tokens issued by the project admin portal.",
        "Discord bot tokens are managed in the developer portal.",
    ]
    for text in docs:
        assert not contains_secret(text), text
        assert redact_secrets(text) == text


def test_scan_secrets_logs_kinds_without_values(caplog):
    text = f"key {FAKE_ANTHROPIC} and {FAKE_JWT}"
    with caplog.at_level(logging.WARNING, logger="gab_faq.redact"):
        summary = scan_secrets(text)
        sanitize_for_storage(text, where="unit-test")
    assert summary
    assert FAKE_ANTHROPIC not in caplog.text
    assert FAKE_JWT not in caplog.text
    assert "unit-test" in caplog.text
    assert "values not logged" in caplog.text


def test_assigned_placeholder_passwords_are_ignored():
    assert not contains_secret("password: changeme")
    assert not contains_secret("api_key = YOUR_API_KEY".replace("YOUR_API_KEY", "your_api_key"))
    assert not contains_secret("token: <token>")


def test_faq_style_guidance_about_keys_survives():
    body = (
        "A1. Where do I get an API key?\n"
        "Open the provider console, create a key, and paste it into the project portal. "
        "Never post the key in Discord.\n"
    )
    assert not contains_secret(body)
    assert "API key" in redact_secrets(body)
