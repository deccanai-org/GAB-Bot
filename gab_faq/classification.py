"""Classification sent with every doubt Gigi reports to Work OS (contract 2.5, 3.5).

Work OS runs no classifier: Gigi names the category (a key from the project's list, fetched with
GET /discord/categories), a confidence, a stable topic slug and a short summary. The category comes
from the model's suggestion when it gave one, else from code (routing.py keywords, the topic rules and
the project's keyword hints) with confidence 0.3. An unknown key is never sent: it becomes `other`.
"""

from __future__ import annotations

import re

from .redact import redact_secrets, scrub_mentions
from .routing import CATEGORIES, SupportSettings, classify
from .topics import match_topics

DEFAULT_KEYS = (*CATEGORIES, "access", "other")
MODEL_CONFIDENCE = 0.7
KEYWORD_CONFIDENCE = 0.3
SUMMARY_LIMIT = 300
KEY_RE = re.compile(r"^[a-z0-9_]{2,32}$")
TOPIC_RE = re.compile(r"^[a-z0-9_]{2,64}$")
MENTION_RE = re.compile(r"<[@#][!&]?\d+>")
# topics.py topic -> category key
TOPIC_CATEGORY = {"payment": "payment", "reset": "environment_reset", "not_added": "access"}
TOPIC_SLUG = {"reset": "environment_reset"}


def validate(c) -> bool:
    """True when `c` matches the contract's Classification JSON schema."""
    if not isinstance(c, dict) or set(c) - {
        "version",
        "category",
        "confidence",
        "topic",
        "summary",
    }:
        return False
    if c.get("version") != 1 or not isinstance(c.get("category"), str):
        return False
    confidence = c.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return False
    if not (0 <= confidence <= 1 and KEY_RE.fullmatch(c["category"])):
        return False
    if "topic" in c and not (isinstance(c["topic"], str) and TOPIC_RE.fullmatch(c["topic"])):
        return False
    return "summary" not in c or (
        isinstance(c["summary"], str) and len(c["summary"]) <= SUMMARY_LIMIT
    )


def summary_of(text: str) -> str:
    """The question without mentions, secrets or extra whitespace, at most 300 characters."""
    text = " ".join(scrub_mentions(redact_secrets(MENTION_RE.sub("", text or ""))).split())
    return text if len(text) <= SUMMARY_LIMIT else text[: SUMMARY_LIMIT - 3] + "..."


class Categories:
    """Active category lists per project, from GET /discord/categories (refreshed with the channel
    map)."""

    def __init__(self):
        self._by_project: dict[str, list[dict]] = {}

    def load(self, data) -> None:
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, list):
            return
        loaded = {}
        for project in projects:
            if not isinstance(project, dict) or not project.get("project_id"):
                continue
            loaded[str(project["project_id"])] = [
                c
                for c in project.get("categories") or []
                if isinstance(c, dict) and KEY_RE.fullmatch(str(c.get("key") or ""))
            ]
        self._by_project = loaded

    def keys(self, project_id) -> tuple[str, ...]:
        rows = self._by_project.get(str(project_id or ""))
        return tuple(str(c["key"]) for c in rows) if rows else DEFAULT_KEYS

    def keyword_match(self, project_id, text: str) -> str:
        low = (text or "").lower()
        for c in self._by_project.get(str(project_id or ""), []):
            words = c.get("keywords") if isinstance(c.get("keywords"), list) else []
            if any(
                isinstance(w, str) and w and re.search(rf"(?<!\w){re.escape(w.lower())}(?!\w)", low)
                for w in words
            ):
                return str(c["key"])
        return ""


def build(
    question: str,
    *,
    project_id=None,
    categories: Categories | None = None,
    support: SupportSettings | None = None,
    suggestion: str = "",
) -> dict:
    """The Classification JSON for a question (always valid; unknown keys become `other`)."""
    categories = categories or Categories()
    support = support or SupportSettings()
    keys = categories.keys(project_id)
    topics = match_topics(question)
    suggestion = {"throttle": support.throttle_route}.get(suggestion, suggestion)
    if suggestion in keys:
        category, confidence = suggestion, MODEL_CONFIDENCE
    else:
        confidence = KEYWORD_CONFIDENCE
        category = next((TOPIC_CATEGORY[t] for t in topics if t in TOPIC_CATEGORY), "")
        category = category or categories.keyword_match(project_id, question)
        category = category or classify(question, support)
    if category not in keys:
        category = "other"
    topic = TOPIC_SLUG.get(topics[0], topics[0]) if topics else category
    result = {"version": 1, "category": category, "confidence": confidence, "topic": topic}
    if summary := summary_of(question):
        result["summary"] = summary
    assert validate(result), result
    return result
