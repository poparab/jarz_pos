"""Unit tests for the branch replenishment plan.

The arithmetic under test is pure — no ``frappe``, no site — which is the point
of keeping it in ``services/replenishment_planning``.  The endpoint tests at the
bottom patch the five resolvers in ``api/replenishment`` and assert the payload
shape, so a change to the wire contract fails here rather than on a phone.

Run site-less::

    PYTHONPATH="<stub>;<apps>/jarz_pos" python -m unittest jarz_pos.tests.test_replenishment
"""

import datetime
import itertools
import sys
import types
import unittest
from unittest import mock


def _install_frappe_utils_stub() -> None:
	"""Make ``from frappe.utils import ...`` resolve against the site-less stub.

	The stub ``frappe`` is a plain module, not a package, so Python cannot
	import ``frappe.utils`` as a submodule and every ``from frappe.utils
	import`` in the app chain would fail at import time.  Registering a real
	module object in ``sys.modules`` fixes that for the whole process.

	A no-op under a real bench: the genuine ``frappe`` package has ``__path__``
	and must never be shadowed by this.
	"""
	import frappe

	if hasattr(frappe, "__path__"):  # the real package — leave it alone
		return
	if "frappe.utils" in sys.modules:
		return

	def _getdate(value=None):
		if isinstance(value, datetime.datetime):
			return value.date()
		if isinstance(value, datetime.date):
			return value
		if not value:
			return datetime.date.today()
		return datetime.datetime.strptime(str(value)[:10], "%Y-%m-%d").date()

	utils = types.ModuleType("frappe.utils")
	utils.getdate = _getdate
	utils.nowdate = lambda: datetime.date.today().isoformat()
	utils.now_datetime = lambda: datetime.datetime.now()
	utils.add_days = lambda date, days: _getdate(date) + datetime.timedelta(days=days)
	utils.flt = lambda value, precision=None: float(value or 0)
	utils.cint = lambda value: int(float(value or 0))
	utils.cstr = lambda value: "" if value is None else str(value)
	utils.get_datetime = lambda value=None: value
	utils.today = utils.nowdate
	sys.modules["frappe.utils"] = utils
	frappe.utils = utils


_install_frappe_utils_stub()

from jarz_pos.services import replenishment_planning as plan


class TestSellsPerDay(unittest.TestCase):
	def test_rate_is_this_branch_own_sales_over_the_window(self):
		# Nasr city's real 30-day figure: 1,466 jars across the catalogue.
		self.assertEqual(10.0, plan.sells_per_day(qty_sold=300, sales_days=30))
		self.assertEqual(5.0, plan.sells_per_day(qty_sold=150, sales_days=30))

	def test_no_sales_history_is_zero_not_an_error(self):
		self.assertEqual(0.0, plan.sells_per_day(qty_sold=0, sales_days=30))
		self.assertEqual(0.0, plan.sells_per_day(qty_sold=None, sales_days=30))

	def test_net_negative_sales_do_not_become_a_negative_rate(self):
		# More returned than sold in the window.  "-0.4 jars/day" is not a
		# demand signal; it would also flip the suggestion arithmetic.
		self.assertEqual(0.0, plan.sells_per_day(qty_sold=-12, sales_days=30))

	def test_zero_window_is_not_a_division_error(self):
		self.assertEqual(0.0, plan.sells_per_day(qty_sold=100, sales_days=0))


class TestSuggestedQty(unittest.TestCase):
	def _call(self, **kwargs):
		params = {"rate": 10.0, "cover_days": 14, "on_hand": 0.0}
		params.update(kwargs)
		return plan.suggested_qty(**params)

	def test_covers_the_target_from_an_empty_shelf(self):
		self.assertEqual(140, self._call())

	def test_existing_stock_is_deducted(self):
		self.assertEqual(100, self._call(on_hand=40))

	def test_a_full_shelf_asks_for_nothing(self):
		self.assertEqual(0, self._call(on_hand=140))
		self.assertEqual(0, self._call(on_hand=500))

	def test_negative_stock_is_floored_and_never_subtracted(self):
		# Nasr city Chocolate Hazelnut Large is at -55 because jars were sold
		# that were never booked in.  Subtracting that would ship 55 phantom
		# jars on top of the 140 the branch actually needs.
		self.assertEqual(140, self._call(on_hand=-55))
		self.assertEqual(self._call(on_hand=0), self._call(on_hand=-55))

	def test_partial_jar_rounds_up(self):
		# 4.5/day over 14 days = 63 exactly; 4.55/day = 63.7 -> 64 jars.
		self.assertEqual(63, self._call(rate=4.5))
		self.assertEqual(64, self._call(rate=4.55))

	def test_float_noise_does_not_add_a_phantom_jar(self):
		# 0.4 * 35 floats to 14.000000000000002; a naive ceil asks for 15.
		self.assertEqual(14, self._call(rate=0.4, cover_days=35))

	def test_no_sales_history_suggests_nothing(self):
		self.assertEqual(0, self._call(rate=0))


class TestDaysOfCover(unittest.TestCase):
	def test_cover_is_stock_over_this_branch_rate(self):
		self.assertEqual(4.0, plan.days_of_cover(on_hand=40, rate=10.0))

	def test_never_sold_here_is_none_not_a_big_number(self):
		# None, never 999: "never sold here" and "huge pile" must stay
		# distinguishable downstream.
		self.assertIsNone(plan.days_of_cover(on_hand=40, rate=0))

	def test_negative_stock_covers_zero_days_not_negative_days(self):
		self.assertEqual(0.0, plan.days_of_cover(on_hand=-55, rate=10.0))


class TestFillToEqualCover(unittest.TestCase):
	"""The factory is always emptied, lowest cover first."""

	def _fill(self, entries, available):
		return plan.fill_to_equal_cover(
			{k: {"stock": s, "rate": r} for k, (s, r) in entries.items()}, available
		)

	def test_every_jar_leaves_the_factory_even_past_the_target(self):
		# 500 jars for two shops that need far less: all 500 still go out.
		granted = self._fill({"nasr": (0, 10), "dokki": (0, 5)}, 500)
		self.assertEqual(500, sum(granted.values()))

	def test_branches_end_on_the_same_days_of_cover(self):
		# 10/day and 5/day, both empty, 150 jars: 100 + 50 -> 10 days each.
		self.assertEqual({"dokki": 50, "nasr": 100}, self._fill({"nasr": (0, 10), "dokki": (0, 5)}, 150))

	def test_the_emptiest_shop_is_raised_first(self):
		# 2026-11-30 Lotus Large: Nasr City on 0.8 days, the others on 10-13.
		# The proportional split sent 30 / 4 / 2; levelling sends Nasr all 36.
		granted = self._fill(
			{"nasr": (3, 3.89), "dokki": (10, 1.02), "october": (7, 0.54)}, 36
		)
		self.assertEqual({"dokki": 0, "nasr": 36, "october": 0}, granted)

	def test_a_shop_already_above_the_level_gets_nothing(self):
		granted = self._fill({"nasr": (0, 10), "dokki": (100, 5)}, 90)
		self.assertEqual({"dokki": 0, "nasr": 90}, granted)

	def test_a_negative_level_is_filled_first(self):
		# Sold more than it holds: owed jars come before anyone's cover.
		granted = self._fill({"a": (-4, 1), "b": (0, 1)}, 4)
		self.assertEqual({"a": 4, "b": 0}, granted)

	def test_a_shop_that_does_not_sell_it_gets_none_while_another_does(self):
		self.assertEqual({"a": 0, "b": 20}, self._fill({"a": (0, 0), "b": (0, 2)}, 20))

	def test_a_jar_nobody_sells_yet_is_levelled_by_count(self):
		# A new flavour: no sales anywhere, still reaches every shop evenly.
		self.assertEqual({"a": 4, "b": 4, "c": 4}, self._fill({"a": (0, 0), "b": (0, 0), "c": (0, 0)}, 12))

	def test_half_jars_are_not_shipped(self):
		self.assertEqual(7, sum(self._fill({"a": (0, 1), "b": (0, 1)}, 7.9).values()))

	def test_an_empty_or_negative_factory_grants_nothing(self):
		self.assertEqual({"a": 0, "b": 0}, self._fill({"a": (0, 1), "b": (0, 1)}, 0))
		self.assertEqual({"a": 0}, self._fill({"a": (0, 1)}, -12))

	def test_allocation_is_deterministic(self):
		entries = {"a": (0, 1), "b": (0, 1), "c": (0, 1)}
		first = self._fill(entries, 10)
		for _ in range(5):
			self.assertEqual(first, self._fill(entries, 10))
		self.assertEqual(10, sum(first.values()))
		self.assertEqual([3, 3, 4], sorted(first.values()))


class TestPlanningRates(unittest.TestCase):
	def test_real_rates_are_kept_where_a_branch_sells(self):
		self.assertEqual({"a": 2.0, "b": 1.0}, plan.planning_rates({"a": 2, "b": 1}))

	def test_a_branch_with_no_history_is_planned_on_a_quarter_of_the_average_seller(self):
		# A new shop, or one that has not stocked the jar: not starved to zero.
		self.assertEqual({"a": 4.0, "b": 2.0, "new": 0.75}, plan.planning_rates({"a": 4, "b": 2, "new": 0}))

	def test_a_slow_seller_keeps_its_real_rate(self):
		# Only a branch with no sales gets the floor; 0.1/day is real demand,
		# and lifting it would send that shop ~79 real days while the others
		# get 31 (review of 4a0b42f).
		self.assertEqual({"a": 2.0, "b": 1.0, "c": 0.1}, plan.planning_rates({"a": 2, "b": 1, "c": 0.1}))

	def test_one_early_sale_does_not_pull_a_whole_batch(self):
		# A new flavour sold once at one shop: levelled by count, not 60 to one.
		self.assertEqual({"a": 1.0, "b": 1.0, "c": 1.0}, plan.planning_rates({"a": 0.018, "b": 0, "c": 0}))

	def test_a_new_shop_is_not_drained_by_moves(self):
		# Opening stock at a shop with no sales history stays there: it keeps
		# its planned share instead of reading as infinite days of cover.
		payload = plan.build_plan(
			generated_on="",
			company="Jarz",
			source_warehouse="Finished Goods - J",
			cover_days=14,
			sales_days=14,
			items=[{"item_code": "X", "item_name": "X", "item_group": "Large"}],
			branches=[{"warehouse": "Old - J", "branch": "Old"}, {"warehouse": "New - J", "branch": "New"}],
			source_available={"X": 0},
			on_hand={("Old - J", "X"): 10, ("New - J", "X"): 12},
			sold={("Old - J", "X"): 28},  # 2/day; New has sold nothing yet
		)
		# Level 22 / 2.5 = 8.8 days: Old needs 7.6, New keeps 4.4 -> 7 move,
		# never all 12.
		moves = [m["qty"] for m in payload["branch_moves"]]
		self.assertEqual([7], moves)


class TestPosProfileDecidesTheBranches(unittest.TestCase):
	"""An enabled POS Profile's warehouse IS a branch, whatever it is called.

	The fallback rule below decides by name, and one of its factory-side hints
	is "stores" — so a real branch called "Maadi Stores - J" would have been
	silently absent from every replenishment plan, with nothing on screen to
	say a whole shop was missing. Profiles are also self-maintaining: opening a
	branch means creating its profile, and the plan finds it with no deploy.
	"""

	ROWS = [
		{"name": "Finished Goods - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Nasr city - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Maadi Stores - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Raw Material - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Shut Branch - J", "warehouse_type": "", "is_group": 0, "disabled": 1},
		{"name": "All Warehouses - J", "warehouse_type": "", "is_group": 1, "disabled": 0},
	]

	def _select(self, labels):
		from jarz_pos.services import replenishment_planning as rp

		return [
			entry["warehouse"]
			for entry in rp.select_selling_warehouses(
				self.ROWS,
				source_warehouse="Finished Goods - J",
				branch_labels=labels,
			)
		]

	def test_a_branch_the_name_rule_would_hide_is_kept(self):
		selected = self._select({"Nasr city - J": "Nasr city", "Maadi Stores - J": "Maadi"})
		self.assertIn("Maadi Stores - J", selected)
		self.assertIn("Nasr city - J", selected)

	def test_a_warehouse_with_no_profile_is_not_a_branch(self):
		# Raw Material passes nothing anyway, but the point is the rule: with
		# profiles present, "not in the list" is the whole test. A back store
		# that happens to look like a shop must not receive a delivery.
		selected = self._select({"Nasr city - J": "Nasr city"})
		self.assertEqual(["Nasr city - J"], selected)

	def test_the_source_is_never_its_own_branch(self):
		selected = self._select({"Finished Goods - J": "Factory", "Nasr city - J": "Nasr city"})
		self.assertEqual(["Nasr city - J"], selected)

	def test_group_and_disabled_still_lose_even_with_a_profile(self):
		selected = self._select(
			{
				"Nasr city - J": "Nasr city",
				"Shut Branch - J": "Shut",
				"All Warehouses - J": "Group",
			}
		)
		self.assertEqual(["Nasr city - J"], selected)

	def test_no_profiles_at_all_falls_back_to_the_name_rule(self):
		# A site that has not configured POS yet still gets a usable plan.
		selected = self._select({})
		self.assertIn("Nasr city - J", selected)
		self.assertNotIn("Raw Material - J", selected)
		self.assertNotIn("Shut Branch - J", selected)


class TestSelectSellingWarehouses(unittest.TestCase):
	ROWS = [
		{"name": "Finished Goods - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Nasr city - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Dokki - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "6th of october - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Raw Material - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Work In Progress - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Consumables - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Goods In Transit - J", "warehouse_type": "Transit", "is_group": 0, "disabled": 0},
		{"name": "All Warehouses - J", "warehouse_type": "", "is_group": 1, "disabled": 0},
		{"name": "Old Branch - J", "warehouse_type": "", "is_group": 0, "disabled": 1},
	]

	def _select(self, **kwargs):
		from jarz_pos.services.production_planning import is_non_sellable_warehouse

		params = {
			"source_warehouse": "Finished Goods - J",
			"also_excluded": is_non_sellable_warehouse,
		}
		params.update(kwargs)
		return plan.select_selling_warehouses(self.ROWS, **params)

	def test_only_the_three_selling_branches_survive(self):
		self.assertEqual(
			["6th of october - J", "Dokki - J", "Nasr city - J"],
			[entry["warehouse"] for entry in self._select()],
		)

	def test_branch_label_falls_back_to_the_stripped_warehouse_name(self):
		# Exactly the Branch record names on this site.
		self.assertEqual(
			["6th of october", "Dokki", "Nasr city"],
			[entry["branch"] for entry in self._select()],
		)

	def test_pos_profile_supplies_the_branch_label_when_there_is_one(self):
		selected = self._select(branch_labels={"Dokki - J": "Dokki Branch"})
		labels = {entry["warehouse"]: entry["branch"] for entry in selected}
		self.assertEqual("Dokki Branch", labels["Dokki - J"])

	def test_a_new_branch_needs_no_code_change(self):
		rows = self.ROWS + [{"name": "Heliopolis - J", "warehouse_type": "", "is_group": 0, "disabled": 0}]
		selected = plan.select_selling_warehouses(rows, source_warehouse="Finished Goods - J")
		self.assertIn("Heliopolis - J", [entry["warehouse"] for entry in selected])


class TestBuildPlan(unittest.TestCase):
	"""The whole payload, from the real shape of this site's data."""

	ITEMS = [
		{"item_code": "CHOC-L", "item_name": "Chocolate Hazelnut Large", "stock_uom": "Nos"},
		{"item_code": "TIRA-M", "item_name": "Tiramisu Medium", "stock_uom": "Nos"},
	]
	BRANCHES = [
		{"warehouse": "Nasr city - J", "branch": "Nasr city"},
		{"warehouse": "Dokki - J", "branch": "Dokki"},
		{"warehouse": "6th of october - J", "branch": "6th of october"},
	]

	def _plan(self, **kwargs):
		params = dict(
			generated_on="2026-09-10 09:00:00",
			company="Jarz",
			source_warehouse="Finished Goods - J",
			cover_days=14,
			sales_days=30,
			items=self.ITEMS,
			branches=self.BRANCHES,
			# The factory has 100 Chocolate Hazelnut and NONE of the Tiramisu.
			source_available={"CHOC-L": 100, "TIRA-M": 0},
			on_hand={
				# The real negative bin.
				("Nasr city - J", "CHOC-L"): -55,
				("Dokki - J", "CHOC-L"): 10,
				("6th of october - J", "CHOC-L"): 5,
			},
			sold={
				("Nasr city - J", "CHOC-L"): 300,  # 10/day
				("Dokki - J", "CHOC-L"): 150,  # 5/day
				("Nasr city - J", "TIRA-M"): 60,  # 2/day
				# 6th of october has never sold either jar.
			},
		)
		params.update(kwargs)
		return plan.build_plan(**params)

	def _row(self, payload, warehouse, item_code):
		for branch in payload["branches"]:
			if branch["warehouse"] == warehouse:
				for row in branch["items"]:
					if row["item_code"] == item_code:
						return row
		return None

	def test_top_level_shape(self):
		payload = self._plan()
		self.assertEqual(
			{
				"generated_on",
				"company",
				"cover_days",
				"sales_days",
				"source",
				"branches",
				"branch_moves",
				"summary",
				"notice",
			},
			set(payload),
		)
		self.assertEqual(14, payload["cover_days"])
		self.assertEqual(30, payload["sales_days"])
		self.assertEqual("Finished Goods - J", payload["source"]["warehouse"])
		self.assertEqual({"CHOC-L": 100.0, "TIRA-M": 0.0}, payload["source"]["available"])
		self.assertEqual(3, len(payload["branches"]))

	def test_row_shape(self):
		row = self._row(self._plan(), "Dokki - J", "CHOC-L")
		self.assertEqual(
			{
				"item_code",
				"item_name",
				"stock_uom",
				"on_hand",
				"shelf_qty",
				"reserved_qty",
				"stock_is_negative",
				"sells_per_day",
				"days_of_cover",
				"target_days",
				"suggested_qty",
				"available_at_source",
				"send_now",
				"short_by",
				"item_group",
				"jar_size",
				"spare_qty",
				"move_in",
				"move_out",
				"incoming_qty",
				"outgoing_qty",
				"cover_after_days",
			},
			set(row),
		)

	def test_negative_bin_is_reported_raw_and_floored_in_the_maths(self):
		row = self._row(self._plan(), "Nasr city - J", "CHOC-L")
		# Reported raw so somebody goes and counts the shelf...
		self.assertEqual(-55, row["on_hand"])
		self.assertTrue(row["stock_is_negative"])
		self.assertEqual(0.0, row["days_of_cover"])
		# ...and floored to zero in the arithmetic: 10/day x 14 days = 140,
		# not 195.
		self.assertEqual(140, row["suggested_qty"])

	def test_each_branch_uses_its_own_sales_rate(self):
		payload = self._plan()
		self.assertEqual(10.0, self._row(payload, "Nasr city - J", "CHOC-L")["sells_per_day"])
		self.assertEqual(5.0, self._row(payload, "Dokki - J", "CHOC-L")["sells_per_day"])
		# 5/day x 14 = 70, less the 10 on the shelf.
		self.assertEqual(60, self._row(payload, "Dokki - J", "CHOC-L")["suggested_qty"])

	def test_short_supply_evens_out_the_cover_and_the_shortfall_is_stated(self):
		payload = self._plan()
		nasr = self._row(payload, "Nasr city - J", "CHOC-L")
		dokki = self._row(payload, "Dokki - J", "CHOC-L")
		# 200 wanted, 100 in the factory.  Nasr (0 jars, 10/day), Dokki (10
		# jars, 5/day) and 6th of October (5 jars, never sold it: planned on a
		# quarter of the average seller, 1.875/day) all end on ~6.8 days:
		# 68 + 24 + 8, the whole factory.
		self.assertEqual((140, 68, 72), (nasr["suggested_qty"], nasr["send_now"], nasr["short_by"]))
		self.assertEqual((60, 24, 36), (dokki["suggested_qty"], dokki["send_now"], dokki["short_by"]))
		october = self._row(payload, "6th of october - J", "CHOC-L")
		self.assertEqual((0, 8, 0), (october["suggested_qty"], october["send_now"], october["short_by"]))
		self.assertEqual(100.0, nasr["available_at_source"])
		self.assertEqual(100, sum(row["send_now"] for row in [nasr, dokki, october]))

	def test_a_jar_the_factory_has_none_of_is_still_asked_for(self):
		row = self._row(self._plan(), "Nasr city - J", "TIRA-M")
		# 2/day x 14 = 28 needed, 0 available: the need is not silently zeroed,
		# it is reported as a shortfall so somebody makes more.
		self.assertEqual(28, row["suggested_qty"])
		self.assertEqual(0.0, row["available_at_source"])
		self.assertEqual(0, row["send_now"])
		self.assertEqual(28, row["short_by"])

	def test_a_branch_with_no_sales_history_asks_for_nothing_but_gets_a_share(self):
		payload = self._plan()
		october = [b for b in payload["branches"] if b["warehouse"] == "6th of october - J"][0]
		self.assertEqual("6th of october", october["branch"])
		self.assertEqual(
			{
				"items_below_cover": 0,
				"total_suggested": 0.0,
				# Asks for nothing, but the factory is emptied: it gets a share.
				"total_send_now": 8.0,
				"negative_bins": 0,
			},
			october["summary"],
		)
		# The jar it holds is still listed, with an unknown cover rather than a
		# fabricated one...
		stocked = self._row(payload, "6th of october - J", "CHOC-L")
		self.assertEqual(5, stocked["on_hand"])
		self.assertIsNone(stocked["days_of_cover"])
		self.assertEqual(0, stocked["suggested_qty"])
		# ...and the jar it has never stocked or sold is not listed at all.
		self.assertIsNone(self._row(payload, "6th of october - J", "TIRA-M"))

	def test_branch_summaries(self):
		payload = self._plan()
		nasr = [b for b in payload["branches"] if b["warehouse"] == "Nasr city - J"][0]
		self.assertEqual(
			{
				"items_below_cover": 2,  # both jars
				"total_suggested": 168.0,  # 140 + 28
				"total_send_now": 68.0,  # only the chocolate exists
				"negative_bins": 1,
			},
			nasr["summary"],
		)

	def test_overall_summary(self):
		summary = self._plan()["summary"]
		self.assertEqual(3, summary["branches"])
		self.assertEqual(3, summary["items_below_cover"])
		self.assertEqual(228.0, summary["total_suggested"])  # 140 + 28 + 60
		self.assertEqual(100.0, summary["total_send_now"])
		self.assertEqual(136.0, summary["total_short_by"])  # 72 + 36 + 28
		self.assertEqual(1, summary["negative_bins"])

	def test_rows_are_ordered_by_what_to_send_first(self):
		rows = [b for b in self._plan()["branches"] if b["warehouse"] == "Nasr city - J"][0]["items"]
		self.assertEqual(["CHOC-L", "TIRA-M"], [row["item_code"] for row in rows])

	def test_send_now_lines_are_the_transfer_write_shape(self):
		payload = self._plan()
		for branch in payload["branches"]:
			lines = [
				{"item_code": row["item_code"], "qty": row["send_now"]}
				for row in branch["items"]
				if row["send_now"] > 0
			]
			for line in lines:
				self.assertTrue(line["item_code"])
				self.assertGreater(line["qty"], 0)
				self.assertEqual(int(line["qty"]), line["qty"])

	def test_no_branches_still_returns_a_well_formed_payload(self):
		payload = self._plan(branches=[])
		self.assertEqual([], payload["branches"])
		self.assertEqual(0, payload["summary"]["branches"])
		self.assertEqual(0.0, payload["summary"]["total_suggested"])


class TestReservedJars(unittest.TestCase):
	"""Jars sold but not yet dispatched are in the Bin and are not the shelf's."""

	ITEMS = [{"item_code": "CHOC-L", "item_name": "Chocolate Hazelnut Large", "stock_uom": "Nos"}]
	BRANCHES = [{"warehouse": "Nasr city - J", "branch": "Nasr city"}]

	def _row(self, *, on_hand, reserved, sold=300, source=1000):
		payload = plan.build_plan(
			generated_on="",
			company="Jarz",
			source_warehouse="Finished Goods - J",
			cover_days=14,
			sales_days=30,
			items=self.ITEMS,
			branches=self.BRANCHES,
			source_available={"CHOC-L": source},
			on_hand={("Nasr city - J", "CHOC-L"): on_hand},
			sold={("Nasr city - J", "CHOC-L"): sold},  # 10/day -> target 140
			reserved={("Nasr city - J", "CHOC-L"): reserved} if reserved is not None else None,
		)
		return payload["branches"][0]["items"][0]

	def test_has_is_the_bin_minus_jars_sold_and_not_dispatched(self):
		row = self._row(on_hand=50, reserved=12)
		self.assertEqual(38.0, row["on_hand"])
		self.assertEqual(50.0, row["shelf_qty"])
		self.assertEqual(12.0, row["reserved_qty"])
		self.assertEqual(102, row["suggested_qty"])

	def test_no_reservation_is_the_old_figure(self):
		row = self._row(on_hand=50, reserved=None)
		self.assertEqual(50.0, row["on_hand"])
		self.assertEqual(90, row["suggested_qty"])

	def test_sold_more_than_the_shelf_is_owed_on_top(self):
		row = self._row(on_hand=3, reserved=5)
		self.assertEqual(-2.0, row["on_hand"])
		self.assertFalse(row["stock_is_negative"])
		self.assertEqual(142, row["suggested_qty"])

	def test_a_negative_bin_is_still_floored_before_the_reservation(self):
		row = self._row(on_hand=-55, reserved=4)
		self.assertTrue(row["stock_is_negative"])
		self.assertEqual(-59.0, row["on_hand"])
		self.assertEqual(144, row["suggested_qty"])

	def test_jars_sold_and_not_dispatched_are_not_the_shelf_to_give(self):
		self.assertEqual(20.0, plan.physical_free({"shelf_qty": 40, "reserved_qty": 20}))
		self.assertEqual(14.0, plan.physical_free({"shelf_qty": 40, "reserved_qty": 20, "outgoing_qty": 6}))
		self.assertEqual(-4.0, plan.physical_free({"shelf_qty": -55, "reserved_qty": 4}))


class TestJarSize(unittest.TestCase):
	def test_groups_map_to_sizes_including_the_typo(self):
		self.assertEqual("medium", plan.jar_size("Medium"))
		self.assertEqual("medium", plan.jar_size("Meduim"))
		self.assertEqual("large", plan.jar_size(" Large "))
		self.assertEqual("small", plan.jar_size("Small"))
		self.assertEqual("", plan.jar_size("Cakes"))
		self.assertEqual("", plan.jar_size(None))


class TestBranchMoves(unittest.TestCase):
	"""Once the factory is empty, shops even each other out on days of cover."""

	ITEMS = [{"item_code": "LOTUS-L", "item_name": "Lotus Large", "stock_uom": "Nos", "item_group": "Large"}]
	BRANCHES = [
		{"warehouse": "Nasr city - J", "branch": "Nasr city"},
		{"warehouse": "Dokki - J", "branch": "Dokki"},
		{"warehouse": "6th of october - J", "branch": "6th of october"},
	]

	def _plan(self, *, factory, on_hand, sold, pending=None, cover_days=14, sales_days=14, branches=None):
		# Two shops unless a test needs the third: a shop with no history of the
		# jar is planned a share of the factory's jars, which is its own test.
		return plan.build_plan(
			generated_on="2026-11-08 09:00:00",
			company="Jarz",
			source_warehouse="Finished Goods - J",
			cover_days=cover_days,
			sales_days=sales_days,
			items=self.ITEMS,
			branches=branches or self.BRANCHES[:2],
			source_available={"LOTUS-L": factory},
			on_hand=on_hand,
			sold=sold,
			pending_moves=pending,
		)

	def _row(self, payload, warehouse):
		for branch in payload["branches"]:
			if branch["warehouse"] == warehouse:
				for row in branch["items"]:
					return row
		return None

	# Nasr City sells 3/day and holds 2; Dokki sells 1/day and holds 30.
	# 32 jars over 4/day is 8 days each: Nasr needs 24, Dokki keeps 8.
	NASR_LOW = {("Nasr city - J", "LOTUS-L"): 2, ("Dokki - J", "LOTUS-L"): 30}
	SOLD = {("Nasr city - J", "LOTUS-L"): 42, ("Dokki - J", "LOTUS-L"): 14}

	def test_a_low_shop_gives_to_a_lower_one_until_both_are_even(self):
		# The old rule kept Dokki's own 14 days first and moved only 16.
		payload = self._plan(factory=0, on_hand=self.NASR_LOW, sold=self.SOLD)
		self.assertEqual(
			[
				{
					"item_code": "LOTUS-L",
					"item_name": "Lotus Large",
					"jar_size": "large",
					"from_warehouse": "Dokki - J",
					"from_branch": "Dokki",
					"to_warehouse": "Nasr city - J",
					"to_branch": "Nasr city",
					"qty": 22,
				}
			],
			payload["branch_moves"],
		)
		nasr = self._row(payload, "Nasr city - J")
		dokki = self._row(payload, "Dokki - J")
		self.assertEqual(40, nasr["short_by"])  # still the factory's number
		self.assertEqual([{"from_warehouse": "Dokki - J", "from_branch": "Dokki", "qty": 22}], nasr["move_in"])
		self.assertEqual(
			[{"to_warehouse": "Nasr city - J", "to_branch": "Nasr city", "qty": 22}], dokki["move_out"]
		)
		self.assertEqual(22, dokki["spare_qty"])
		self.assertEqual(8.0, nasr["cover_after_days"])
		self.assertEqual(8.0, dokki["cover_after_days"])

	def test_every_shop_low_still_moves_real_data(self):
		# 2026-12-01 Chocolate Hazelnut Large, nothing in the factory:
		# 6th of October 11.5 days, Dokki 13.8, Nasr City 4.1 -> was no move.
		payload = self._plan(
			factory=0,
			cover_days=21,
			sales_days=100,
			branches=self.BRANCHES,
			on_hand={
				("6th of october - J", "LOTUS-L"): 15,
				("Dokki - J", "LOTUS-L"): 22,
				("Nasr city - J", "LOTUS-L"): 22,
			},
			sold={
				("6th of october - J", "LOTUS-L"): 130,
				("Dokki - J", "LOTUS-L"): 159,
				("Nasr city - J", "LOTUS-L"): 534,
			},
		)
		moves = {m["from_warehouse"]: m["qty"] for m in payload["branch_moves"]}
		self.assertEqual({"Dokki - J": 10, "6th of october - J": 5}, moves)
		self.assertTrue(all(m["to_warehouse"] == "Nasr city - J" for m in payload["branch_moves"]))

	def test_a_requested_move_is_not_suggested_again(self):
		# 22 already requested and still pending: the shops are even once it lands.
		payload = self._plan(
			factory=0,
			on_hand=self.NASR_LOW,
			sold=self.SOLD,
			pending={("Dokki - J", "Nasr city - J", "LOTUS-L"): 22},
		)
		self.assertEqual([], payload["branch_moves"])
		self.assertEqual(22.0, self._row(payload, "Nasr city - J")["incoming_qty"])
		self.assertEqual(22.0, self._row(payload, "Dokki - J")["outgoing_qty"])
		self.assertEqual(0, self._row(payload, "Dokki - J")["spare_qty"])

	def test_a_partly_requested_move_suggests_only_the_rest(self):
		payload = self._plan(
			factory=0,
			on_hand=self.NASR_LOW,
			sold=self.SOLD,
			pending={("Dokki - J", "Nasr city - J", "LOTUS-L"): 10},
		)
		self.assertEqual([12], [m["qty"] for m in payload["branch_moves"]])

	def test_the_factory_goes_first_and_moves_level_the_rest(self):
		payload = self._plan(factory=35, on_hand=self.NASR_LOW, sold=self.SOLD)
		# All 35 go to the empty shop (Dokki is on 30 days already)...
		self.assertEqual(35, self._row(payload, "Nasr city - J")["send_now"])
		self.assertEqual(0, self._row(payload, "Dokki - J")["send_now"])
		# ...then Nasr on 12.3 days < 14 takes 13 from Dokki: both ~16.8.
		self.assertEqual([13], [m["qty"] for m in payload["branch_moves"]])

	def test_no_move_into_a_shop_that_already_has_its_cover(self):
		payload = self._plan(factory=100, on_hand=self.NASR_LOW, sold=self.SOLD)
		# The factory alone lifts both above 14 days: no shop-to-shop trip.
		self.assertEqual([], payload["branch_moves"])
		self.assertEqual(
			100, sum(self._row(payload, w)["send_now"] for w in ("Nasr city - J", "Dokki - J"))
		)

	def test_a_move_below_the_minimum_is_not_suggested(self):
		# Nasr 3/day holds 9 (3 days), Dokki 1/day holds 5 (5 days): level
		# 3.5 days -> a 1-jar move.  Not worth a van.
		payload = self._plan(
			factory=0,
			on_hand={("Nasr city - J", "LOTUS-L"): 9, ("Dokki - J", "LOTUS-L"): 5},
			sold=self.SOLD,
		)
		self.assertEqual([], payload["branch_moves"])

	def test_shops_already_close_are_left_alone(self):
		# 30/day each on 5 and 6.5 days: a 22-jar move, but only a 1.5-day gap.
		payload = self._plan(
			factory=0,
			on_hand={("Nasr city - J", "LOTUS-L"): 150, ("Dokki - J", "LOTUS-L"): 195},
			sold={("Nasr city - J", "LOTUS-L"): 420, ("Dokki - J", "LOTUS-L"): 420},
		)
		self.assertEqual([], payload["branch_moves"])

	def test_the_biggest_shortfall_is_served_first_from_one_donor(self):
		payload = self._plan(
			factory=0,
			branches=self.BRANCHES,
			on_hand={
				("Nasr city - J", "LOTUS-L"): 0,
				("6th of october - J", "LOTUS-L"): 0,
				("Dokki - J", "LOTUS-L"): 20,
			},
			sold={
				("Nasr city - J", "LOTUS-L"): 14,  # 1/day
				("6th of october - J", "LOTUS-L"): 7,  # 0.5/day
				# Dokki never sold it: planned on a quarter of the average
				# seller (0.19/day), it keeps ~12 days' worth -- 4 jars.
			},
		)
		moves = [(m["to_warehouse"], m["qty"]) for m in payload["branch_moves"]]
		self.assertEqual([("Nasr city - J", 11), ("6th of october - J", 5)], moves)

	def test_a_giver_never_gives_jars_still_on_their_way_to_it(self):
		# Dokki holds 0 but has 30 coming from the factory: nothing to give.
		payload = self._plan(
			factory=0,
			on_hand={("Nasr city - J", "LOTUS-L"): 0, ("Dokki - J", "LOTUS-L"): 0},
			sold=self.SOLD,
			pending={("Finished Goods - J", "Dokki - J", "LOTUS-L"): 30},
		)
		self.assertEqual([], payload["branch_moves"])


class TestFactoryIsAlwaysEmptied(unittest.TestCase):
	ITEMS = [{"item_code": "MANGO-M", "item_name": "Mango Medium", "stock_uom": "Nos", "item_group": "Medium"}]
	BRANCHES = [
		{"warehouse": "Nasr city - J", "branch": "Nasr city"},
		{"warehouse": "Dokki - J", "branch": "Dokki"},
	]

	def _plan(self, **kwargs):
		params = dict(
			generated_on="",
			company="Jarz",
			source_warehouse="Finished Goods - J",
			cover_days=21,
			sales_days=10,
			items=self.ITEMS,
			branches=self.BRANCHES,
			source_available={"MANGO-M": 60},
			on_hand={("Nasr city - J", "MANGO-M"): 50, ("Dokki - J", "MANGO-M"): 50},
			sold={("Nasr city - J", "MANGO-M"): 20, ("Dokki - J", "MANGO-M"): 10},
		)
		params.update(kwargs)
		return plan.build_plan(**params)

	def _send(self, payload):
		return {
			branch["warehouse"]: sum(r["send_now"] for r in branch["items"]) for branch in payload["branches"]
		}

	def test_jars_go_out_even_when_every_shop_is_above_target(self):
		# Both shops are on 25-50 days against a 21-day target: before, all 60
		# stayed in the factory.  Now every jar goes, the faster seller first.
		payload = self._plan()
		self.assertEqual(60, sum(self._send(payload).values()))
		self.assertEqual(0.0, payload["summary"]["left_in_factory"])
		self.assertEqual(0, payload["summary"]["items_below_cover"])

	def test_pending_factory_sends_are_not_free_and_count_as_incoming(self):
		payload = self._plan(pending_moves={("Finished Goods - J", "Nasr city - J", "MANGO-M"): 40})
		self.assertEqual({"MANGO-M": 20.0}, payload["source"]["available"])
		self.assertEqual({"MANGO-M": 40.0}, payload["source"]["pending_out"])
		self.assertEqual(20, sum(self._send(payload).values()))
		nasr = payload["branches"][0]["items"][0]
		self.assertEqual(40.0, nasr["incoming_qty"])
		self.assertEqual(50.0, nasr["on_hand"])  # "Has" is the shelf, not what is coming

	def test_a_send_already_in_transit_does_not_come_off_the_factory(self):
		payload = self._plan(pending_moves={("__in_transit__", "Nasr city - J", "MANGO-M"): 40})
		self.assertEqual({"MANGO-M": 60.0}, payload["source"]["available"])
		self.assertEqual(40.0, payload["branches"][0]["items"][0]["incoming_qty"])

	def test_a_shop_with_nothing_to_show_still_lists_what_it_is_sent(self):
		# A new jar nobody has stocked or sold: still split, and still listed.
		payload = self._plan(on_hand={}, sold={}, source_available={"MANGO-M": 10})
		self.assertEqual({"Nasr city - J": 5, "Dokki - J": 5}, self._send(payload))


class TestCoerceDays(unittest.TestCase):
	def _call(self, value):
		return plan.coerce_days(value, default=14, minimum=1, maximum=90)

	def test_a_query_string_number_is_accepted(self):
		self.assertEqual(21, self._call("21"))

	def test_blank_and_junk_fall_back_to_the_default(self):
		self.assertEqual(14, self._call(None))
		self.assertEqual(14, self._call(""))
		self.assertEqual(14, self._call("soon"))

	def test_zero_means_unset_not_suppress_everything(self):
		self.assertEqual(14, self._call(0))

	def test_absurd_values_are_clamped(self):
		self.assertEqual(90, self._call(3650))


class TestResolveJarItems(unittest.TestCase):
	"""The jar catalogue is every size: Small, Medium and Large."""

	def test_reads_all_three_sizes(self):
		from jarz_pos.api import replenishment as api

		rows = [
			{"item_code": "MOL-S", "item_name": "Molten Small", "stock_uom": "Nos", "item_group": "Small"},
			{"item_code": "MOL-M", "item_name": "Molten Medium", "stock_uom": "Nos", "item_group": "Medium"},
		]
		get_all = mock.Mock(return_value=rows)
		with mock.patch.object(api.frappe, "get_all", get_all, create=True):
			items = api._resolve_jar_items()

		filters = get_all.call_args.kwargs["filters"]
		self.assertEqual(["in", ["Small", "Medium", "Large"]], filters["item_group"])
		self.assertEqual(["Small", "Medium"], [i["item_group"] for i in items])


class TestResolveSourceWarehouse(unittest.TestCase):
	"""The factory store is the Company's ``default_fg_warehouse``.

	v16's ``set_company_wise_warehouses`` patch moved the field off
	Manufacturing Settings, and ``get_single_value`` raises on a field the meta
	no longer has — so the old read failed on every call and the screen always
	ran on the name guess.
	"""

	ROWS = [
		{"name": "Nasr city - J"},
		{"name": "Finished Goods - J"},
	]

	def _call(self, source=None, rows=None, company="JARZ", get_value=None):
		from jarz_pos.api import replenishment as api

		db = mock.Mock()
		db.get_value = get_value or mock.Mock(return_value="Factory Store - J")
		db.get_single_value = mock.Mock(
			side_effect=AssertionError("Manufacturing Settings no longer has the field")
		)
		with (
			mock.patch.object(api.frappe, "db", db, create=True),
			mock.patch.object(api, "_log_failure") as log_failure,
		):
			result = api._resolve_source_warehouse(source, self.ROWS if rows is None else rows, company)
		return result, db, log_failure

	def test_the_callers_choice_wins_without_a_read(self):
		result, db, _ = self._call(source="  Dokki - J  ")
		self.assertEqual("Dokki - J", result)
		db.get_value.assert_not_called()

	def test_the_company_default_is_read_off_the_company(self):
		result, db, log_failure = self._call()
		self.assertEqual("Factory Store - J", result)
		db.get_value.assert_called_once_with("Company", "JARZ", "default_fg_warehouse")
		db.get_single_value.assert_not_called()
		log_failure.assert_not_called()

	def test_a_company_without_one_falls_to_the_name_guess(self):
		result, _, log_failure = self._call(get_value=mock.Mock(return_value=None))
		self.assertEqual("Finished Goods - J", result)
		log_failure.assert_not_called()

	def test_no_company_skips_the_read_and_guesses(self):
		result, db, _ = self._call(company=None)
		self.assertEqual("Finished Goods - J", result)
		db.get_value.assert_not_called()

	def test_a_failed_read_is_logged_and_falls_to_the_name_guess(self):
		result, _, log_failure = self._call(get_value=mock.Mock(side_effect=Exception("db down")))
		self.assertEqual("Finished Goods - J", result)
		log_failure.assert_called_once()
		self.assertEqual("JARZ Replenishment - FG warehouse read failed", log_failure.call_args.args[0])

	def test_nothing_configured_and_nothing_to_guess_is_none(self):
		result, _, _ = self._call(rows=[{"name": "Nasr city - J"}], get_value=mock.Mock(return_value=None))
		self.assertIsNone(result)


class TestEndpoint(unittest.TestCase):
	"""The API layer, with every database read patched out."""

	def _call(self, **overrides):
		from jarz_pos.api import replenishment as api

		patches = {
			"_ensure_transfer_access": lambda: None,
			"_resolve_company": lambda company: "Jarz",
			"_resolve_warehouse_rows": lambda company: [
				{"name": "Finished Goods - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
				{"name": "Nasr city - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
				{"name": "Dokki - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
				{"name": "Raw Material - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
			],
			"_resolve_source_warehouse": lambda source, rows, company: "Finished Goods - J",
			"_resolve_branch_labels": lambda: {},
			"_resolve_jar_items": lambda: [
				{"item_code": "CHOC-L", "item_name": "Chocolate Hazelnut Large", "stock_uom": "Nos"},
			],
			"_resolve_stock": lambda warehouses, codes: {
				("Finished Goods - J", "CHOC-L"): 100.0,
				("Nasr city - J", "CHOC-L"): -55.0,
				("Dokki - J", "CHOC-L"): 10.0,
			},
			"_resolve_sales": lambda warehouses, codes, days: {
				("Nasr city - J", "CHOC-L"): 300.0,
				("Dokki - J", "CHOC-L"): 150.0,
			},
			"_resolve_pending_moves": lambda warehouses, codes, source=None: {},
			"_resolve_reserved": lambda warehouses, codes: {},
			"_generated_on": lambda: "2026-09-10 09:00:00",
		}
		demand = overrides.pop("_demand_rates", lambda *a, **k: {})
		patches.update(overrides)

		with mock.patch.multiple(api, **{k: mock.Mock(side_effect=v) for k, v in patches.items()}):
			with mock.patch.object(api._demand, "get_demand_rates", side_effect=demand):
				return api.get_branch_replenishment()

	def test_demand_rates_drive_sells_per_day_and_add_fields(self):
		rates = {
			("Nasr city - J", "CHOC-L"): {
				"retail_rate": 6.0, "cafe_rate": 2.0, "cafe_buffer": 12,
				"plain_rate": 7.0, "in_stock_days": 20, "planning_rate": 8.0,
			},
			("Dokki - J", "CHOC-L"): {
				"retail_rate": 3.0, "cafe_rate": 0.0, "cafe_buffer": 0,
				"plain_rate": 3.0, "in_stock_days": 28, "planning_rate": 3.0,
			},
		}
		payload = self._call(_demand_rates=lambda *a, **k: rates)
		rows = {b["warehouse"]: b["items"][0] for b in payload["branches"]}
		nasr = rows["Nasr city - J"]
		self.assertEqual(8.0, nasr["sells_per_day"])
		self.assertEqual(
			(6.0, 2.0, 12.0, 20),
			(nasr["retail_rate"], nasr["cafe_rate"], nasr["cafe_buffer"], nasr["in_stock_days"]),
		)
		# Old fields are all still there for the old app.
		for field in ("on_hand", "shelf_qty", "days_of_cover", "suggested_qty", "send_now", "short_by"):
			self.assertIn(field, nasr)
		# The whole pile still goes out.
		self.assertEqual(100.0, payload["summary"]["total_send_now"])

	def test_a_failed_demand_read_falls_back_to_the_old_plain_rate(self):
		payload = self._call()  # demand read returns {} -> sold / sales_days
		nasr = next(b for b in payload["branches"] if b["warehouse"] == "Nasr city - J")["items"][0]
		self.assertAlmostEqual(300.0 / 28, nasr["sells_per_day"], places=3)
		self.assertNotIn("retail_rate", nasr)

	def test_the_endpoint_composes_the_same_plan(self):
		payload = self._call()
		self.assertEqual("Finished Goods - J", payload["source"]["warehouse"])
		# 7 days of cover over a 28-day rate window (2026-12-21; was 21 / 56).
		self.assertEqual(7, payload["cover_days"])
		self.assertEqual(28, payload["sales_days"])
		self.assertEqual(
			["Dokki - J", "Nasr city - J"],
			sorted(branch["warehouse"] for branch in payload["branches"]),
		)
		self.assertEqual(100.0, payload["summary"]["total_send_now"])
		self.assertEqual(1, payload["summary"]["negative_bins"])

	def test_the_factory_store_is_not_listed_as_a_branch(self):
		warehouses = [b["warehouse"] for b in self._call()["branches"]]
		self.assertNotIn("Finished Goods - J", warehouses)
		self.assertNotIn("Raw Material - J", warehouses)

	def test_a_failed_stock_read_degrades_to_nothing_to_send(self):
		payload = self._call(_resolve_stock=lambda warehouses, codes: {})
		self.assertEqual(0.0, payload["summary"]["total_send_now"])
		self.assertEqual(2, len(payload["branches"]))

	def test_no_factory_store_returns_a_well_formed_empty_payload(self):
		payload = self._call(_resolve_source_warehouse=lambda source, rows, company: None)
		self.assertIsNone(payload["source"]["warehouse"])
		self.assertEqual([], payload["branches"])
		self.assertIn("factory store", payload["notice"])
		# v16 moved the setting; pointing the owner at the old screen is a dead end.
		self.assertIn("Company", payload["notice"])
		self.assertNotIn("Manufacturing Settings", payload["notice"])

	def test_the_resolved_company_reaches_the_factory_store_lookup(self):
		seen = []

		def _source(source, rows, company):
			seen.append(company)
			return "Finished Goods - J"

		self._call(_resolve_source_warehouse=_source)
		self.assertEqual(["Jarz"], seen)

	def test_the_permission_gate_is_the_transfer_gate(self):
		from jarz_pos.api import replenishment as api
		from jarz_pos.api import transfer

		self.assertIs(transfer._ensure_transfer_access, api._ensure_transfer_access)

	def test_the_gate_runs_before_any_read(self):
		from jarz_pos.api import replenishment as api

		class Denied(Exception):
			pass

		with (
			mock.patch.object(api, "_ensure_transfer_access", side_effect=Denied),
			mock.patch.object(api, "_resolve_company") as company,
		):
			with self.assertRaises(Denied):
				api.get_branch_replenishment()
			company.assert_not_called()


class TestProductionRoundEndpoint(unittest.TestCase):
	"""``get_production_round`` with every database read patched out."""

	WAREHOUSES = [
		{"name": "Finished Goods - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Nasr city - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Dokki - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Raw Material - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
		{"name": "Work In Progress - J", "warehouse_type": "", "is_group": 0, "disabled": 0},
	]

	def _patches(self, **overrides):
		self.seen = {}

		def _material_stock(warehouses, codes, notices):
			self.seen["material_warehouses"] = sorted(warehouses)
			self.seen["material_codes"] = sorted(codes)
			return {"LID": 30.0, "LID-B": 10.0}

		patches = {
			"_ensure_production_view_access": lambda: None,
			"_resolve_company": lambda company: "Jarz",
			"_resolve_warehouse_rows": lambda company: self.WAREHOUSES,
			"_resolve_source_warehouse": lambda source, rows, company: "Finished Goods - J",
			"_resolve_branch_labels": lambda: {},
			"_resolve_jar_items": lambda: [
				{
					"item_code": "BLU-L",
					"item_name": "Blueberry Large",
					"stock_uom": "Nos",
					"item_group": "Large",
				},
			],
			"_resolve_stock": lambda warehouses, codes: {
				("Finished Goods - J", "BLU-L"): 76.0,
				("Nasr city - J", "BLU-L"): 1.0,
				("Dokki - J", "BLU-L"): 28.0,
			},
			"_resolve_weekly_sales": lambda warehouses, codes, from_date, to_date, notices: {
				("Nasr city - J", "BLU-L"): {i: 35.8 for i in range(8)},
				("Dokki - J", "BLU-L"): {i: 20.0 for i in range(8)},
			},
			"_resolve_bom_tree": lambda codes, notices: {
				"BLU-L": {
					"name": "BOM-BLU-L",
					"quantity": 1,
					"lines": [
						{"item_code": "LID", "stock_qty": 1, "stock_uom": "Nos", "do_not_explode": 0},
					],
				},
			},
			"_resolve_item_alternatives": lambda codes, notices: [
				{"item_code": "LID", "alternative_item_code": "LID-B", "two_way": 0},
			],
			"_resolve_material_stock": _material_stock,
			"_resolve_item_meta": lambda codes, notices: {
				"LID": {"item_name": "Jar Lid 330", "item_group": "Packaging", "stock_uom": "Nos"},
			},
			"_generated_on": lambda: "2026-09-23 18:00:00.123456",
		}
		patches.update(overrides)
		return patches

	def _call(self, overrides=None, **kwargs):
		from jarz_pos.api import replenishment as api

		patches = self._patches(**(overrides or {}))
		with mock.patch.multiple(api, **{k: mock.Mock(side_effect=v) for k, v in patches.items()}):
			return api.get_production_round(**kwargs)

	def test_contract_shape_and_defaults(self):
		payload = self._call()
		self.assertEqual(
			{
				"generated_on",
				"company",
				"source_warehouse",
				"cycle_days",
				"backup_days",
				"cover_days",
				"sales_weeks",
				"sales_from",
				"sales_to",
				"batch_sizes",
				"summary",
				"branches",
				"items",
				"prep",
				"materials",
				"notices",
			},
			set(payload),
		)
		self.assertEqual("2026-09-23 18:00:00", payload["generated_on"])
		self.assertEqual(
			(14, 7, 21, 8),
			(
				payload["cycle_days"],
				payload["backup_days"],
				payload["cover_days"],
				payload["sales_weeks"],
			),
		)
		self.assertEqual({"Small": 180, "Medium": 120, "Large": 77}, payload["batch_sizes"])
		self.assertEqual("Finished Goods - J", payload["source_warehouse"])

	def test_the_round_is_computed_end_to_end(self):
		payload = self._call()
		item = payload["items"][0]
		self.assertEqual(
			(139, 63, 1.0, 77, "now"),
			(
				item["total_fill"],
				item["net_need"],
				item["batches"],
				item["jars"],
				item["status"],
			),
		)
		lid = payload["materials"][0]
		self.assertEqual(77.0, lid["required"])
		self.assertEqual(10.0, lid["alternative_on_hand"])
		self.assertEqual(37.0, lid["missing"])
		self.assertEqual(["LID"], item["blocked_by"])

	def test_query_params_are_clamped(self):
		payload = self._call(
			cycle_days="999", backup_days="0", sales_weeks="1", batch_medium="abc", batch_large="60"
		)
		self.assertEqual(60, payload["cycle_days"])
		self.assertEqual(0, payload["backup_days"])
		self.assertEqual(2, payload["sales_weeks"])
		self.assertEqual({"Small": 180, "Medium": 120, "Large": 60}, payload["batch_sizes"])

	def test_small_batch_param_reaches_the_round(self):
		payload = self._call(batch_small="150")
		self.assertEqual(150, payload["batch_sizes"]["Small"])
		payload = self._call(batch_small="junk")
		self.assertEqual(180, payload["batch_sizes"]["Small"])

	def test_small_jars_are_planned_on_the_small_batch(self):
		items = [
			{"item_code": "BLU-L", "item_name": "Blueberry Large", "stock_uom": "Nos", "item_group": "Large"},
			{"item_code": "MOL-S", "item_name": "Molten Small", "stock_uom": "Nos", "item_group": "Small"},
		]
		weekly = {
			("Nasr city - J", "BLU-L"): {i: 35.8 for i in range(8)},
			("Dokki - J", "BLU-L"): {i: 20.0 for i in range(8)},
			("Nasr city - J", "MOL-S"): {i: 20.0 for i in range(8)},
		}
		payload = self._call(
			overrides={
				"_resolve_jar_items": lambda: items,
				"_resolve_weekly_sales": lambda warehouses, codes, from_date, to_date, notices: weekly,
			}
		)
		self.assertEqual(["MOL-S", "BLU-L"], [i["item_code"] for i in payload["items"]])
		small = payload["items"][0]
		self.assertEqual((180, 0.5, 90), (small["batch_size"], small["batches"], small["jars"]))
		self.assertEqual(90, payload["summary"]["jars"]["Small"])

	def test_empty_catalogue_notice_names_every_size(self):
		payload = self._call(overrides={"_resolve_jar_items": lambda: []})
		self.assertIn(
			"No finished jars found in the Small, Medium or Large item groups.",
			payload["notices"],
		)

	def test_material_stock_excludes_branches_and_wip(self):
		self._call()
		self.assertEqual(["Finished Goods - J", "Raw Material - J"], self.seen["material_warehouses"])
		# Alternatives' stock is read in the same query.
		self.assertIn("LID-B", self.seen["material_codes"])

	def test_no_factory_store_is_a_notice_not_an_error(self):
		payload = self._call(overrides={"_resolve_source_warehouse": lambda source, rows, company: None})
		self.assertIsNone(payload["source_warehouse"])
		self.assertTrue(any("factory store" in n for n in payload["notices"]))
		# Factory stock counts as zero: the full 139 has to be made.
		self.assertEqual(139, payload["items"][0]["net_need"])

	def test_the_gate_runs_before_any_read(self):
		from jarz_pos.api import replenishment as api

		class Denied(Exception):
			pass

		with (
			mock.patch.object(api, "_ensure_production_view_access", side_effect=Denied),
			mock.patch.object(api, "_resolve_company") as company,
		):
			with self.assertRaises(Denied):
				api.get_production_round()
			company.assert_not_called()

	def test_the_gate_is_the_production_board_gate(self):
		from jarz_pos.api import production
		from jarz_pos.api import replenishment as api

		self.assertIs(production._ensure_production_view_access, api._ensure_production_view_access)


if __name__ == "__main__":
	unittest.main()


class TestNegativeBinLevelling(unittest.TestCase):
	"""2026-12-21: ``level_stock`` floored a negative Bin to 0 *before* adding what
	was incoming, so Bin -10 with 15 coming read as 15 jars instead of 5."""

	def test_negative_bin_with_incoming_levels_on_the_net(self):
		row = {"shelf_qty": -10, "reserved_qty": 0, "outgoing_qty": 0, "incoming_qty": 15}
		self.assertEqual(5.0, plan.level_stock(row))

	def test_a_miscounted_bin_is_floored_but_sold_jars_are_owed(self):
		self.assertEqual(0.0, plan.level_stock({"shelf_qty": -10, "incoming_qty": 4}))
		self.assertEqual(0.0, plan.level_stock({"shelf_qty": -55}))
		self.assertEqual(-2.0, plan.level_stock({"shelf_qty": 3, "reserved_qty": 5}))
		self.assertEqual(-4.0, plan.level_stock({"shelf_qty": -55, "reserved_qty": 4}))
		self.assertEqual(
			7.0, plan.level_stock({"shelf_qty": 10, "reserved_qty": 2, "outgoing_qty": 4, "incoming_qty": 3})
		)

	def test_what_a_branch_can_give_away_is_still_floored_per_term(self):
		row = {"shelf_qty": -10, "reserved_qty": 0, "outgoing_qty": 0, "incoming_qty": 15}
		self.assertEqual(0.0, plan.physical_free(row))


class TestSendingBranchByBranch(unittest.TestCase):
	"""2026-12-31: branches are sent one after another, and 8 Mango Medium stayed in
	the factory because Dokki's 15 owed jars only counted once its load was on
	the way."""

	FACTORY = "Finished Goods - J"
	BRANCHES = [
		{"warehouse": "6th of october - J", "branch": "6th of october"},
		{"warehouse": "Dokki - J", "branch": "Dokki"},
		{"warehouse": "Nasr city - J", "branch": "Nasr city"},
	]

	def _offers(self, pending):
		payload = plan.build_plan(
			generated_on="", company="J", source_warehouse=self.FACTORY, cover_days=7, sales_days=10,
			items=[{"item_code": "MANGO-M", "item_name": "Mango Medium", "stock_uom": "Nos", "item_group": "Medium"}],
			branches=self.BRANCHES, source_available={"MANGO-M": 60},
			on_hand={
				("6th of october - J", "MANGO-M"): 5,
				("Dokki - J", "MANGO-M"): 1,
				("Nasr city - J", "MANGO-M"): 2,
			},
			sold={
				("6th of october - J", "MANGO-M"): 15,
				("Dokki - J", "MANGO-M"): 35,
				("Nasr city - J", "MANGO-M"): 35,
			},
			reserved={("Dokki - J", "MANGO-M"): 16, ("Nasr city - J", "MANGO-M"): 11},
			pending_moves=pending,
		)
		return {b["warehouse"]: sum(r["send_now"] for r in b["items"]) for b in payload["branches"]}

	def test_a_sent_branch_does_not_change_the_other_offers(self):
		first = self._offers({})
		self.assertEqual(60, sum(first.values()))
		for sent in first:
			after = self._offers({(self.FACTORY, sent, "MANGO-M"): first[sent]})
			self.assertEqual({**first, sent: 0}, after)

	def test_sending_in_any_order_empties_the_factory(self):
		for order in itertools.permutations(b["warehouse"] for b in self.BRANCHES):
			pending = {}
			for warehouse in order:
				pending[(self.FACTORY, warehouse, "MANGO-M")] = self._offers(pending)[warehouse]
			self.assertEqual(60, sum(pending.values()), order)

	def test_owed_jars_are_offered_from_the_start(self):
		# Same sales rate, but Dokki owes 15 and Nasr City 9: Dokki gets 6 more.
		offers = self._offers({})
		self.assertEqual(6, offers["Dokki - J"] - offers["Nasr city - J"])


class TestCafeBufferIsHeldOnTheShelf(unittest.TestCase):
	ITEMS = [{"item_code": "MANGO-M", "item_name": "Mango Medium", "stock_uom": "Nos", "item_group": "Medium"}]
	BRANCHES = [
		{"warehouse": "Nasr city - J", "branch": "Nasr city"},
		{"warehouse": "Dokki - J", "branch": "Dokki"},
	]

	def _plan(self, rates, on_hand, factory):
		return plan.build_plan(
			generated_on="", company="J", source_warehouse="Finished Goods - J", cover_days=7,
			sales_days=28, items=self.ITEMS, branches=self.BRANCHES,
			source_available={"MANGO-M": factory}, on_hand=on_hand, sold={}, rates=rates,
		)

	def _send(self, payload):
		return {b["warehouse"]: sum(r["send_now"] for r in b["items"]) for b in payload["branches"]}

	def _rate(self, planning, buffer=0):
		return {"retail_rate": planning, "cafe_rate": 0.0, "cafe_buffer": buffer,
				"plain_rate": planning, "in_stock_days": 28, "planning_rate": planning}

	def test_the_buffer_is_taken_off_the_stock_the_levelling_sees(self):
		on_hand = {("Nasr city - J", "MANGO-M"): 10, ("Dokki - J", "MANGO-M"): 10}
		rates = {("Nasr city - J", "MANGO-M"): self._rate(2.0, 8), ("Dokki - J", "MANGO-M"): self._rate(2.0)}
		out = self._send(self._plan(rates, on_hand, 10))
		# Same stock and rate, but Nasr must keep 8 for a cafe: its levelling
		# stock is 2 against Dokki's 10, so it is raised first (8 jars to
		# even them, then one each).  Without the buffer it would be 5 / 5.
		self.assertEqual({"Dokki - J": 1, "Nasr city - J": 9}, out)

	def test_the_factory_is_still_emptied(self):
		on_hand = {("Nasr city - J", "MANGO-M"): 100, ("Dokki - J", "MANGO-M"): 100}
		rates = {("Nasr city - J", "MANGO-M"): self._rate(1.0, 30), ("Dokki - J", "MANGO-M"): self._rate(1.0)}
		payload = self._plan(rates, on_hand, 37)
		self.assertEqual(37, sum(self._send(payload).values()))
		self.assertEqual(0.0, payload["summary"]["left_in_factory"])

	def test_the_buffer_is_added_to_what_a_branch_needs(self):
		on_hand = {("Nasr city - J", "MANGO-M"): 0, ("Dokki - J", "MANGO-M"): 0}
		rates = {("Nasr city - J", "MANGO-M"): self._rate(2.0, 10), ("Dokki - J", "MANGO-M"): self._rate(2.0)}
		payload = self._plan(rates, on_hand, 0)
		rows = {b["warehouse"]: b["items"][0] for b in payload["branches"]}
		self.assertEqual(24, rows["Nasr city - J"]["suggested_qty"])  # 2*7 + 10
		self.assertEqual(14, rows["Dokki - J"]["suggested_qty"])

	def test_a_giver_never_gives_away_its_buffer(self):
		on_hand = {("Nasr city - J", "MANGO-M"): 30, ("Dokki - J", "MANGO-M"): 0}
		rates = {("Nasr city - J", "MANGO-M"): self._rate(1.0, 25), ("Dokki - J", "MANGO-M"): self._rate(1.0)}
		payload = self._plan(rates, on_hand, 0)
		given = sum(m["qty"] for m in payload["branch_moves"] if m["from_warehouse"] == "Nasr city - J")
		self.assertLessEqual(given, 5)


class TestTargetIsSevenDays(unittest.TestCase):
	def test_default_cover_and_window(self):
		from jarz_pos.api import replenishment as api

		self.assertEqual(7, api.DEFAULT_COVER_DAYS)
		self.assertEqual(28, api.DEFAULT_SALES_DAYS)

	def test_suggested_qty_follows_the_target(self):
		self.assertEqual(14, plan.suggested_qty(rate=2.0, cover_days=7, on_hand=0))
		self.assertEqual(0, plan.suggested_qty(rate=2.0, cover_days=7, on_hand=14))

	def test_receiver_guard_uses_the_row_target(self):
		# A shop on 8 days of cover is above the 7-day target: not topped up
		# from another shop.  One on 3 days is.
		def build(cover_days_stock):
			items = [{"item_code": "X-L", "item_name": "X", "stock_uom": "Nos", "item_group": "Large"}]
			branches = [{"warehouse": "A - J", "branch": "A"}, {"warehouse": "B - J", "branch": "B"}]
			return plan.build_plan(
				generated_on="", company="J", source_warehouse="F - J", cover_days=7, sales_days=10,
				items=items, branches=branches, source_available={"X-L": 0},
				on_hand={("A - J", "X-L"): 200, ("B - J", "X-L"): cover_days_stock * 2},
				sold={("A - J", "X-L"): 20, ("B - J", "X-L"): 20},
			)

		self.assertEqual([], build(8)["branch_moves"])
		self.assertTrue(build(3)["branch_moves"])
