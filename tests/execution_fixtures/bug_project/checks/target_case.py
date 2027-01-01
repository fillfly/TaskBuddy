"""Fixed pytest cases for FUTURE real sandbox acceptance, authored before patches.

Named *_case.py so the host's ordinary pytest collection cannot execute them.
"""
import pytest
from pricing import total_after_discount
from presenter import receipt


@pytest.mark.parametrize('prices,discount,expected', [([10, 20], 5, 25), ([8], 2, 6), ([], 0, 0)])
def test_discount_is_deducted(prices, discount, expected):
    assert total_after_discount(prices, discount) == expected


def test_receipt_uses_final_total_label():
    assert receipt([10, 20], 5) == 'Total: 25.00'
