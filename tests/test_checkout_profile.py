import unittest
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tracecart_common.checkout_profile import MOBILE_PREFIXES, make_checkout_profile


class CheckoutProfileTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "addresses.sqlite3"
        self.enterContext(patch.dict("os.environ", {"TRACECART_CHECKOUT_ADDRESS_DB": str(path)}))

    def test_each_allowed_prefix_and_eight_numeric_digits(self):
        expected = set("139 138 136 137 135 134 159 158 152 151 150 157 188 187 147 182 183 184 178 195 198 172 197 133 153 189 180 181 177 173 199 191 193 149 190 130 131 132 156 155 186 185 176 175 166 196".split())
        self.assertEqual(len(MOBILE_PREFIXES), len(expected))
        self.assertEqual(set(MOBILE_PREFIXES), expected)
        with (patch("tracecart_common.checkout_profile.SystemRandom", return_value=Random(20261206)),
              patch("tracecart_common.checkout_profile._reserve_address", return_value="虚构街道10号")):
            numbers = [make_checkout_profile()["phone"] for _ in range(4096)]
        self.assertTrue(all(len(number) == 11 and number.isascii() and number.isdigit() for number in numbers))
        self.assertEqual({number[:3] for number in numbers}, expected)
        self.assertTrue(any(number[3] == "0" for number in numbers))
        self.assertGreater(len({number[3:] for number in numbers}), 4000)

    def test_address_collision_retries_even_when_the_generator_restarts(self):
        with patch("tracecart_common.checkout_profile.SystemRandom", side_effect=lambda: Random(42)):
            first = make_checkout_profile()
            second = make_checkout_profile()
        self.assertEqual(first["phone"], second["phone"])
        self.assertEqual(tuple(first[key] for key in ("province", "city", "district")),
                         tuple(second[key] for key in ("province", "city", "district")))
        self.assertNotEqual(first["detail"], second["detail"])
