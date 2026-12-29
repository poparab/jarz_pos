"""Tests for the Tiramisu Bowl seeder (``setup/bowl_setup``), the Bowl B2B guard,
its B2B price, and its exclusion from the Bases screen.

Mock-level, like ``test_small_jar_setup``: the module's ``frappe`` is replaced, so
nothing here touches a site.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from jarz_pos.services import invoice_creation as ic
from jarz_pos.setup import b2b_pricing as bp
from jarz_pos.setup import bowl_setup as bs

_MATERIALS = ("Savoiardi", "Coffee beans", "powder sugar", "Cheesecake Mix", "coco powder")


class _Site:
	"""In-memory stand-in for what the seeder reads and writes."""

	def __init__(self, *, groups=("Finished Goods", "Packaging"), items=_MATERIALS, profiles=("P1", "P2")):
		self.groups = set(groups)
		self.items = set(items) | {"Tiramisu Medium", "Glass Jar"}
		self.boms = set()
		self.profiles = {p: SimpleNamespace(item_groups=[], save=MagicMock(), name=p) for p in profiles}
		for p in self.profiles.values():
			p.get = lambda key, default=None, p=p: p.item_groups
			p.append = lambda key, row, p=p: p.item_groups.append(SimpleNamespace(**row))
		self.inserted = []
		self.submitted = []

	def exists(self, doctype, name=None):
		if doctype == "Item Group":
			return name in self.groups
		if doctype == "Item":
			return name in self.items
		if doctype == "BOM":
			return bool(self.boms)
		if doctype == "POS Item Group":
			return any(
				r.item_group == "Bowl" for p in self.profiles.values() for r in p.item_groups
			)
		return False

	def get_value(self, doctype, name=None, fieldname=None, as_dict=False, **kw):
		if doctype == "Item" and fieldname == "default_bom":
			return "BOM-X" if name in ("Cheesecake Mix", "Tiramisu Medium") else None
		if doctype == "Item" and as_dict:
			return {"shelf_life_in_days": 7, "allow_negative_stock": 1, "grant_commission": 0}
		if doctype == "Item" and fieldname == "item_group":
			return "Packaging"
		if doctype == "Item Default":
			return "Stores - J"
		return None

	def get_doc(self, payload, name=None):
		if isinstance(payload, str):
			if payload == "POS Profile":
				return self.profiles[name]
			return SimpleNamespace(
				company="Jarz",
				currency="EGP",
				rm_cost_as_per="Valuation Rate",
				buying_price_list=None,
				set_rate_of_sub_assembly_item_based_on_bom=1,
			)
		doc = MagicMock()
		doc.name = "BOM-Tiramisu Bowl-001"
		payload = dict(payload)

		def insert(**kw):
			self.inserted.append(payload)
			if payload["doctype"] == "Item Group":
				self.groups.add(payload["item_group_name"])
			if payload["doctype"] == "Item":
				self.items.add(payload["item_code"])
			if payload["doctype"] == "BOM":
				self.boms.add(doc.name)

		doc.insert.side_effect = insert
		doc.submit.side_effect = lambda: self.submitted.append(payload)
		return doc


def _run(site):
	fake = MagicMock()
	fake.db.exists.side_effect = site.exists
	fake.db.get_value.side_effect = site.get_value
	fake.get_doc.side_effect = site.get_doc
	fake.get_all.side_effect = lambda doctype, **kw: list(site.profiles) if doctype == "POS Profile" else []
	fake.defaults.get_global_default.return_value = "Jarz"
	with patch.object(bs, "frappe", fake):
		return bs.ensure_bowl_setup(), fake


def _of(site, doctype):
	return [p for p in site.inserted if p["doctype"] == doctype]


class TestEnsureBowlSetup(unittest.TestCase):
	def test_creates_group_container_item_bom_and_wires_every_profile(self):
		site = _Site()
		log, _ = _run(site)

		group = _of(site, "Item Group")[0]
		self.assertEqual(group["item_group_name"], "Bowl")
		self.assertEqual(group["parent_item_group"], "Finished Goods")
		self.assertEqual(group["is_group"], 0)

		items = {p["item_code"]: p for p in _of(site, "Item")}
		self.assertEqual(set(items), {"Tiramisu Bowl Container", "Tiramisu Bowl", "30*30 carton"})
		self.assertEqual(items["30*30 carton"]["item_group"], "Packaging")
		self.assertEqual(items["Tiramisu Bowl Container"]["valuation_rate"], 50.0)
		self.assertEqual(items["Tiramisu Bowl Container"]["item_group"], "Packaging")
		bowl = items["Tiramisu Bowl"]
		self.assertEqual(bowl["item_group"], "Bowl")
		self.assertEqual(bowl["default_material_request_type"], "Manufacture")
		self.assertEqual(bowl["shelf_life_in_days"], 7)
		self.assertEqual(bowl["is_purchase_item"], 0)
		self.assertEqual(bowl["is_sales_item"], 1)

		self.assertEqual(len(site.submitted), 1)
		for profile in site.profiles.values():
			self.assertEqual([r.item_group for r in profile.item_groups], ["Bowl"])
			profile.save.assert_called_once()
		self.assertEqual(log["failed"], [])

	def test_second_run_creates_nothing(self):
		site = _Site()
		_run(site)
		before = len(site.inserted)
		for profile in site.profiles.values():
			profile.save.reset_mock()
		log, _ = _run(site)

		self.assertEqual(len(site.inserted), before)
		self.assertEqual(log["created"], [])
		for profile in site.profiles.values():
			profile.save.assert_not_called()

	def test_profiles_are_not_rewired_when_one_already_carries_bowl(self):
		# A manager took Bowl off P2: the next migrate must not put it back.
		site = _Site(groups=("Finished Goods", "Packaging", "Bowl"))
		site.profiles["P1"].item_groups.append(SimpleNamespace(item_group="Bowl"))
		_run(site)
		self.assertEqual(site.profiles["P2"].item_groups, [])
		for profile in site.profiles.values():
			profile.save.assert_not_called()

	def test_profiles_wired_on_retry_when_creating_run_never_wired(self):
		# The group exists but no profile has Bowl (the creating run failed early).
		site = _Site(groups=("Finished Goods", "Packaging", "Bowl"))
		_run(site)
		for profile in site.profiles.values():
			self.assertEqual([r.item_group for r in profile.item_groups], ["Bowl"])

	def test_one_profile_failing_does_not_stop_the_others(self):
		site = _Site(profiles=("P1", "P2"))
		site.profiles["P1"].save.side_effect = RuntimeError("locked")
		log, _ = _run(site)
		self.assertEqual([r.item_group for r in site.profiles["P2"].item_groups], ["Bowl"])
		site.profiles["P2"].save.assert_called_once()
		self.assertTrue(any("P1" in f for f in log["failed"]))

	def test_bom_skipped_when_a_material_is_missing(self):
		site = _Site(items=("Savoiardi", "Coffee beans"))
		log, _ = _run(site)

		self.assertEqual(site.submitted, [])
		self.assertEqual(_of(site, "BOM"), [])
		self.assertTrue(any("coco powder" in s for s in log["skipped"]))
		# The item itself is still created.
		self.assertIn("Tiramisu Bowl", {p["item_code"] for p in _of(site, "Item")})

	def test_bom_lines_and_quantities(self):
		site = _Site()
		_run(site)
		bom = site.submitted[0]
		self.assertEqual(bom["item"], "Tiramisu Bowl")
		self.assertEqual((bom["quantity"], bom["is_active"], bom["is_default"]), (1, 1, 1))
		self.assertEqual(bom["rm_cost_as_per"], "Valuation Rate")
		lines = {r["item_code"]: r for r in bom["items"]}
		self.assertEqual(
			{k: (v["qty"], v["uom"]) for k, v in lines.items()},
			{
				"Savoiardi": (0.48, "Kg"),
				"Coffee beans": (0.139519, "Kg"),
				"powder sugar": (0.083719, "Kg"),
				"Cheesecake Mix": (1.0982, "Kg"),
				"coco powder": (0.01, "Kg"),
				"Tiramisu Bowl Container": (1, "Nos"),
			},
		)
		self.assertEqual(lines["Savoiardi"]["do_not_explode"], 1)
		self.assertEqual(lines["Cheesecake Mix"]["bom_no"], "BOM-X")
		self.assertEqual(lines["Coffee beans"]["bom_no"], "")

	def test_derivation_matches_the_recipe(self):
		factor = (17 * 0.75 + 20 * 2.85) / 3.6
		self.assertAlmostEqual(factor, 19.375, places=6)
		self.assertAlmostEqual(7.201 * factor / 1000, bs.COFFEE_QTY, places=6)
		self.assertAlmostEqual(4.321 * factor / 1000, bs.SUGAR_QTY, places=6)
		self.assertAlmostEqual(17 * 64.6 / 1000, bs.MIX_QTY, places=6)

	def test_a_failure_does_not_raise(self):
		fake = MagicMock()
		fake.db.exists.side_effect = RuntimeError("db down")
		with patch.object(bs, "frappe", fake):
			log = bs.ensure_bowl_setup()
		self.assertTrue(log["failed"])


class _Thrown(Exception):
	pass


def _throwing(message, *args, **kwargs):
	raise _Thrown(message)


class TestBowlPriceListOnlyGuard(unittest.TestCase):
	def test_the_group_is_price_list_only(self):
		self.assertIn("Bowl", ic.PRICE_LIST_ONLY_ITEM_GROUPS)
		self.assertIn("Small", ic.PRICE_LIST_ONLY_ITEM_GROUPS)
		self.assertIn("Hot Chocolate", ic.PRICE_LIST_ONLY_ITEM_GROUPS)

	def test_bowl_on_a_standard_order_is_refused(self):
		with patch("jarz_pos.services.invoice_creation.frappe") as mf:
			mf.db.exists.return_value = True
			mf.db.get_value.return_value = None
			mf.get_doc.return_value = MagicMock(item_name="Tiramisu Bowl", stock_uom="Nos", item_group="Bowl")
			mf.throw.side_effect = _throwing
			with self.assertRaises(_Thrown) as caught:
				ic._process_regular_item(
					{"item_code": "Tiramisu Bowl", "qty": 1, "rate": 0},
					MagicMock(),
					price_list="Standard Selling",
				)
		self.assertIn("Tiramisu Bowl", str(caught.exception))
		self.assertIn("B2B", str(caught.exception))


class TestBowlB2BPrice(unittest.TestCase):
	def test_bowl_gets_category_rate_and_item_price_at_750(self):
		from jarz_pos.tests.test_b2b_pricing import _inserted_category_rates, _inserted_item_prices, _run, _Site

		site = _Site(item_groups=("Bowl",), items={"Bowl": ["Tiramisu Bowl"]})
		log = _run(site)
		self.assertEqual(_inserted_category_rates(site), {"Bowl": 750.0})
		self.assertEqual(_inserted_item_prices(site), {"Tiramisu Bowl": 750.0})
		self.assertEqual(log["summary"]["bowl_items"], 1)
		self.assertEqual(bp.BOWL_RATE, 750.0)


class TestBowlIsNotABase(unittest.TestCase):
	def test_base_rows_exclude_bowls(self):
		from jarz_pos.api import subassembly
		from jarz_pos.tests.test_api_subassembly import _base

		producible = [
			_base("Butter Biscuit"),
			_base("Tiramisu Bowl", item_group="Bowl"),
		]
		with (
			patch("jarz_pos.api.subassembly.planning._resolve_producible_rows", return_value=producible),
			patch("jarz_pos.api.subassembly.planning.exclude_phantom_rows", side_effect=lambda rows: rows),
		):
			rows = subassembly._resolve_base_rows("Jarz Co", None)
		self.assertEqual(["Butter Biscuit"], [r["item_code"] for r in rows])

	def test_daily_plan_groups_are_untouched(self):
		from jarz_pos.api.daily_plan import FINISHED_GOODS_GROUPS

		self.assertNotIn("Bowl", FINISHED_GOODS_GROUPS)

	def test_plan_template_lists_the_bowl_but_not_a_base(self):
		from jarz_pos.api import daily_plan

		def row(code, group):
			return {"item_code": code, "item_group": group, "default_bom": f"BOM-{code}", "mix_qty_per_unit": 1.0982}

		with (
			patch.object(daily_plan, "_ensure_view_access"),
			patch.object(daily_plan, "_resolve_company", return_value="JARZ"),
			patch.object(daily_plan, "_find_open_plan", return_value=None),
			patch.object(daily_plan._factory_desk, "annotate_b2b_demand"),
			patch.object(daily_plan.planning, "_resolve_mix_item", return_value="Cheesecake Mix"),
			patch.object(daily_plan.planning, "_resolve_mix_batch_qty", return_value=(9.52, "Kg", "BOM-MIX")),
			patch.object(daily_plan.planning, "_resolve_run_quality", return_value={}),
			patch.object(
				daily_plan.planning,
				"_resolve_planable_rows",
				return_value=[
					row("Tiramisu Bowl", "Bowl"),
					row("Tiramisu Medium", "Medium"),
					row("Hot Chocolate Classic", "Hot Chocolate"),
					row("Butter Biscuit", "Sub Assemblies"),
				],
			),
		):
			out = daily_plan.get_plan_template(plan_date="2026-12-23")
		self.assertEqual(
			["Tiramisu Bowl", "Tiramisu Medium", "Hot Chocolate Classic"], [i["item_code"] for i in out["items"]]
		)
		self.assertTrue(out["items"][0]["uses_mix"])

	def test_bowls_stay_out_of_the_jar_totals(self):
		from jarz_pos.doctype.jarz_production_plan.jarz_production_plan import JarzProductionPlan

		plan = SimpleNamespace(
			lines=[
				SimpleNamespace(item_code="Tiramisu Bowl", item_group="Bowl", planned_qty=3, actual_qty=2),
				SimpleNamespace(item_code="Hot Chocolate Classic", item_group="Hot Chocolate", planned_qty=30, actual_qty=30),
				SimpleNamespace(item_code="Tiramisu Medium", item_group="Medium", planned_qty=50, actual_qty=40),
				SimpleNamespace(item_code="Pistachio Medium", item_group="Medium", planned_qty=10, actual_qty=None),
			],
			actual_batches_run=2,
			planned_batches=2,
			status="Closed",
		)
		JarzProductionPlan._compute_actuals(plan)
		self.assertEqual((60, 40, 20.0), (plan.total_planned_units, plan.total_actual_units, plan.realised_units_per_batch))
		self.assertEqual(-1, plan.lines[0].variance_qty)


class TestBowlAnalytics(unittest.TestCase):
	def test_a_bowl_line_is_typed_bowl_not_bundle(self):
		from jarz_pos.tests.test_api_product_analytics import TestProductAnalytics, _product, _territory

		result, _ = TestProductAnalytics("test_small_lines_are_counted_under_their_own_type")._run(
			[_product("Tiramisu Bowl", "Bowl", 2, 1500.0)], [_territory(2, 1500.0, 0.0)]
		)
		products = {p["item_code"]: p for p in result["top_products"]}
		self.assertEqual("Bowl", products["Tiramisu Bowl"]["type"])
		by_type = {t["type"]: t for t in result["by_product_type"]}
		self.assertEqual(2, by_type["Bowl"]["units"])
		self.assertEqual(1500.0, by_type["Bowl"]["revenue"])

	def test_no_bowl_row_when_none_sold(self):
		from jarz_pos.tests.test_api_product_analytics import TestProductAnalytics, _product, _territory

		result, _ = TestProductAnalytics("test_small_lines_are_counted_under_their_own_type")._run(
			[_product("Molten Small", "Small", 1, 30.0)], [_territory(1, 30.0, 0.0)]
		)
		self.assertEqual(
			["Bundle", "Small", "Medium", "Large"], [t["type"] for t in result["by_product_type"]]
		)


if __name__ == "__main__":
	unittest.main()
