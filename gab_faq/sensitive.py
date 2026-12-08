"""Sensitive information pre-check (Work OS contract 3.10; the Work OS backend is the reference).

In channels handed to the Work OS app, a message with card numbers, Aadhaar, bank accounts, IFSC, UPI,
PAN, passwords, OTPs, or (contract errata E4) passport, voter ID, driving licence, GSTIN, SSN, US
routing, IBAN or SWIFT numbers is removed and reported by the app. Gigi only stays silent on a hit: it never
deletes, never reports and never sends such text to its model or to Work OS.

The hit finding is a port of the backend's ``find_hits`` (errata E6 included) without the masking, so both
return the same kinds for the same input; tests/fixtures/discord_sensitive_vectors.json is shared.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# Discord markup is blanked with same-length spaces, so a mention is never read as part of a number.
MARKUP_RE = re.compile(r"<(?:[@#][^>\n]{0,40}|a?:\w{1,32}:\d{1,32})>")
IFSC_RE = re.compile(r"\b[A-Za-z]{4}0[A-Za-z0-9]{6}\b")
UPI_RE = re.compile(r"\b(?P<handle>[A-Za-z0-9._-]{2,256})@(?P<bank>[A-Za-z]{2,64})\b(?!\.)")
PAN_RE = re.compile(r"\b[A-Za-z]{3}[PCHFATBLJGpchfatbljg][A-Za-z]\d{4}[A-Za-z]\b")
# Whole words only; "pin-code" / "pincode" / "pin code" are not `pin`; the value must contain a digit (E6).
SECRET_RE = re.compile(
    r"\b(?P<key>password|passwd|pwd|passcode|pass code|pin(?![- ]?code)|otp)\b\s*(?:is|:|=|-)\s*(?P<val>\S+)",
    re.IGNORECASE,
)
OTP_RE = re.compile(
    r"\b(?:otp|one[- ]time (?:pass)?code|verification code)\b[^0-9]{0,20}(?P<val>\d{4,8})\b",
    re.IGNORECASE,
)
# A UPI handle without a digit counts only with one of these bank suffixes (errata E6).
UPI_BANKS = frozenset(
    "ybl ibl axl okaxis okhdfcbank okicici oksbi paytm apl upi sbi hdfcbank icici axisbank pnb boi cnrb kotak "
    "barodampay yesbank idfcbank indus federal aubank rbl freecharge ptyes pthdfc ptsbi ptaxis fbl postbank "
    "jupiteraxis fam airtel jio unionbank uboi dbs hsbc sib".split()
)
RUN_RE = re.compile(r"(?<!\d)\d+(?:[ -]\d+)*(?!\d)")
GROUP_RE = re.compile(r"\d+")
ACCOUNT_CONTEXT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:account|a/c|acc|acct|bank|beneficiary|savings|current a/c|ifsc)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
CONTEXT_WINDOW = 40
# Card words: a run of 8-19 digits near one is a card number even when it fails the Luhn check (a typo, a partial or a
# made-up number is still meant as one). "sim card", "report card" and the like are not payment cards.
CARD_CONTEXT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?P<pre>[A-Za-z]+)[ -])?(?:cards?|cc|visa|master ?card|rupay|amex|maestro|cvv2?|cvc2?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
NOT_PAYMENT_CARDS = frozenset(
    "sim sd microsd memory graphics video sound network report score flash staff task review greeting business visiting "
    "playing index id".split()
)
AADHAAR_CONTEXT_RE = re.compile(r"(?<![A-Za-z0-9])(?:aadhaa?r|uidai|uid)(?![A-Za-z0-9])", re.IGNORECASE)
# A phone number near a card word ("card blocked, call 9876543210") stays a phone number.
PHONE_CONTEXT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:call|phone|mobile|mob|ph|tel|whatsapp|contact|helpline)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Card security codes: reported as a card number.
CVV_RE = re.compile(
    r"\b(?:cvv2?|cvc2?|cvn|csc|card (?:security|verification) (?:code|value))\b[^0-9\n]{0,15}(?P<val>\d{3,4})\b",
    re.IGNORECASE,
)


def _words(*words: str) -> re.Pattern:
    """Context words: whole words, case-insensitive."""
    return re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)


NINE_DIGITS_RE = re.compile(r"\b\d{9}\b")
# Contract errata E4: (kind, pattern, context words or None, checksum or None), tried in this order.
DOCUMENTS = (
    (
        "iban",
        re.compile(
            r"\b[A-Z]{2}\d{2}(?:[A-Z0-9]{11,30}|(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?)\b"
        ),
        None,
        "iban",
    ),
    ("gstin", re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b"), None, "gstin"),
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
        re.compile(r"\b[A-Z]{2}[-\s]?\d{2}[-\s]?(?:19|20)\d{2}\d{7}\b"),
        _words("licence", "license", "dl", "driving"),
        None,
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), None, "ssn"),
    ("ssn", NINE_DIGITS_RE, _words("ssn", "social security"), "ssn"),
    ("us_routing", NINE_DIGITS_RE, _words("routing", "aba", "rtn"), "aba"),
    (
        "swift",
        re.compile(r"\b[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}(?:[A-Z0-9]{3})?\b"),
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


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


CHECKS = {
    "gstin": gstin_ok,
    "ssn": lambda v: ssn_ok(_digits(v)),
    "aba": aba_ok,
    "iban": iban_ok,
}


class Hit(NamedTuple):
    kind: str
    start: int
    end: int


def _near(text: str, start: int, end: int, words: re.Pattern) -> bool:
    return bool(words.search(text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]))


def _card_context(text: str, start: int, end: int) -> bool:
    """A payment-card word within reach, and no phone word or `+` prefix that makes the digits a phone number."""
    around = text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]
    if not any(
        (m.group("pre") or "").lower() not in NOT_PAYMENT_CARDS for m in CARD_CONTEXT_RE.finditer(around)
    ):
        return False
    return not (PHONE_CONTEXT_RE.search(around) or text[max(0, start - 1) : start] == "+")


def _overlaps(taken: list[tuple[int, int]], start: int, end: int) -> bool:
    return any(start < b and a < end for a, b in taken)


def _document_hits(text: str, taken: list[tuple[int, int]]) -> list[Hit]:
    hits = []
    for kind, pattern, words, check in DOCUMENTS:
        for m in pattern.finditer(text):
            if _overlaps(taken, m.start(), m.end()):
                continue
            if words is not None and not _near(text, m.start(), m.end(), words):
                continue
            if check is not None and not CHECKS[check](m.group()):
                continue
            hits.append(Hit(kind, m.start(), m.end()))
            taken.append((m.start(), m.end()))
    return hits


def _pattern_hits(text: str, taken: list[tuple[int, int]]) -> list[Hit]:
    found = []
    for m in UPI_RE.finditer(text):
        if any(c.isdigit() for c in m.group("handle")) or m.group("bank").lower() in UPI_BANKS:
            found.append(Hit("upi", m.start(), m.end()))
    for kind, pattern in (("ifsc", IFSC_RE), ("pan", PAN_RE)):
        found += [Hit(kind, m.start(), m.end()) for m in pattern.finditer(text)]
    hits = []
    for hit in found:
        if not _overlaps(taken, hit.start, hit.end):
            hits.append(hit)
            taken.append((hit.start, hit.end))
    return hits


def _digit_hits(text: str, taken: list[tuple[int, int]]) -> list[Hit]:
    """Card, Aadhaar and bank account numbers: in each run of digit groups the longest valid window wins.

    A window is a card when it passes Luhn (13-19 digits), or, failing every check, when it has 8-19 digits and a
    payment-card word is within reach (bank context wins over card context)."""
    hits = []
    for run in RUN_RE.finditer(text):
        groups = [
            (run.start() + g.start(), run.start() + g.end()) for g in GROUP_RE.finditer(run.group())
        ]
        i = 0
        while i < len(groups):
            windows, count = [], 0
            for j in range(i, len(groups)):
                count += groups[j][1] - groups[j][0]
                if count > 19:
                    break
                windows.append((j, count))
            found, end_group = None, i
            # Card and Aadhaar first, so an Aadhaar inside a longer run is not read as an account.
            for bank_pass in (False, True):
                for j, count in reversed(windows):
                    start, end = groups[i][0], groups[j][1]
                    if _overlaps(taken, start, end):
                        continue
                    span = text[start:end]
                    number = _digits(span)
                    kind = None
                    if bank_pass:
                        around = text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]
                        if (
                            9 <= count <= 18
                            and "-" not in span
                            and ACCOUNT_CONTEXT_RE.search(around)
                        ):
                            kind = "bank_account"
                        elif count >= 8 and _card_context(text, start, end):
                            kind = "card_number"
                    elif 13 <= count <= 19 and luhn(number):
                        kind = "card_number"
                    elif (
                        count == 12
                        and number[0] in "23456789"
                        and verhoeff(number)
                        and (
                            j == i
                            or (
                                j - i == 2
                                and all(groups[k][1] - groups[k][0] == 4 for k in range(i, j + 1))
                                and "-" not in span
                            )
                        )
                    ):
                        # A valid Aadhaar shape next to a card word, with no Aadhaar word, is the card it was called.
                        card = _card_context(text, start, end) and not _near(text, start, end, AADHAAR_CONTEXT_RE)
                        kind = "card_number" if card else "aadhaar"
                    if kind:
                        found, end_group = Hit(kind, start, end), j
                        break
                if found:
                    break
            if found:
                hits.append(found)
                taken.append((found.start, found.end))
                i = end_group + 1
            else:
                i += 1
    return hits


def _secret_hits(text: str, taken: list[tuple[int, int]]) -> list[Hit]:
    hits = []
    for pattern in (CVV_RE, OTP_RE, SECRET_RE):
        for m in pattern.finditer(text):
            if _overlaps(taken, m.start(), m.end()):
                continue
            if pattern is SECRET_RE and not any(c.isdigit() for c in m.group("val")):
                continue
            if pattern is CVV_RE:
                kind = "card_number"
            elif pattern is OTP_RE or m.group("key").lower() == "otp":
                kind = "otp"
            else:
                kind = "password"
            hits.append(Hit(kind, m.start(), m.end()))
            taken.append((m.start(), m.end()))
    return hits


def find_hits(text: str | None) -> list[Hit]:
    """Every sensitive span in `text`, in reading order, never overlapping (as the backend does)."""
    clean = MARKUP_RE.sub(lambda m: " " * len(m.group()), text or "")
    taken: list[tuple[int, int]] = []
    hits = _document_hits(
        clean, taken
    )  # first, so an IBAN or licence is not read as a card or account
    hits += _pattern_hits(clean, taken)
    hits += _digit_hits(clean, taken)
    hits += _secret_hits(clean, taken)
    return sorted(hits, key=lambda h: h.start)


def sensitive_kinds(text: str | None) -> list[str]:
    """The kinds of sensitive information in `text`, each once, in reading order; empty when none."""
    return list(dict.fromkeys(h.kind for h in find_hits(text)))


def is_sensitive(text: str | None) -> bool:
    return bool(find_hits(text))
