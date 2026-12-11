"""Tokenize is a one-to-one pseudonym: the value's type is part of what is hashed."""

from __future__ import annotations

from decimal import Decimal

from qc.sanitization.actions import stable_token


def test_values_with_the_same_text_but_different_types_get_different_tokens() -> None:
    # `f"qc-token:{value}"` conflated them: the integer 1, Decimal("1") and the string "1"
    # produced one token, so a sanitized dataset said two different values were one entity.
    tokens = {stable_token(1), stable_token("1"), stable_token(Decimal("1"))}
    assert len(tokens) == 3


def test_the_same_value_still_gets_the_same_token() -> None:
    assert stable_token("customer-1") == stable_token("customer-1")
    assert stable_token(1) == stable_token(1)
    assert stable_token(None) == stable_token(None)
