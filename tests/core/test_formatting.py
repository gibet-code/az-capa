import pytest

from core.formatting import format_storage_size


@pytest.mark.parametrize("size,expected", [
    (0, "0 B"), (1, "1 B"), (999, "999 B"), (1000, "1 KB"), (1050, "1.1 KB"),
    (999949, "999.9 KB"), (999950, "1 MB"), (1000000, "1 MB"),
    (142600000, "142.6 MB"), (1000000000, "1 GB"), (1200000000000, "1.2 TB"),
    (1000000000000000, "1000 TB"),
])
def test_storage_size_uses_decimal_units_and_rounds_boundaries(size, expected):
    assert format_storage_size(size) == expected


@pytest.mark.parametrize("size", [None, -1, True, "1000", 1.5])
def test_storage_size_rejects_invalid_byte_counts(size):
    with pytest.raises(ValueError, match="nonnegative integer"):
        format_storage_size(size)
