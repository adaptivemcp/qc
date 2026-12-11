"""Value actions leave a NULL a NULL; only the action itself changes a present value."""

from __future__ import annotations

import pytest

from qc.domain.enums import ColumnAction
from qc.domain.models import ColumnPolicy
from qc.sanitization.actions import transform_value


@pytest.mark.parametrize(
    "action",
    [
        ColumnAction.KEEP,
        ColumnAction.REDACT,
        ColumnAction.MASK,
        ColumnAction.GENERALIZE,
        ColumnAction.TOKENIZE,
        ColumnAction.SYNTHETIC,
    ],
)
def test_a_null_input_stays_null(action: ColumnAction) -> None:
    assert transform_value(None, ColumnPolicy(action=action)) is None


def test_redact_still_redacts_a_present_value() -> None:
    policy = ColumnPolicy(action=ColumnAction.REDACT)
    assert transform_value("alice@example.com", policy) == "[REDACTED]"
    assert transform_value("", policy) == "[REDACTED]"
