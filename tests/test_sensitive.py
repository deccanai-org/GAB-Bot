"""The shared sensitive-information rules (Work OS contract 3.10): every vector verbatim."""

import json
from pathlib import Path

import pytest

from gab_faq.sensitive import is_sensitive, luhn, sensitive_kinds, verhoeff

VECTORS = [
    ("my card 4111 1111 1111 1111 exp 12/29", ["card_number"]),
    ("4111 1111 1111 1112", []),
    ("aadhaar 2345 6789 0124", ["aadhaar"]),
    ("234567890125", []),
    ("my account number is 50100234567890", ["bank_account"]),
    ("task 50100234567890 failed", []),
    ("call me on 9876543210", []),
    ("IFSC HDFC0001234", ["ifsc"]),
    ("pay to 9876543210@ybl", ["upi"]),
    ("mail me at jay@example.com", []),
    ("PAN ABCPE1234F", ["pan"]),
    ("password: hunter22", ["password"]),
    ("OTP is 482913", ["otp"]),
    ("batch 14 task 4821 reset", []),
]


@pytest.mark.parametrize(("text", "kinds"), VECTORS)
def test_contract_vectors(text, kinds):
    assert sensitive_kinds(text) == kinds


def test_checksums():
    assert luhn("4111111111111111") and not luhn("4111111111111112")
    assert verhoeff("234567890124") and verhoeff("2363")
    assert not verhoeff("234567890125") and not verhoeff("2364")


def test_discord_markup_is_removed_first():
    assert not is_sensitive("<@123456789012345678> hello")
    assert sensitive_kinds("<@999> OTP is 482913") == ["otp"]


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("spin is fine", []),
        ("my opinion is that v4 is better", []),
        ("pin is 4321", ["password"]),
        ("PWD: hunter22", ["password"]),
        ("otp: abcd", []),
        ("otp: ab12", ["otp"]),
        ("my password is not working", []),
        ("pin code: 560001", []),
    ],
)
def test_password_matches_whole_words_only(text, kinds):
    assert sensitive_kinds(text) == kinds


# Contract errata E4: per type a match, a look-alike without context (or, for types that need no
# context, a near-miss shape) and a failing checksum (or, for types without one, a bad format).
DOCUMENT_CASES = {
    "passport": (
        "my passport no J8369854 expires soon",
        "ticket J8369854 is stuck",
        "my passport no Q8369854 expires soon",
    ),
    "voter_id": (
        "voter id ABC1234567",
        "batch ABC1234567 is done",
        "voter id AB12345678",
    ),
    "driving_licence": (
        "driving licence MH14 20110062821",
        "reference MH14 20110062821",
        "driving licence MH14 18110062821",
    ),
    "gstin": (
        "our GSTIN is 27AAPFU0939F1ZV",
        "code 27AAPFU0939F1Z",
        "our GSTIN is 27AAPFU0939F1ZW",
    ),
    "ssn": (
        "ssn 123-45-6789",
        "order 123456789 shipped",
        "ssn 666-12-3456",
    ),
    "us_routing": (
        "routing number 021000021",
        "order 021000021 shipped",
        "routing number 021000022",
    ),
    "iban": (
        "IBAN GB82 WEST 1234 5698 7654 32",
        "code GB82 WEST",
        "IBAN GB82WEST12345698765433",
    ),
    "swift": (
        "swift code DEUTDEFF500",
        "please read DEUTDEFF500",
        "swift code DEUT12FF",
    ),
}


@pytest.mark.parametrize("kind", list(DOCUMENT_CASES))
def test_document_types(kind):
    match, look_alike, bad = DOCUMENT_CASES[kind]
    assert kind in sensitive_kinds(match)
    assert kind not in sensitive_kinds(look_alike)
    assert kind not in sensitive_kinds(bad)


def test_document_checksums():
    from gab_faq.sensitive import aba_ok, gstin_ok, iban_ok, ssn_ok

    assert gstin_ok("27AAPFU0939F1ZV") and not gstin_ok("27AAPFU0939F1ZW")
    assert aba_ok("021000021") and not aba_ok("021000022")
    assert iban_ok("GB82WEST12345698765432") and iban_ok("DE89 3704 0044 0532 0130 00")
    assert not iban_ok("GB82WEST12345698765433")
    assert ssn_ok("123456789")
    assert not any(ssn_ok(v) for v in ("000123456", "666123456", "912345678", "123004567"))
    assert not ssn_ok("123450000")


def test_ssn_without_dashes_needs_context():
    assert "ssn" in sensitive_kinds("social security 123456789")
    assert "ssn" not in sensitive_kinds("invoice 123456789")


SHARED = json.loads(
    (Path(__file__).parent / "fixtures" / "discord_sensitive_vectors.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("vector", SHARED, ids=[v["text"][:40] for v in SHARED])
def test_shared_backend_vectors(vector):
    """The same file the backend suite runs: both sides must return the same kinds."""
    assert sensitive_kinds(vector["text"]) == vector["kinds"]
