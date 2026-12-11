"""The tokenization key from `QC_TOKENIZATION_KEY` has explicit rules.

Its format used to be guessed at, with three consequences: an all-hex passphrase like `fade`
silently became a 2-byte key, an odd-length hex value raised
`non-hexadecimal number found in fromhex() arg at position 3` with no mention of the variable,
and a variable set to the empty string silently fell back to an ephemeral key — tokens that are
not linkable across restarts, with nothing said.
"""

from __future__ import annotations

import pytest

from qc.domain.errors import ValidationError
from qc.sanitization import actions


@pytest.fixture(autouse=True)
def _fresh_key() -> None:
    actions.reset_token_key(None)
    yield
    actions.reset_token_key(None)


def test_an_unset_key_is_ephemeral(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QC_TOKENIZATION_KEY", raising=False)

    assert len(actions._token_key()) == 32


def test_an_empty_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QC_TOKENIZATION_KEY", "   ")

    with pytest.raises(ValidationError, match="set but empty"):
        actions.stable_token("x")


@pytest.mark.parametrize("key", ["abc", "00", "fade", "ab" * 15])
def test_a_short_or_odd_hex_key_is_refused(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    # `abc` used to raise ValueError from `bytes.fromhex`; `fade` and `00` were accepted as
    # 2-byte and 1-byte keys.
    monkeypatch.setenv("QC_TOKENIZATION_KEY", key)

    with pytest.raises(ValidationError, match="QC_TOKENIZATION_KEY is all hex digits"):
        actions.stable_token("x")


def test_a_passphrase_needs_sixteen_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QC_TOKENIZATION_KEY", "short-key")

    with pytest.raises(ValidationError, match="at least 16 characters"):
        actions.stable_token("x")


def test_the_accepted_forms_are_bytes_and_passphrases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QC_TOKENIZATION_KEY", "ab" * 32)
    assert len(actions._token_key()) == 32
    assert actions.stable_token("x").startswith("tok_")

    actions.reset_token_key(None)
    monkeypatch.setenv("QC_TOKENIZATION_KEY", "a passphrase with spaces")
    assert actions._token_key() == b"a passphrase with spaces"


def test_the_same_key_produces_the_same_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QC_TOKENIZATION_KEY", "ab" * 32)
    first = actions.stable_token("customer-1")
    actions.reset_token_key(None)
    assert actions.stable_token("customer-1") == first
