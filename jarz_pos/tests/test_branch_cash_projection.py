"""Today's pending orders -> the cash each branch can still expect by the end of the day."""

import unittest
from unittest.mock import patch

from jarz_pos.services import branch_cash_projection as bcp


def _row(**kw):
	base = {
		"name": "SI-1",
		"branch": "Dokki",
		"outstanding_amount": 0.0,
		"custom_payment_method": "Cash",
		"custom_shipping_expense": 0.0,
		"custom_is_pickup": 0,
	}
	base.update(kw)
	return base


class OrderProjectionTest(unittest.TestCase):
	def test_cash_delivery_brings_amount_less_courier_fee(self):
		p = bcp.order_projection(_row(outstanding_amount=460, custom_shipping_expense=60))
		self.assertEqual((p["cash_in"], p["courier_fee"], p["net"]), (460, 60, 400))

	def test_prepaid_delivery_costs_the_courier_fee(self):
		p = bcp.order_projection(_row(outstanding_amount=0, custom_payment_method="Instapay", custom_shipping_expense=45))
		self.assertEqual((p["cash_in"], p["net"]), (0, -45))

	def test_non_cash_method_brings_no_cash_even_if_outstanding(self):
		for method in ("Credit", "Kashier Card", "Mobile Wallet", "", None):
			p = bcp.order_projection(_row(outstanding_amount=300, custom_payment_method=method, custom_shipping_expense=50))
			self.assertEqual(p["cash_in"], 0, method)
			self.assertEqual(p["net"], -50, method)

	def test_cash_pickup_brings_the_full_amount(self):
		with patch.object(bcp, "courier_fee", return_value=0.0):
			p = bcp.order_projection(_row(outstanding_amount=276, custom_is_pickup=1))
		self.assertEqual(p["net"], 276)

	def test_territory_rate_used_when_no_stored_fee(self):
		with patch("jarz_pos.services.delivery_handling._get_delivery_expense_amount", return_value=70.0):
			self.assertEqual(bcp.courier_fee(_row(custom_shipping_expense=0)), 70.0)

	def test_stored_fee_is_ignored_on_a_pickup(self):
		with patch("jarz_pos.services.delivery_handling._get_delivery_expense_amount", return_value=0.0):
			self.assertEqual(bcp.courier_fee(_row(custom_shipping_expense=55, custom_is_pickup=1)), 0.0)


class ProjectTodayCashTest(unittest.TestCase):
	def test_sums_per_branch_and_ignores_unknown_branches(self):
		rows = [
			_row(name="A", branch="Dokki", outstanding_amount=460, custom_shipping_expense=60),
			_row(name="B", branch="Dokki", custom_payment_method="Instapay", custom_shipping_expense=40),
			_row(name="C", branch="Nasr city", outstanding_amount=920, custom_shipping_expense=0),
			_row(name="D", branch="Elsewhere", outstanding_amount=999),
		]
		with patch.object(bcp, "_pending_rows", return_value=rows), patch(
			"jarz_pos.services.delivery_handling._get_delivery_expense_amount", return_value=0.0
		):
			out = bcp.project_today_cash(["Dokki", "Nasr city", "6th of october"], "2026-12-05")
		self.assertEqual(out["Dokki"], {"orders": 2, "cash_orders": 1, "cash_in": 460, "courier_fees": 100, "net": 360})
		self.assertEqual(out["Nasr city"]["net"], 920)
		self.assertEqual(out["6th of october"]["orders"], 0)
		self.assertNotIn("Elsewhere", out)

	def test_no_profiles_runs_no_query(self):
		with patch.object(bcp, "_pending_rows") as q:
			self.assertEqual(bcp.project_today_cash([]), {})
		q.assert_not_called()


if __name__ == "__main__":
	unittest.main()
