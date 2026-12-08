"""The classification JSON Gigi sends with every doubt (contract 2.5, 3.5)."""

import pytest

from gab_faq.classification import (
    DEFAULT_KEYS,
    KEYWORD_CONFIDENCE,
    MODEL_CONFIDENCE,
    Categories,
    build,
    validate,
)

CATEGORY_LIST = {
    "projects": [
        {
            "project_id": "p1",
            "project_code": "GAB",
            "version": "2026-12-01T09:00:00Z",
            "categories": [
                {"key": "payment", "label": "Payment", "keywords": ["paid", "invoice"]},
                {"key": "tooling", "label": "Tooling", "keywords": ["vscode", "extension"]},
                {"key": "other", "label": "Other", "keywords": []},
            ],
        }
    ]
}


def cats():
    c = Categories()
    c.load(CATEGORY_LIST)
    return c


@pytest.mark.parametrize(
    "value",
    [
        {"version": 1, "category": "payment", "confidence": 0.86},
        {"version": 1, "category": "x_1", "confidence": 0, "topic": "ab", "summary": ""},
    ],
)
def test_valid(value):
    assert validate(value)


@pytest.mark.parametrize(
    "value",
    [
        {"version": 2, "category": "payment", "confidence": 0.5},
        {"version": 1, "category": "Payment", "confidence": 0.5},
        {"version": 1, "category": "payment", "confidence": 1.5},
        {"version": 1, "category": "payment", "confidence": True},
        {"version": 1, "category": "payment", "confidence": 0.5, "extra": 1},
        {"version": 1, "category": "payment", "confidence": 0.5, "topic": "Bad Topic"},
        {"version": 1, "category": "payment", "confidence": 0.5, "summary": "x" * 301},
        {"category": "payment", "confidence": 0.5},
        "payment",
    ],
)
def test_invalid(value):
    assert not validate(value)


def test_model_suggestion_wins_when_it_is_a_project_key():
    c = build(
        "my invoice for batch 14 was never paid",
        project_id="p1",
        categories=cats(),
        suggestion="payment",
    )
    assert c["category"] == "payment" and c["confidence"] == MODEL_CONFIDENCE
    assert c["topic"] == "payment" and validate(c)


def test_unknown_key_becomes_other():
    # Default routing says playground, but this project has no such key.
    c = build("the playground is down", project_id="p1", categories=cats(), suggestion="playground")
    assert c["category"] == "other" and c["confidence"] == KEYWORD_CONFIDENCE


def test_project_keyword_hints_are_used():
    c = build("my vscode extension crashes", project_id="p1", categories=cats())
    assert c["category"] == "tooling" and c["confidence"] == KEYWORD_CONFIDENCE


def test_default_keys_without_a_category_list():
    assert Categories().keys("p1") == DEFAULT_KEYS
    c = build("I haven't been added to phase 7 yet")
    assert c["category"] == "access" and c["topic"] == "not_added"
    assert build("please reset my environment")["category"] == "environment_reset"


def test_category_list_refresh_replaces_the_cache():
    c = cats()
    assert "tooling" in c.keys("p1")
    c.load({"projects": [{"project_id": "p1", "categories": [{"key": "payment"}]}]})
    assert c.keys("p1") == ("payment",)
    c.load({"unexpected": True})  # unreadable answer: keep what we had
    assert c.keys("p1") == ("payment",)


def test_summary_is_short_and_has_no_mentions_or_secrets():
    secret = "sk-abcdefghijklmnopqrstuvwxyz123456"
    c = build(f"<@123456789> help   with {secret} " + "word " * 200)
    assert len(c["summary"]) <= 300 and "<@" not in c["summary"] and secret not in c["summary"]
    assert "summary" not in build("<@123456789>")
