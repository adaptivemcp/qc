"""Transformation actions (SPEC 8.4).

keep, mask, redact, generalize, tokenize, synthetic, drop, manual_review.
Tokenization uses keyed HMAC (never a plain hash) so low-entropy
identifiers cannot be reversed by dictionary attack.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Any

from qc.domain.enums import ColumnAction
from qc.domain.errors import PolicyDeniedError, ValidationError
from qc.domain.models import ColumnPolicy

# In-memory token key: never persisted to artifacts or logs (SPEC 8.4).
# Loaded once per process from the environment or generated ephemerally.
_TOKEN_KEY: bytes | None = None

REDACTED_MARKER = "[REDACTED]"


#: A passphrase needs this many characters; a hex key this many digits (16 bytes).
_MIN_PASSPHRASE_CHARS = 16
_MIN_HEX_DIGITS = 32


def _token_key() -> bytes:
    """The process tokenization key (SPEC 8.4), from the environment or ephemeral.

    The environment value used to be guessed at: an all-hex string was read as bytes, so a
    passphrase like ``fade`` silently became a 2-byte key, an odd-length one raised
    ``non-hexadecimal number found in fromhex()`` with no mention of the variable, and a
    variable set to the empty string silently fell back to an ephemeral key. The rules are
    explicit now, and every refusal names the variable and the fix.
    """
    global _TOKEN_KEY
    if _TOKEN_KEY is not None:
        return _TOKEN_KEY

    env = os.environ.get("QC_TOKENIZATION_KEY")
    if env is None:
        _TOKEN_KEY = os.urandom(32)
        return _TOKEN_KEY

    text = env.strip()
    if not text:
        raise ValidationError(
            "QC_TOKENIZATION_KEY is set but empty; unset it for an ephemeral key, or give it a value",
            detail={"variable": "QC_TOKENIZATION_KEY"},
        )
    if all(c in "0123456789abcdefABCDEF" for c in text):
        if len(text) % 2 != 0 or len(text) < _MIN_HEX_DIGITS:
            raise ValidationError(
                "QC_TOKENIZATION_KEY is all hex digits, so it is read as bytes: give an even "
                f"number of at least {_MIN_HEX_DIGITS} hex digits ({_MIN_HEX_DIGITS // 2} bytes), "
                "or use a passphrase that is not all hex characters",
                detail={"variable": "QC_TOKENIZATION_KEY", "length": str(len(text))},
            )
        _TOKEN_KEY = bytes.fromhex(text)
        return _TOKEN_KEY
    if len(text) < _MIN_PASSPHRASE_CHARS:
        raise ValidationError(
            f"QC_TOKENIZATION_KEY must be at least {_MIN_PASSPHRASE_CHARS} characters "
            f"(or {_MIN_HEX_DIGITS} hex digits), got {len(text)}",
            detail={"variable": "QC_TOKENIZATION_KEY", "length": str(len(text))},
        )
    _TOKEN_KEY = text.encode()
    return _TOKEN_KEY


def reset_token_key(key: bytes | None = None) -> None:
    """Testing hook: set/clear the process tokenization key."""
    global _TOKEN_KEY
    _TOKEN_KEY = key


def stable_token(value: Any) -> str:
    """Keyed HMAC-SHA256 pseudonym, truncated to 32 hex chars (SPEC 8.4).

    The value's type is part of the hashed text. Converting it away made the integer ``1``,
    ``Decimal("1")`` and the string ``"1"`` one token, so a sanitized dataset reported
    different values as the same entity. (Tokens changed once with this rule; they are
    linkable pseudonyms within a dataset, not a long-term identifier.)
    """
    digest = hmac.new(
        _token_key(), f"qc-token:{type(value).__name__}:{value}".encode(), hashlib.sha256
    )
    return f"tok_{digest.hexdigest()[:32]}"


def transform_value(value: Any, policy: ColumnPolicy, *, column: str = "") -> Any:
    """Apply one column action to one value.

    Returns ``None`` for redacted/dropped. Raises for actions that need
    a generation pass (``synthetic``) or human input (``manual_review``)
    when encountered in a preview path — callers pre-filter those.
    """
    action = policy.action

    if action == ColumnAction.KEEP:
        return value
    if action == ColumnAction.DROP:
        return None
    if action == ColumnAction.REDACT:
        # A NULL has nothing to redact. Writing the marker invented a value where the source
        # had none and destroyed the column's null distribution — every other action
        # (keep/drop/mask/generalize/tokenize/synthetic) leaves a NULL a NULL.
        return None if value is None else REDACTED_MARKER
    if action == ColumnAction.MASK:
        return _mask(value, policy)
    if action == ColumnAction.GENERALIZE:
        return _generalize(value, policy, column=column)
    if action == ColumnAction.TOKENIZE:
        if value is None:
            return None
        return stable_token(value)
    if action == ColumnAction.SYNTHETIC:
        # Preview path: emit a placeholder token so structure is visible
        # without copying source values; real synthesis runs in generate.
        if value is None:
            return None
        return f"synthetic_{stable_token(value)[4:16]}"
    if action == ColumnAction.MANUAL_REVIEW:
        raise PolicyDeniedError(
            f"column '{column}' requires manual review before output",
            detail={"column": column},
        )
    raise ValidationError(f"unknown action {action} for column '{column}'")


def transform_row(value: Any, policy: ColumnPolicy, *, column: str = "") -> Any:
    """Alias used by application layer; same semantics as transform_value."""
    return transform_value(value, policy, column=column)


def _mask(value: Any, policy: ColumnPolicy) -> Any:
    if value is None:
        return None
    s = str(value)
    keep_prefix = max(policy.mask_keep_prefix, 0)
    keep_suffix = max(policy.mask_keep_suffix, 0)
    if keep_prefix + keep_suffix >= len(s):
        # masking would reveal everything: mask middle only
        if len(s) <= 2:
            return policy.mask_char * len(s)
        keep_prefix = min(keep_prefix, 1)
        keep_suffix = min(keep_suffix, 1)
    chars = list(s)
    for i in range(keep_prefix, len(chars) - keep_suffix):
        chars[i] = policy.mask_char
    return "".join(chars)


# `[0-9]`, not `\d`: Python's `\d` matches any Unicode decimal digit, so the year fallback
# returned `٢٠٢٦` for a value that is not an ISO date — the same non-ASCII-digits rule the `year`
# branch above already enforces with `isascii()`. A month/day prefix is ASCII or it is not a date.
_ISO_PATTERNS: dict[str, re.Pattern[str]] = {
    "year": re.compile(r"^[0-9]{4}"),
    "month": re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])"),
    "day": re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"),
}


def _iso_prefix(value: str, fmt: str) -> str:
    """The ISO prefix for `fmt`, falling back to a coarser field, else redaction."""
    if not value:
        # Empty in, empty out — redacting would invent a value that never existed (`first_digit`
        # has the same rule).
        return value
    order = ["day", "month", "year"]
    for candidate in order[order.index(fmt) :]:
        match = _ISO_PATTERNS[candidate].match(value)
        if match:
            return match.group(0)
    return REDACTED_MARKER


def _generalize(value: Any, policy: ColumnPolicy, *, column: str) -> Any:
    if value is None:
        return None
    fmt = policy.generalize_format or "redact"
    s = str(value)

    if fmt == "year":
        prefix = s[:4]
        # Python's `isdigit()` accepts Unicode digits (`²⁰²⁶`), which are not a year: they were
        # returned unchanged, so the policy emitted a value it never generalized.
        if len(prefix) == 4 and prefix.isascii() and prefix.isdigit():
            return prefix
        return REDACTED_MARKER
    # Month and day keep only an ISO-shaped prefix. Truncating blindly returned short values
    # *unchanged* (`month` on "30" was "30"), so a policy claiming to generalize emitted the
    # original — and a timestamp like "2026-1-5 10:00" came out as "2026-1-5 1" for `day`.
    # When the value is not a date, fall back to the coarser field (month -> year) and redact
    # only when not even a year is recognisable.
    if fmt == "month":
        return _iso_prefix(s, "month")
    if fmt == "day":
        return _iso_prefix(s, "day")
    if fmt.startswith("age_band"):
        suffix = fmt.rsplit("_", 1)[-1]
        width = int(suffix) if suffix.isdigit() else 10
        if width <= 0:
            # `age_band_0` divided by zero and crashed the export; an impossible band is not a
            # generalization, so fall back to redaction like an unknown format.
            return REDACTED_MARKER
        try:
            numeric = float(s)
            age = int(numeric)
        except ValueError:
            # `nan` and non-numeric text: no integer value to band.
            return REDACTED_MARKER
        except OverflowError:
            # `1e400`, `inf`, `Infinity`: a valid float with no integer value. This used to
            # abort the whole export; an unbounded age is not a generalization.
            return REDACTED_MARKER
        if numeric < 0:
            # An age cannot be negative. Banding `-5` produced "-10--1", and `int(-0.5)` is 0,
            # which turned an invalid value into a plausible "0-9" — a band the source did not
            # contain. Check the float, not the truncated integer. Redact, like any other input
            # the format cannot represent.
            return REDACTED_MARKER
        lo = (age // width) * width
        return f"{lo}-{lo + width - 1}"
    if fmt == "city":
        return REDACTED_MARKER  # generalization needs a lookup; fail closed
    if fmt == "first_digit":
        # empty input stays empty, matching the month/day branches above:
        # redacting it would invent a non-empty marker that never existed
        if not s:
            return s
        # "First digit", not "first character": a padded, signed or alphabetic value (`" 123"`,
        # `"-123"`, `"abc"`) kept a non-digit and masked the rest, so the "generalized" value
        # contained no digit at all. No leading ASCII digit means there is nothing to keep.
        if s[0].isascii() and s[0].isdigit():
            return s[0] + "*" * (len(s) - 1)
        return REDACTED_MARKER
    return REDACTED_MARKER
