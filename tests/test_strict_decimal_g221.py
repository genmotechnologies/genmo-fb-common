"""G-221 (FC-09): an amount is a decimal string, never a JSON number."""

from decimal import Decimal

import pytest
from rest_framework import serializers

from genmo_fb_common.serializers import StrictDecimalField

FIELD = dict(max_digits=13, decimal_places=3)


@pytest.mark.parametrize("value", [10, 10.5, 0.1, True, None, ["1"]])
def test_what_is_not_a_string_is_refused(value):
    with pytest.raises(serializers.ValidationError):
        StrictDecimalField(**FIELD).run_validation(value)


@pytest.mark.parametrize("value", ["10", "10.500", Decimal("10.5")])
def test_a_string_is_read_exactly(value):
    assert StrictDecimalField(**FIELD).run_validation(value) == Decimal(value)
