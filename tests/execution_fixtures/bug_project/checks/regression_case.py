from pricing import total_after_discount
from presenter import receipt


def test_zero_discount_preserves_sum():
    assert total_after_discount([3, 7], 0) == 10


def test_price_format_remains_two_decimal_places():
    assert receipt([1.2, 2.3], 0).endswith('3.50')
