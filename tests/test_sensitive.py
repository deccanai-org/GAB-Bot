"""The shared sensitive-information rules (Work OS contract 3.10): every vector verbatim."""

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
        ("otp: abcd", ["otp"]),
    ],
)
def test_password_matches_whole_words_only(text, kinds):
    assert sensitive_kinds(text) == kinds
