"""Sensitive information pre-check (Work OS contract 3.10; the Work OS backend is the reference).

In channels handed to the Work OS app, a message with card numbers, Aadhaar, bank accounts, IFSC, UPI,
PAN, passwords or OTPs is removed and reported by the app. Gigi only stays silent on a hit: it never
deletes, never reports and never sends such text to its model or to Work OS.
"""

from __future__ import annotations

import re

MARKUP_RE = re.compile(r"<@[!&]?\d+>")
CARD_RE = re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])")
AADHAAR_RE = re.compile(r"(?<!\d)[2-9]\d{3} ?\d{4} ?\d{4}(?!\d)")
ACCOUNT_RE = re.compile(r"(?<!\d)\d(?: ?\d){8,17}(?!\d)")
ACCOUNT_CONTEXT_RE = re.compile(
    r"(?<![a-z])(account|a/c|acc|acct|bank|beneficiary|savings|current a/c|ifsc)(?![a-z])",
    re.IGNORECASE,
)
PATTERNS = {
    "ifsc": re.compile(r"\b[A-Za-z]{4}0[A-Za-z0-9]{6}\b"),
    "upi": re.compile(r"\b[A-Za-z0-9._-]{2,256}@[A-Za-z]{2,64}\b(?!\.)"),
    "pan": re.compile(r"\b[A-Za-z]{3}[PCHFATBLJGpchfatbljg][A-Za-z]\d{4}[A-Za-z]\b"),
    "otp": re.compile(
        r"\b(otp|one[- ]time (pass)?code|verification code)\b[^0-9]{0,20}\d{4,8}\b", re.IGNORECASE
    ),
}
# Contract errata E2: whole words. A match on "otp" is reported as the otp kind.
PASSWORD_RE = re.compile(
    r"\b(password|passwd|pwd|passcode|pass code|pin|otp)\b\s*(is|:|=|-)\s*\S+", re.IGNORECASE
)
CONTEXT_WINDOW = 40

# Verhoeff tables (multiplication, permutation).
_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
    [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
    [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
    [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
    [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def verhoeff(digits: str) -> bool:
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _overlaps(span, spans) -> bool:
    return any(span[0] < end and start < span[1] for start, end in spans)


def sensitive_kinds(text: str | None) -> list[str]:
    """The kinds of sensitive information in `text` (contract 3.10 order), empty when none."""
    text = MARKUP_RE.sub("", text or "")
    kinds: list[str] = []
    taken: list[tuple[int, int]] = []
    for m in CARD_RE.finditer(text):
        if luhn(_digits(m.group())):
            taken.append(m.span())
            if "card_number" not in kinds:
                kinds.append("card_number")
    for m in AADHAAR_RE.finditer(text):
        if not _overlaps(m.span(), taken) and verhoeff(_digits(m.group())):
            taken.append(m.span())
            if "aadhaar" not in kinds:
                kinds.append("aadhaar")
    for m in ACCOUNT_RE.finditer(text):
        if _overlaps(m.span(), taken):
            continue
        start, end = m.span()
        around = text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]
        if ACCOUNT_CONTEXT_RE.search(around):
            kinds.append("bank_account")
            break
    for kind, pattern in PATTERNS.items():
        if kind == "otp":
            for m in PASSWORD_RE.finditer(text):
                found = "otp" if m.group(1).lower() == "otp" else "password"
                if found not in kinds:
                    kinds.append(found)
        if pattern.search(text) and kind not in kinds:
            kinds.append(kind)
    return kinds


def is_sensitive(text: str | None) -> bool:
    return bool(sensitive_kinds(text))
