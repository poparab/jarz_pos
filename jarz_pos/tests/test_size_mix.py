"""Pure tests for ``services/size_mix`` (no site)."""

import unittest

from jarz_pos.services import size_mix as sm

SIZE = {"M1": "Medium", "M2": "Medium", "L1": "Large", "S1": "Small"}


def sold(invoice, item, qty, *, is_return=0, against=""):
	return {"invoice": invoice, "return_against": against, "is_return": is_return, "item_code": item, "qty": qty}


class TestSizeMix(unittest.TestCase):
	def test_shares_and_totals(self):
		out = sm.compute_size_mix(
			[sold("A", "M1", 60), sold("B", "M2", 4), sold("C", "L1", 36)],
			[{"item_code": "M1", "qty": 50}, {"item_code": "L1", "qty": 50}],
			SIZE,
		)
		self.assertEqual(["Medium", "Large"], [r["size"] for r in out])
		self.assertEqual((64, 50), (out[0]["sold"], out[0]["made"]))
		self.assertEqual(0.64, out[0]["sold_share"])
		self.assertEqual(0.5, out[0]["made_share"])
		self.assertEqual(1.0, out[0]["sold_share"] + out[1]["sold_share"])

	def test_returns_net_off(self):
		out = sm.compute_size_mix([sold("A", "M1", 10), sold("R", "M1", -3, is_return=1, against="A")], [], SIZE)
		self.assertEqual(7, out[0]["sold"])

	def test_one_off_invoice_and_its_return_are_excluded(self):
		out = sm.compute_size_mix(
			[sold("BIG", "L1", 150), sold("R", "L1", -10, is_return=1, against="BIG"), sold("A", "L1", 5)],
			[],
			SIZE,
		)
		self.assertEqual(5, out[1]["sold"])

	def test_small_only_when_non_zero(self):
		self.assertNotIn("Small", [r["size"] for r in sm.compute_size_mix([sold("A", "M1", 1)], [], SIZE)])
		out = sm.compute_size_mix([sold("A", "S1", 3)], [], SIZE)
		self.assertIn("Small", [r["size"] for r in out])

	def test_empty_is_zero_shares(self):
		out = sm.compute_size_mix([], [], SIZE)
		self.assertEqual([0, 0], [r["sold"] for r in out])
		self.assertEqual([0.0, 0.0], [r["sold_share"] for r in out])

	def test_unknown_items_ignored(self):
		out = sm.compute_size_mix([sold("A", "ZZZ", 99)], [{"item_code": "ZZZ", "qty": 9}], SIZE)
		self.assertEqual(0, out[0]["sold"] + out[1]["sold"])


if __name__ == "__main__":
	unittest.main()
