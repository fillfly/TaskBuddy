from pricing import total_after_discount


def receipt(prices, discount):
    return f'Subtotal: {total_after_discount(prices, discount):.2f}'
