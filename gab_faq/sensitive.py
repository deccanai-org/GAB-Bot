"""Sensitive information pre-check (Work OS contract 3.10; the Work OS backend is the reference).

In channels handed to the Work OS app, a message with card numbers, Aadhaar, bank accounts, IFSC, UPI,
PAN, passwords, OTPs, or (contract errata E4) passport, voter ID, driving licence, GSTIN, SSN, US
routing, IBAN or SWIFT numbers is removed and reported by the app. Gigi only stays silent on a hit: it never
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


def _words(*words: str) -> re.Pattern:
    """Context words: whole words, case-insensitive."""
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)


NINE_DIGITS_RE = re.compile(r"\b\d{9}\b")
# Contract errata E4: (kind, pattern, context words or None, checksum or None), in table order.
DOCUMENTS = (
    (
        "passport",
        re.compile(r"\b[A-PR-WYa-pr-wy][1-9]\d\s?\d{4}[1-9]\b"),
        _words("passport", "passport no"),
        None,
    ),
    (
        "voter_id",
        re.compile(r"\b[A-Z]{3}\d{7}\b"),
        _words("voter", "epic", "voter id", "election card"),
        None,
    ),
    (
        "driving_licence",
        re.compile(r"\b[A-Z]{2}[-\s]?\d{2}[-\s]?(19|20)\d{2}\d{7}\b"),
        _words("licence", "license", "dl", "driving"),
        None,
    ),
    ("gstin", re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b"), None, "gstin"),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), None, "ssn"),
    ("ssn", NINE_DIGITS_RE, _words("ssn", "social security"), "ssn"),
    ("us_routing", NINE_DIGITS_RE, _words("routing", "aba", "rtn"), "aba"),
    (
        "iban",
        re.compile(
            r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?)\b"
        ),
        None,
        "iban",
    ),
    (
        "swift",
        re.compile(r"\b[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?\b"),
        _words("swift", "bic"),
        None,
    ),
)
BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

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


def gstin_ok(value: str) -> bool:
    """The 15th character is the mod-36 check character of the first 14."""
    total = 0
    for i, ch in enumerate(value[:14]):
        product = BASE36.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return value[14] == BASE36[(36 - total % 36) % 36]


def ssn_ok(digits: str) -> bool:
    area, group, serial = digits[:3], digits[3:5], digits[5:]
    return area not in ("000", "666") and area[0] != "9" and group != "00" and serial != "0000"


def aba_ok(digits: str) -> bool:
    d = [int(c) for c in digits]
    return (3 * (d[0] + d[3] + d[6]) + 7 * (d[1] + d[4] + d[7]) + d[2] + d[5] + d[8]) % 10 == 0


def iban_ok(value: str) -> bool:
    """ISO 7064 mod 97-10: the rearranged number modulo 97 is 1."""
    value = value.replace(" ", "")
    if not 15 <= len(value) <= 34:
        return False
    return int("".join(str(BASE36.index(c)) for c in value[4:] + value[:4])) % 97 == 1


CHECKS = {
    "gstin": gstin_ok,
    "ssn": lambda v: ssn_ok(_digits(v)),
    "aba": aba_ok,
    "iban": iban_ok,
}


def _near(text: str, span: tuple[int, int], words: re.Pattern) -> bool:
    start, end = span
    return bool(words.search(text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]))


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
    for kind, pattern, words, check in DOCUMENTS:
        if kind in kinds:
            continue
        for m in pattern.finditer(text):
            if words is not None and not _near(text, m.span(), words):
                continue
            if check is not None and not CHECKS[check](m.group()):
                continue
            kinds.append(kind)
            break
    return kinds


def is_sensitive(text: str | None) -> bool:
    return bool(sensitive_kinds(text))
