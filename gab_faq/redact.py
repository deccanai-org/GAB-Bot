"""Text filters used wherever text crosses a trust boundary (no imports from the rest of gab_faq, so
anything can use them).

    redact_secrets      API keys, tokens, JWTs, cookies, private keys, assignment forms
                        -> [REDACTED_SECRET]  (everywhere secrets must not travel)
    contains_secret     True when a real-looking credential value is present (not mere mention)
    scan_secrets        Detection summary for logs (kinds + counts; never the secret values)
    sanitize_for_storage  Redact + log detections before DB / draft / Discord attachment write
    redact_personal     emails, phone/card-like numbers -> [email] / [number]   (text sent to an AI)
    neutralize_markup   removes the tags the bot uses to frame prompts, so user text can't fake them
    scrub_mentions      Discord user/role mentions and @everyone/@here -> harmless text
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from collections.abc import Iterable

log = logging.getLogger(__name__)

REDACTED_SECRET = "[REDACTED_SECRET]"
# Kept so older fixtures / logs that still say [redacted] remain recognizable as scrubbed.
LEGACY_REDACTED = "[redacted]"

# High-confidence structural patterns: these are values, not documentation mentions.
VALUE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}")),
    ("groq_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("slack_app_token", re.compile(r"\bxapp-[A-Za-z0-9-]{10,}")),
    (
        "discord_bot_token",
        re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}"),
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|$)"
        ),
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._\-+=/]{16,}", re.IGNORECASE),
    ),
    (
        "url_secret",
        re.compile(
            r"(?:[?&](?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret|password|key)"
            r"|/(?:api[_-]?key|token|secret)/)"
            r"=([^\s&#\"']{8,})",
            re.IGNORECASE,
        ),
    ),
    (
        "session_cookie",
        re.compile(
            r"(?:^|[;\s])(?:session|sessionid|sid|auth|authorization|jwt|access_token|"
            r"refresh_token|csrf(?:token)?)\s*=\s*([A-Za-z0-9._\-+=/%]{12,})",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
]

# Assignment forms: "password: hunter2" / "api_key = sk-..." — value must look like a secret.
# Benign docs saying "obtain an API key from the console" do not match (no assignment + value).
_KEYWORD = (
    r"(?:password|passwd|pwd|passcode|passphrase|api[_ -]?key|access[_ -]?token|"
    r"auth(?:entication)?[_ -]?token|secret(?:[_ -]?key)?|session[_ -]?token|"
    r"bearer[_ -]?token|client[_ -]?secret|private[_ -]?key|discord[_ -]?token|"
    r"bot[_ -]?token|login(?:[_ -]?password)?|token)"
)
ASSIGNMENT_RE = re.compile(
    rf"\b{_KEYWORD}\s*(?:is|=|:)\s*([^\s,;\"'<>]{{6,}})",
    re.IGNORECASE,
)

# High-entropy token near a credential keyword (within ~40 chars), not assigned with :/= .
CONTEXT_NEAR_RE = re.compile(
    rf"\b{_KEYWORD}\b.{{0,40}}?\b([A-Za-z0-9_\-+/=]{{20,}})\b",
    re.IGNORECASE | re.DOTALL,
)

# Placeholders / examples that documentation uses instead of real secrets.
PLACEHOLDER_VALUES = frozenset(
    {
        "your_api_key",
        "your-api-key",
        "your_password",
        "your-password",
        "your_token",
        "your-token",
        "changeme",
        "change_me",
        "example",
        "example_key",
        "example-key",
        "xxx",
        "xxxx",
        "xxxxx",
        "todo",
        "placeholder",
        "redacted",
        "REDACTED",
        REDACTED_SECRET.strip("[]"),
        "null",
        "none",
        "n/a",
        "na",
        "<password>",
        "<token>",
        "<key>",
        "${PASSWORD}",
        "${API_KEY}",
        "$PASSWORD",
        "$API_KEY",
    }
)

# Patterns kept for callers that still iterate SECRET_PATTERNS.
SECRET_PATTERNS = [pattern for _, pattern in VALUE_PATTERNS] + [ASSIGNMENT_RE]

EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# 9+ digits possibly split by spaces/dashes: phone numbers, card or account numbers.
NUMBER_RE = re.compile(r"(?<![\w-])\+?\d(?:[ -]?\d){8,}(?![\w-])")

# Tags the bot's prompts use (brain.py). User text may not open or close them.
PROMPT_TAG_RE = re.compile(
    r"</?\s*(faq|faq_entries|faq_document|entry|asker_role|question|untrusted[\w-]*|system|instructions?)"
    r"\b[^>]*>",
    re.IGNORECASE,
)

MENTION_RE = re.compile(r"<@[!&]?\d+>")
MASS_MENTION_RE = re.compile(r"@(everyone|here)\b", re.IGNORECASE)


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts = Counter(text)
    length = len(text)
    return -sum((n / length) * math.log2(n / length) for n in counts.values())


def _looks_like_secret_value(value: str) -> bool:
    """True for an assigned value that is a real credential, not a doc placeholder."""
    raw = (value or "").strip().strip("\"'`")
    if len(raw) < 6:
        return False
    if raw.lower() in {p.lower() for p in PLACEHOLDER_VALUES}:
        return False
    if raw.startswith("<") and raw.endswith(">"):
        return False
    if raw.startswith("${") and raw.endswith("}"):
        return False
    # Short dictionary-like words with no digits/symbols are usually prose ("password: required").
    if len(raw) < 10 and raw.isalpha() and raw.islower():
        return False
    if any(ch.isdigit() for ch in raw) or any(ch in "_-+/=." for ch in raw):
        return True
    # A one-word value with capitals ("password: Welcome", "password: SUNSHINE") is a password,
    # not prose: prose after "password:" is lower case ("password: required").
    if raw.isalpha() and not raw.islower():
        return True
    return len(raw) >= 12 and _shannon_entropy(raw) >= 3.0


def _looks_like_high_entropy_token(value: str) -> bool:
    raw = (value or "").strip()
    if len(raw) < 20:
        return False
    if raw.lower() in {p.lower() for p in PLACEHOLDER_VALUES}:
        return False
    # Prefer mixed charset (not a normal English phrase).
    classes = sum(
        [
            any(c.islower() for c in raw),
            any(c.isupper() for c in raw),
            any(c.isdigit() for c in raw),
            any(c in "_-+/=." for c in raw),
        ]
    )
    return classes >= 2 and _shannon_entropy(raw) >= 3.5


def _iter_detections(text: str) -> Iterable[tuple[str, str]]:
    """Yield (kind, matched_span) for each real-looking credential. Spans are for redaction only."""
    source = text or ""
    for kind, pattern in VALUE_PATTERNS:
        for match in pattern.finditer(source):
            yield kind, match.group(0)

    for match in ASSIGNMENT_RE.finditer(source):
        value = match.group(1)
        if _looks_like_secret_value(value):
            yield "assigned_secret", match.group(0)

    for match in CONTEXT_NEAR_RE.finditer(source):
        token = match.group(1)
        # Skip if this span was already covered as a structural value pattern.
        if any(p.search(token) for _, p in VALUE_PATTERNS):
            continue
        if _looks_like_high_entropy_token(token):
            # Redact only the token, keep the surrounding instructional wording.
            yield "contextual_secret", token


def scan_secrets(text: str) -> dict[str, int]:
    """Return {kind: count} for logging. Never includes secret values."""
    counts: Counter[str] = Counter()
    for kind, _ in _iter_detections(text):
        counts[kind] += 1
    return dict(counts)


def contains_secret(text: str) -> bool:
    return any(True for _ in _iter_detections(text))


def redact_secrets(text: str) -> str:
    """Replace detected credential values with [REDACTED_SECRET]. Mentions without values stay."""
    source = text or ""
    # Longest spans first so nested matches (e.g. key inside URL) collapse cleanly.
    spans = sorted(
        {(start, end) for start, end in _secret_spans(source)},
        key=lambda pair: (pair[0], -(pair[1] - pair[0])),
    )
    if not spans:
        return source
    out: list[str] = []
    cursor = 0
    last_end = -1
    for start, end in spans:
        if start < last_end:
            continue  # overlapped by an earlier, longer span
        out.append(source[cursor:start])
        out.append(REDACTED_SECRET)
        cursor = end
        last_end = end
    out.append(source[cursor:])
    return "".join(out)


def _secret_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for kind, pattern in VALUE_PATTERNS:
        for match in pattern.finditer(text):
            spans.append(match.span())
    for match in ASSIGNMENT_RE.finditer(text):
        if _looks_like_secret_value(match.group(1)):
            spans.append(match.span())
    for match in CONTEXT_NEAR_RE.finditer(text):
        token = match.group(1)
        if any(p.search(token) for _, p in VALUE_PATTERNS):
            continue
        if _looks_like_high_entropy_token(token):
            spans.append((match.start(1), match.end(1)))
    return spans


def log_secret_detections(text: str, *, where: str) -> dict[str, int]:
    """Log credential detections without values. Returns the scan summary."""
    found = scan_secrets(text)
    if found:
        kinds = ", ".join(f"{kind}×{count}" for kind, count in sorted(found.items()))
        log.warning("[secrets] detected in %s: %s (values not logged)", where, kinds)
    return found


def sanitize_for_storage(text: str, *, where: str = "storage") -> str:
    """Redact secrets before writing to the knowledge DB, draft files, or Discord attachments."""
    log_secret_detections(text, where=where)
    return redact_secrets(text or "")


def redact_personal(text: str) -> str:
    text = EMAIL_RE.sub("[email]", text or "")
    return NUMBER_RE.sub("[number]", text)


def neutralize_markup(text: str) -> str:
    return PROMPT_TAG_RE.sub(" ", text or "")


def scrub_mentions(text: str) -> str:
    text = MENTION_RE.sub("@someone", text or "")
    return MASS_MENTION_RE.sub(lambda m: "@​" + m.group(1), text)


def clean_untrusted(text: str) -> str:
    """User-written text on its way to an answering engine (and possibly an external AI)."""
    return redact_personal(redact_secrets(neutralize_markup(text))).strip()
