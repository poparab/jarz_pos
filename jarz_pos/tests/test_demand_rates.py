"""Pure tests for ``services/demand_rates`` (no site, no database).

Run site-less::

    PYTHONPATH="<stub>;<apps>/jarz_pos" python -m unittest jarz_pos.tests.test_demand_rates
"""

import datetime
import unittest

from jarz_pos.services import demand_rates as dr

TODAY = datetime.date(2026, 12, 21)  # window = 11-23 .. 12-20 (28 completed days)
W = "Nasr city - J"
ITEM = "BLU-L"
KEY = (W, ITEM)


def day(offset: int) -> datetime.date:
	"""``offset`` days before today (1 = yesterday)."""
	return TODAY - datetime.timedelta(days=offset)


def line(offset, qty, *, invoice, customer="walk-in", group="Individual", is_return=0, item=ITEM, wh=W):
	return {
		"warehouse": wh, "item_code": item, "posting_date": day(offset), "invoice": invoice,
		"customer": customer, "customer_group": group, "is_return": is_return, "qty": qty,
	}


def stock(offset, qty, *, item=ITEM, wh=W):
	return {"warehouse": wh, "item_code": item, "day": day(offset), "qty": qty}


OPENING = day(29)  # the day before the window opens


class TestCappedRate(unittest.TestCase):
	def test_in_stock_days_are_the_divisor(self):
		# 28 sold, in stock 14 of 28 days -> 2/day (plain 1/day, cap 1.5/day).
		self.assertEqual(1.5, dr.capped_rate(sales=28, in_stock_days=14))
		# 28 sold over 20 in-stock days -> 1.4/day, under the cap.
		self.assertAlmostEqual(1.4, dr.capped_rate(sales=28, in_stock_days=20))

	def test_never_out_of_stock_is_the_plain_rate(self):
		self.assertEqual(1.0, dr.capped_rate(sales=28, in_stock_days=28))

	def test_divisor_is_floored_at_seven_days(self):
		# 3 in-stock days, 14 sold: divisor floored to 7 -> 2/day (not 4.7), and
		# the cap (1.5 * 14/28 = 0.75) then binds.  The floor can never *raise*
		# a rate, only stop a 1-2 day window from exploding before the cap.
		self.assertEqual(0.75, dr.capped_rate(sales=14, in_stock_days=3))
		self.assertEqual(0.75, dr.capped_rate(sales=14, in_stock_days=7))

	def test_cap_is_one_and_a_half_times_plain(self):
		self.assertEqual(1.5, dr.capped_rate(sales=28, in_stock_days=7))

	def test_thin_window_falls_back_to_the_56_day_plain_rate(self):
		# 4 in-stock days and 3 sold: the window says nothing.
		self.assertEqual(
			112 / 56, dr.capped_rate(sales=3, in_stock_days=4, long_sales=112, long_days=56)
		)

	def test_no_sales_is_zero(self):
		self.assertEqual(0.0, dr.capped_rate(sales=0, in_stock_days=28))
		self.assertEqual(0.0, dr.capped_rate(sales=-5, in_stock_days=28))


class TestPercentile(unittest.TestCase):
	def test_p75_is_interpolated_and_rounded_up(self):
		self.assertEqual(26, dr.percentile_ceil([20, 22, 24, 30], 0.75))  # 24 + 0.25 * 6 = 25.5 -> 26
		self.assertEqual(29, dr.percentile_ceil([20, 24, 28, 32], 0.75))  # exactly 29.0 stays 29

	def test_single_value(self):
		self.assertEqual(7, dr.percentile_ceil([7], 0.75))
		self.assertEqual(0, dr.percentile_ceil([], 0.75))


class TestDetectCafes(unittest.TestCase):
	def test_b2b_group_is_a_cafe(self):
		self.assertEqual({"MOJ"}, dr.detect_cafes([{"customer": "MOJ", "customer_group": "B2B", "jars": 3}]))
		self.assertEqual({"D"}, dr.detect_cafes([{"customer": "D", "customer_group": "Distributor", "jars": 1}]))

	def test_two_big_invoices_make_a_cafe(self):
		inv = [{"customer": "Lucaffe", "customer_group": "Individual", "jars": 25}] * 2
		self.assertEqual({"Lucaffe"}, dr.detect_cafes(inv))

	def test_one_big_invoice_or_many_small_ones_do_not(self):
		self.assertEqual(set(), dr.detect_cafes([{"customer": "A", "customer_group": "Individual", "jars": 40}]))
		self.assertEqual(
			set(), dr.detect_cafes([{"customer": "B", "customer_group": "Individual", "jars": 19}] * 5)
		)


class TestComputeRates(unittest.TestCase):
	def _rates(self, lines, points=()):
		return dr.compute_demand_rates(lines, list(points), today=TODAY)

	def test_in_stock_days_count_stock_above_zero_or_a_sale(self):
		# Stock 10 at open, hits 0 on day 20 before today and stays there; one
		# sale on day 5 before today while at 0 still counts that day.
		points = [stock(29, 10), stock(8, 0)]
		lines = [line(15, 10, invoice="S1"), line(5, 1, invoice="S2")]
		out = self._rates(lines, points)[KEY]
		# Days 28..9 before today have stock 10 (20 days), days 8..1 are at 0
		# except day 5 which sold -> 21 in-stock days.
		self.assertEqual(21, out["in_stock_days"])

	def test_rate_divides_by_in_stock_days_not_the_calendar(self):
		# 11 sold over 22 in-stock days: 0.5/day, plain 11/28 = 0.393, cap 0.589.
		points = [stock(29, 5), stock(6, 0)]
		lines = [line(20, 6, invoice="S1"), line(10, 5, invoice="S2")]
		out = self._rates(lines, points)[KEY]
		self.assertEqual(22, out["in_stock_days"])
		self.assertEqual(0.5, out["retail_rate"])
		self.assertEqual(0.393, out["plain_rate"])
		self.assertEqual(0.5, out["planning_rate"])

	def test_the_rate_is_capped_at_one_and_a_half_times_plain(self):
		points = [stock(29, 0), stock(1, 0)]  # empty all window: only sale days count
		lines = [line(d, 2, invoice=f"S{d}") for d in (3, 4, 5, 6, 7, 8, 9, 10)]  # 8 days, 16 jars
		out = self._rates(lines, points)[KEY]
		self.assertEqual(8, out["in_stock_days"])
		self.assertEqual(round(1.5 * 16 / 28, 3), out["retail_rate"])  # 16/8 = 2 capped at 0.857

	def test_a_stock_history_is_the_running_balance_not_a_sum(self):
		# A Stock Reconciliation row has actual_qty 0 but a real qty_after: only
		# qty_after is read, so a count that sets stock to 9 makes the day in stock.
		points = [stock(29, 0), stock(10, 9)]
		out = self._rates([line(2, 1, invoice="S1")], points)[KEY]
		self.assertEqual(10, out["in_stock_days"])  # 10 days at 9 jars (day 10..1)

	def test_cafe_sales_are_split_out_of_the_retail_rate(self):
		lines = [
			line(3, 1, invoice="R1"),
			line(10, 28, invoice="C1", customer="Cafe", group="Individual"),
			line(17, 28, invoice="C2", customer="Cafe", group="Individual"),
		]
		out = self._rates(lines, [stock(29, 100)])[KEY]
		self.assertEqual(round(1 / 28, 3), out["retail_rate"])
		self.assertEqual(2.0, out["cafe_rate"])
		self.assertEqual(round(1 / 28 + 2.0, 3), out["planning_rate"])

	def test_one_off_invoices_of_100_jars_are_left_out(self):
		lines = [
			line(5, 100, invoice="MOJ1", customer="MOJ", group="B2B"),
			line(9, 30, invoice="C1", customer="MOJ", group="B2B"),
		]
		out = self._rates(lines, [stock(29, 500)])[KEY]
		# MOJ1 is 100 jars in total: not a rate.  C1 (30) is.
		self.assertEqual(round(30 / 28, 3), out["cafe_rate"])
		self.assertEqual(0.0, out["retail_rate"])

	def test_cafe_buffer_is_the_p75_of_cafe_lines(self):
		lines = [
			line(5, 20, invoice="C1", customer="Cafe", group="B2B"),
			line(12, 24, invoice="C2", customer="Cafe", group="B2B"),
			line(19, 28, invoice="C3", customer="Cafe", group="B2B"),
			line(26, 32, invoice="C4", customer="Cafe", group="B2B"),
		]
		out = self._rates(lines, [stock(29, 100)])[KEY]
		self.assertEqual(29, out["cafe_buffer"])  # 28 + 0.25 * 4 -> p75 of 20,24,28,32 = 29 (ceil of 29.0)

	def test_cafe_buffer_needs_three_lines(self):
		lines = [
			line(5, 20, invoice="C1", customer="Cafe", group="B2B"),
			line(12, 24, invoice="C2", customer="Cafe", group="B2B"),
		]
		self.assertEqual(0, self._rates(lines, [stock(29, 100)])[KEY]["cafe_buffer"])

	def test_cafe_buffer_ignores_lines_older_than_56_days(self):
		lines = [
			line(5, 20, invoice="C1", customer="Cafe", group="B2B"),
			line(12, 24, invoice="C2", customer="Cafe", group="B2B"),
			line(60, 90, invoice="C3", customer="Cafe", group="B2B"),
			line(70, 90, invoice="C4", customer="Cafe", group="B2B"),
		]
		self.assertEqual(0, self._rates(lines, [stock(29, 100)])[KEY]["cafe_buffer"])

	def test_a_customer_with_two_big_invoices_becomes_a_cafe_by_behaviour(self):
		lines = [
			line(5, 25, invoice="C1", customer="Orbt", group="Individual"),
			line(40, 25, invoice="C2", customer="Orbt", group="Individual"),  # inside 90 days, outside window
			line(3, 2, invoice="R1", customer="walk-in"),
		]
		out = self._rates(lines, [stock(29, 100)])[KEY]
		self.assertEqual(round(25 / 28, 3), out["cafe_rate"])
		self.assertEqual(round(2 / 28, 3), out["retail_rate"])

	def test_returns_net_out_of_their_class(self):
		lines = [line(4, 10, invoice="R1"), line(3, -4, invoice="R2", is_return=1)]
		out = self._rates(lines, [stock(29, 100)])[KEY]
		self.assertEqual(round(6 / 28, 3), out["retail_rate"])

	def test_thin_history_falls_back_to_the_56_day_rate(self):
		# Not in stock until 4 days ago, sold 3 jars then; 56-day sales are the
		# same 3 + 50 older retail jars.
		lines = [line(2, 3, invoice="S1"), line(45, 50, invoice="S2")]
		out = self._rates(lines, [stock(29, 0), stock(4, 10)])[KEY]
		self.assertEqual(4, out["in_stock_days"])
		self.assertEqual(round(53 / 56, 3), out["retail_rate"])

	def test_keys_are_per_warehouse_and_item(self):
		lines = [line(3, 7, invoice="A", wh="Dokki - J"), line(3, 14, invoice="B")]
		out = self._rates(lines, [stock(29, 50, wh="Dokki - J"), stock(29, 50)])
		self.assertEqual(round(7 / 28, 3), out[("Dokki - J", ITEM)]["retail_rate"])
		self.assertEqual(round(14 / 28, 3), out[KEY]["retail_rate"])

	def test_the_payload_has_every_documented_field(self):
		out = self._rates([line(3, 7, invoice="A")], [stock(29, 50)])[KEY]
		self.assertEqual(
			{"retail_rate", "cafe_rate", "cafe_buffer", "plain_rate", "in_stock_days", "planning_rate"},
			set(out),
		)


if __name__ == "__main__":
	unittest.main()
