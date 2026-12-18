import unittest
from cart import price


class Cart(unittest.TestCase):
    def test_discount(self):
        self.assertEqual(price(100, 10), 90)

    def test_rounding(self):
        self.assertEqual(price(111, 10), 99)

    def test_boundaries(self):
        self.assertEqual(price(23, 100), 0)
        self.assertEqual(price(23, 0), 23)

    def test_invalid(self):
        for args in [(-1, 10), (200, 101), (7, -1), (12, True)]:
            with self.assertRaises(ValueError):
                price(*args)
