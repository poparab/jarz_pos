"""A shared Google *place* carries its point only as a short Plus Code (order 24441)."""

import unittest
from urllib.parse import quote_plus

from jarz_pos.utils import geo

_DATA = "/data=!4m2!3m1!1s0x145817bad01a64e9:0xa300f713cd6850c8!18m1!1e1?entry=gps"


def _place(text: str) -> str:
	return "https://www.google.com/maps/place/" + quote_plus(text) + _DATA


class TestShortPlusCode(unittest.TestCase):
	def test_order_24441_link(self):
		link = _place(
			"SHE &LILI WOMEN”S WEAR، 49PP+848 بركة النصر-شارع انابيب البترول، جسر السويس، قسم أول السلام"
		)
		self.assertIsNone(geo.parse_maps_link(link))
		lat, lng, precision = geo.parse_delivery_link(link)
		self.assertAlmostEqual(lat, 30.135788, places=5)
		self.assertAlmostEqual(lng, 31.385328, places=5)
		self.assertEqual(precision, geo.PRECISION_PLUS_CODE)

	def test_neighbouring_cells(self):
		# Helwan is south of 30 N, 6th of October west of 31 E.
		for lat, lng, code in ((29.85, 31.33, "V82J+22"), (29.97, 30.94, "XWCR+22")):
			found = geo.parse_delivery_link(_place(f"Shop, {code} Street"))
			self.assertIsNotNone(found)
			self.assertLess(geo.haversine_m(lat, lng, found[0], found[1]), 1000)

	def test_other_cities_and_far_points_refused(self):
		self.assertIsNone(geo.parse_delivery_link(_place("Shop, 49PP+848, Alexandria Governorate")))
		self.assertIsNone(geo.parse_delivery_link(_place("محل 49PP+848 الإسكندرية")))
		self.assertIsNone(geo.parse_delivery_link(_place("Shop, G9PP+848 Street")))

	def test_numbers_are_not_codes(self):
		self.assertIsNone(geo.parse_delivery_link(_place("السيدة خديجه، مدينة نصر 4441 123")))
		self.assertIsNone(geo.parse_delivery_link("49PP+848"))

	def test_real_pin_still_wins(self):
		link = _place("Shop, 49PP+848 Street").replace("!18m1", "!3d30.05!4d31.24!18m1")
		self.assertEqual(geo.parse_delivery_link(link), (30.05, 31.24, geo.PRECISION_PIN))


if __name__ == "__main__":
	unittest.main()
