import pytest

from core.units_of_measure import get_quantity


@pytest.mark.parametrize("source,quantity,target,expected", [
    ("100", 1, "1000", .1), ("10K", 1, "10000", 1),
    ("1 GB/Month", 1, "1 TB/Month", .001),
    ("1 GiB", 1, "1 MiB", 1024), ("1 GB Hours", 1, "1 TB Hours", .001),
    ("1 Hour", -2, "1 Minute", -120), ("60 Minutes", 2, "1 Hour", 2),
    ("1 Month", 1, "1 Hour", 720), ("1 Year", 1, "1 Day", 365),
    ("1M API Calls", 1, "1000 Calls", 1000), ("Hours", 0, "1 Hour", 0),
])
def test_reference_conversions(source, quantity, target, expected):
    assert get_quantity(source, quantity, target) == pytest.approx(expected)


@pytest.mark.parametrize("source", ["mystery", "1 GB", "1 Hour/Day/Year", "1Hour", "100", ""])
def test_explicit_conversion_failures(source):
    with pytest.raises(ValueError):
        get_quantity(source, 1, "1 Hour")
