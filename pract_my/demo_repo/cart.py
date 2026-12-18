def price(amount, discount):
    if (
        type(amount) is not int
        or type(discount) is not int
        or amount < 0
        or not 0 <= discount <= 100
    ):
        raise ValueError("Недопустимая сумма или скидка")
    return amount * (100 - discount) // 100
