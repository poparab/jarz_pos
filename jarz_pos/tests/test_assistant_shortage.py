"""Staff Assistant Version 6: fixing production shortages -- mocked, no site, no network.

The plan (make a base / add by stock count), the gates, the confirm order, the retry that never makes a base
twice, the draft's ``shortage_fix`` block and the failed request that carries a fresh plan.
"""

import datetime
import json
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from jarz_pos.tests import test_assistant as T

a = T.a
frappe = T.frappe
sh = a.shortage

MANAGER = ["JARZ Manager"]
OPERATOR = ["Production Operator"]
PROD_AT = datetime.datetime(2026, 12, 3, 12, 0, 0)
BASE_AT = "2026-12-03 11:50:00"


def short(code, missing, wh="Raw Material - J", uom="Kg", required=None):
	return {
		"item_code": code,
		"item_name": code.title(),
		"uom": uom,
		"source_warehouse": wh,
		"required_qty": required if required is not None else missing + 1,
		"available_qty": 1.0,
		"missing_qty": missing,
		"reason": "short",
	}


class World:
	"""The three in-process APIs the plan and the fix call, as fakes that remember what was posted."""

	def __init__(self, shortages, boms=None, phantom=(), raw=None):
		self.shortages = list(shortages)  # what the rollup reports until bases are made
		self.boms = boms if boms is not None else {"BLUE": ("BOM-BLUE", 1.4)}
		self.phantom = set(phantom)
		self.raw = raw or {}  # base item -> [rows the base itself is short of]
		self.calls = []
		self.made = False
		self.made_items = set()
		self.counted = False
		self.later = []  # stock counts "between the base and the batch" (_later_stock_counts)
		self.fg = {}  # item -> warehouse produce_now reports, when not the shortage warehouse
		self.lock = True  # GET_LOCK result
		self.fail_count_on = None  # nth fix_count call that raises after "posting" its first warehouse
		self.db = None
		self.residue = 0  # how many times a made base is still short afterwards
		self.receipts = {}  # item -> stock-in rows after the production moment

	def rollup(self, lines, company):
		top = {s["item_code"] for s in self.shortages}
		if self.made_items & top and not self.residue:
			return {"shortages": [s for s in self.shortages if s["item_code"] not in self.made_items or s["item_code"] in self.phantom]}
		if self.made_items & top and self.residue:
			self.residue -= 1
			left = [dict(s, missing_qty=0.002) if s["item_code"] in self.made_items else s for s in self.shortages]
			return {"shortages": left}
		return {"shortages": self.shortages}

	def count_plan(self, lines, scheduled_at=None, company=None, count_at=None):
		code = lines[0]["item_code"]
		return {"items": [dict(r) for r in self.raw.get(code, [])]}

	def fix_count(self, lines, scheduled_at=None, company=None, confirm_miscount=0, count_at=None):
		self.calls.append(("count", [ln["item_code"] for ln in lines], scheduled_at))
		if self.fail_count_on and len([c for c in self.calls if c[0] == "count"]) == self.fail_count_on:
			self.db.posted_before_failure = True
			raise RuntimeError("warehouse 2 failed")
		items = [r for ln in lines for r in self.raw.get(ln["item_code"], [])]
		if not items:
			items = [{"item_code": s["item_code"], "item_name": s["item_name"], "uom": s["uom"], "missing_qty": s["missing_qty"]} for s in self.shortages if s["item_code"] not in self.boms]
		self.counted = True
		return {"ok": True, "items": items, "stock_reconciliations": [f"MAT-RECO-{len(self.calls)}"]}

	def produce(self, lines, strict_basket=1):
		self.calls.append(("make", [(ln["item_code"], ln["item_qty"], ln["scheduled_at"]) for ln in lines]))
		self.made = True
		self.made_items |= {ln["item_code"] for ln in lines}
		wh = {s["item_code"]: s["source_warehouse"] for s in self.shortages}
		for rows in self.raw.values():
			for r in rows:
				wh.setdefault(r["item_code"], r.get("warehouse"))
		return {
			"results": [
				{
					"ok": True,
					"work_order": f"MFG-WO-{i}",
					"item_code": ln["item_code"],
					"fg_warehouse": self.fg.get(ln["item_code"], wh.get(ln["item_code"])),
				}
				for i, ln in enumerate(lines, 1)
			]
		}

	def sql(self, query, *args, **kwargs):
		if "Stock Ledger Entry" in query:  # the later-receipts lookup: {item_code: [row, ...]}
			return [dict(r) for r in self.receipts.get(args[0]["item"], [])]
		return [(1 if self.lock else 0,)]

	def patches(self, roles=MANAGER):
		planning = SimpleNamespace(
			_resolve_default_company=lambda: "Jarz",
			build_basket_rollup=self.rollup,
			resolve_phantom_boms=lambda names: {n for n in names if n in self.phantom},
		)
		production = SimpleNamespace(
			_shortage_count_plan=self.count_plan,
			fix_shortage_by_count=self.fix_count,
			_later_stock_counts=lambda pairs, after, until: list(self.later),
		)
		manufacturing = SimpleNamespace(_resolve_scheduled_datetime=lambda value: PROD_AT, produce_now=self.produce)

		def get_value(doctype, filters, fields=None, as_dict=False, **kw):
			row = self.boms.get(filters.get("item"))
			return (
				{"name": row[0], "quantity": row[1], "process_loss_percentage": row[2] if len(row) > 2 else 0}
				if row
				else None
			)

		self.db = db = SimpleNamespace(
			get_value=get_value,
			commit=mock.Mock(),
			savepoint=mock.Mock(),
			rollback=mock.Mock(),
			sql=mock.Mock(side_effect=self.sql),
			posted_before_failure=False,
		)
		return [
			mock.patch.object(sh, "_planning", return_value=planning),
			mock.patch.object(sh, "_production_api", return_value=production),
			mock.patch.object(sh, "_manufacturing_api", return_value=manufacturing),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_roles", return_value=roles, create=True),
		]

	def run(self, fn, roles=MANAGER):
		ps = self.patches(roles)
		for p in ps:
			p.start()
		try:
			return fn()
		finally:
			for p in reversed(ps):
				p.stop()


LINES = [{"item_code": "JAR", "bom_name": "BOM-JAR", "item_qty": 53}]
BLUE_RAW = {"BLUE": [{"item_code": "BERRY", "item_name": "Berry", "uom": "Kg", "warehouse": "Raw Material - J", "missing_qty": 0.4}]}


def blue_world(**kw):
	return World([short("BLUE", 2.7691), short("LABEL", 53, uom="Nos", wh="Consumables - J")], raw=BLUE_RAW, **kw)


class PlanTest(unittest.TestCase):
	def test_bases_are_made_everything_else_is_counted(self):
		w = blue_world()
		plan = w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		by = {i["item_code"]: i for i in plan["items"]}
		self.assertEqual((plan["production_at"], plan["base_at"]), ("2026-12-03 12:00:00", BASE_AT))
		blue, label = by["BLUE"], by["LABEL"]
		self.assertEqual((blue["method"], blue["allowed"], blue["bom_name"], blue["batch_qty"]), ("make", ["make", "count"], "BOM-BLUE", 1.4))
		self.assertEqual(blue["missing"], 2.77)  # rounded UP to the gram
		self.assertEqual((label["method"], label["allowed"], label["bom_name"]), ("count", ["count"], None))
		self.assertEqual([(r["item_code"], r["missing"], r["method"]) for r in blue["raw"]], [("BERRY", 0.4, "count")])
		self.assertEqual((plan["can_make"], plan["can_count"]), (True, True))

	def test_a_phantom_bom_is_not_made_in_house(self):
		w = World([short("MIX", 3)], boms={"MIX": ("BOM-MIX", 9.5)}, phantom={"BOM-MIX"})
		item = w.run(lambda: sh.shortage_plan(LINES, None, "u"))["items"][0]
		self.assertEqual((item["method"], item["allowed"], item["bom_name"]), ("count", ["count"], None))

	def test_an_operator_cannot_count_so_count_rows_are_blocked(self):
		w = blue_world()
		plan = w.run(lambda: sh.shortage_plan(LINES, None, "u"), roles=OPERATOR)
		by = {i["item_code"]: i for i in plan["items"]}
		self.assertEqual((plan["can_make"], plan["can_count"]), (True, False))
		self.assertEqual(by["LABEL"]["blocked"], "needs a manager")
		self.assertEqual(by["BLUE"]["raw"][0]["blocked"], "needs a manager")
		self.assertNotIn("blocked", by["BLUE"])

	def test_nothing_short_is_an_empty_plan_and_nothing_to_produce_is_too(self):
		w = World([])
		self.assertEqual(w.run(lambda: sh.shortage_plan(LINES, None, "u"))["items"], [])
		self.assertEqual(w.run(lambda: sh.shortage_plan([], None, "u"))["items"], [])

	def test_a_sub_plan_that_fails_leaves_the_base_without_raw_rows(self):
		w = blue_world()
		w.count_plan = mock.Mock(side_effect=RuntimeError("boom"))
		with mock.patch.object(frappe, "log_error", create=True):
			plan = w.run(lambda: sh.shortage_plan(LINES, None, "u"))
		self.assertEqual([i for i in plan["items"] if i["item_code"] == "BLUE"][0]["raw"], [])

	def test_choice_is_validated_against_allowed(self):
		item = {"item_code": "LABEL", "method": "count", "allowed": ["count"]}
		self.assertEqual(sh.method_of(item, {"LABEL": "make"}), "count")
		blue = {"item_code": "BLUE", "method": "make", "allowed": ["make", "count"]}
		self.assertEqual(sh.method_of(blue, {"BLUE": "count"}), "count")
		self.assertEqual(sh.method_of(blue, {"BLUE": "nonsense"}), "make")
		self.assertEqual(sh.method_of(blue, None), "make")


class FixesTest(unittest.TestCase):
	"""The v6 fixes before release: S1 loss + residue, C1 savepoint, W2 choices, W3 budget, W6 guards, I1 sub-bases."""

	def test_s1_the_work_order_quantity_covers_the_process_loss(self):
		w = World([short("BLUE", 2.769)], boms={"BLUE": ("BOM-BLUE", 1.4, 2.0)})
		item = w.run(lambda: sh.shortage_plan(LINES, None, "u"))["items"][0]
		self.assertEqual(item["missing"], 2.769)
		self.assertEqual(item["make_qty"], 2.826)  # 2.769 / 0.98 rounded up to the gram
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(w.calls[0][1], [("BLUE", 2.826, BASE_AT)])

	def test_s1_no_loss_means_no_extra(self):
		self.assertEqual(sh.make_qty(2.7691, {"process_loss_percentage": 0}), 2.77)
		self.assertEqual(sh.make_qty(2.0, None), 2.0)
		self.assertEqual(sh.make_qty(1.0, {"process_loss_percentage": 99}), 2.0)  # capped at 50 percent

	def test_s1_a_small_residue_is_made_again_inside_one_confirm(self):
		w = World([short("BLUE", 2.769)], boms={"BLUE": ("BOM-BLUE", 1.4, 2.0)})
		w.residue = 1  # the first pass leaves 0.002 short
		fixes = w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		makes = [c for c in w.calls if c[0] == "make"]
		self.assertEqual(len(makes), 2)
		self.assertEqual(makes[1][1][0][1], 0.003)  # 0.002 / 0.98 rounded up
		self.assertEqual(len(fixes["work_orders"]), 2)

	def test_s1_gives_up_after_three_passes(self):
		w = World([short("BLUE", 2.769)])
		w.residue = 9
		with self.assertRaises(RuntimeError) as cm:
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(len([c for c in w.calls if c[0] == "make"]), 3)
		self.assertTrue(cm.exception.shortage)

	def test_c1_a_failing_count_is_rolled_back_to_its_savepoint(self):
		w = blue_world()
		w.fail_count_on = 2  # step 3 (the jars' own count) fails after the base was made
		with self.assertRaises(RuntimeError):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		w.db.savepoint.assert_called()
		w.db.rollback.assert_called_once_with(save_point=sh._SAVEPOINT)

	def test_c1_the_first_count_is_guarded_too(self):
		w = blue_world()
		w.fail_count_on = 1  # step 1 (the base's raws) fails
		with self.assertRaises(RuntimeError):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		w.db.rollback.assert_called_once_with(save_point=sh._SAVEPOINT)
		self.assertEqual([c[0] for c in w.calls], ["count"])  # nothing was made after it

	def test_c1_a_good_count_is_not_rolled_back(self):
		w = blue_world()
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(w.db.savepoint.call_count, 2)
		w.db.rollback.assert_not_called()

	def test_w2_an_explicit_choice_the_item_does_not_allow_is_refused(self):
		w = blue_world()
		with self.assertRaises(a.DraftInvalid):
			w.run(lambda: sh.apply_fix(LINES, None, {"LABEL": "make"}, "u"))
		self.assertEqual(w.calls, [])

	def test_wd_a_raw_shared_by_a_base_and_the_jar_finishes_in_one_confirm(self):
		"""Making the base eats the shared raw: the jar-level shortage that appears is counted, not refused."""
		w = World([short("BLUE", 2.7691)])
		original = w.rollup

		def rollup(lines, company):
			res = original(lines, company)
			if w.made:  # sugar, used by the base and the jar, is now short at the jar level
				return {"shortages": res["shortages"] + [short("SUGAR", 5, uom="Kg")]}
			return res

		w.rollup = rollup
		w.fix_count_items = None
		fixes = w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual([c[0] for c in w.calls], ["make", "count"])
		self.assertEqual(w.calls[1][1], ["JAR"])
		self.assertEqual(len(fixes["work_orders"]), 1)

	def test_wd_the_new_count_item_still_needs_the_count_gate(self):
		w = World([short("BLUE", 2.7691)])
		original = w.rollup
		w.rollup = lambda lines, company: (
			{"shortages": original(lines, company)["shortages"] + [short("SUGAR", 5)]} if w.made else original(lines, company)
		)
		with self.assertRaises(a.DraftInvalid):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"), roles=OPERATOR)
		self.assertEqual([c[0] for c in w.calls], ["make"])

	def test_we_the_shortage_warehouse_is_passed_to_produce_now(self):
		w = World([short("BLUE", 2.7691)])
		seen = []
		orig = w.produce
		w.produce = lambda lines, strict_basket=1: seen.extend(lines) or orig(lines, strict_basket)
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(seen[0]["fg_warehouse"], "Raw Material - J")

	def test_i1_the_lock_is_held_for_the_whole_confirm_and_taken_once(self):
		w = World([short("BLUE", 2.7691)])

		def inside():
			with sh.fix_lock():
				return sh.apply_fix(LINES, None, {}, "u")

		w.run(inside)
		gets = [c for c in w.db.sql.call_args_list if "get_lock" in c.args[0]]
		rels = [c for c in w.db.sql.call_args_list if "release_lock" in c.args[0]]
		self.assertEqual((len(gets), len(rels)), (1, 1))

	def test_i2_a_residue_pass_counts_the_bases_raw_first(self):
		w = World([short("BLUE", 2.7691)], raw=BLUE_RAW)
		w.residue = 1
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual([c[0] for c in w.calls], ["count", "make", "count", "make"])

	def test_w3_the_confirm_plan_has_no_time_budget(self):
		w = blue_world()
		with mock.patch.object(sh, "PLAN_BUDGET_SECONDS", -1.0):
			draft = w.run(lambda: sh.shortage_plan(LINES, None, "u"))
			confirm = w.run(lambda: sh.shortage_plan(LINES, None, "u", budget=False))
		self.assertEqual([r for i in draft["items"] for r in i["raw"]], [])  # the draft skips the sub-plans
		self.assertEqual([r["item_code"] for i in confirm["items"] if i["item_code"] == "BLUE" for r in i["raw"]], ["BERRY"])
		w.calls.clear()
		with mock.patch.object(sh, "PLAN_BUDGET_SECONDS", -1.0):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual([c[0] for c in w.calls], ["count", "make", "count"])  # step 1 was not skipped

	def test_w6_a_base_made_into_another_warehouse_stops(self):
		w = World([short("BLUE", 2.7691)])
		w.fg = {"BLUE": "Somewhere Else - J"}
		with self.assertRaises(RuntimeError) as cm:
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertIn("not Raw Material - J", str(cm.exception))
		self.assertEqual([c[0] for c in w.calls], ["make"])

	def test_w6_a_later_stock_count_of_the_base_refuses_making_it(self):
		w = World([short("BLUE", 2.7691)])
		w.later = [{"item_code": "BLUE", "warehouse": "Raw Material - J", "voucher_no": "MAT-RECO-7", "posted_at": "2026-12-03 11:55:00"}]
		with self.assertRaises(a.DraftInvalid) as cm:
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertIn("MAT-RECO-7", str(cm.exception))
		self.assertEqual(w.calls, [])

	def test_w6_a_second_request_cannot_fix_at_the_same_time(self):
		w = World([short("BLUE", 2.7691)])
		w.lock = False
		with self.assertRaises(a.DraftInvalid):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(w.calls, [])

	def test_w6_the_lock_is_released_even_when_the_fix_fails(self):
		w = World([short("BLUE", 2.7691)])
		w.produce = lambda lines, strict_basket=1: {"results": [{"ok": False, "error": "boom"}]}
		with self.assertRaises(RuntimeError):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertIn("release_lock", w.db.sql.call_args.args[0])

	def test_w6_no_lock_service_means_no_lock_not_a_failure(self):
		w = World([short("BLUE", 2.7691)])
		ps = w.patches()
		for p in ps:
			p.start()
		try:
			w.db.sql = mock.Mock(side_effect=RuntimeError("no sql"))
			with mock.patch.object(frappe, "log_error", create=True):
				sh.apply_fix(LINES, None, {}, "u")
		finally:
			for p in reversed(ps):
				p.stop()
		self.assertEqual([c[0] for c in w.calls], ["make"])

	def test_i1_a_base_raw_that_is_itself_a_base_is_made_first(self):
		raw = {"BLUE": [{"item_code": "PUREE", "item_name": "Puree", "uom": "Kg", "warehouse": "Raw Material - J", "missing_qty": 0.6}]}
		w = World([short("BLUE", 2.7691)], boms={"BLUE": ("BOM-BLUE", 1.4), "PUREE": ("BOM-PUREE", 5.0)}, raw=raw)
		plan = w.run(lambda: sh.shortage_plan(LINES, None, "u"))
		sub = plan["items"][0]["raw"][0]
		self.assertEqual((sub["method"], sub["allowed"], sub["bom_name"]), ("make", ["make", "count"], "BOM-PUREE"))
		fixes = w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		kinds = [(c[0], c[1][0][0] if c[0] == "make" else c[1]) for c in w.calls]
		self.assertEqual(kinds[0], ("make", "PUREE"))
		self.assertLess([c[1] for c in w.calls if c[0] == "make"][0][0][2], BASE_AT)  # earlier than the bases
		self.assertEqual([x["item_code"] for x in fixes["work_orders"]], ["PUREE", "BLUE"])

	def test_the_recommended_method_is_count_when_the_user_cannot_make(self):
		w = World([short("BLUE", 2.7691)])
		roles = ["Stock Counter"]
		with mock.patch.object(sh, "gates", return_value=(False, True)):
			item = w.run(lambda: sh.shortage_plan(LINES, None, "u"), roles=roles)["items"][0]
		self.assertEqual(item["method"], "count")
		self.assertNotIn("blocked", item)

	def test_i2_log_error_that_raises_is_swallowed(self):
		with mock.patch.object(frappe, "log_error", side_effect=RuntimeError("v16"), create=True):
			sh._log_error("t", "m")


class ApplyTest(unittest.TestCase):
	def test_order_is_raws_then_bases_then_the_rest_by_count(self):
		w = blue_world()
		fixes = w.run(lambda: sh.apply_fix(LINES, "2026-12-03 12:00:00", {}, "u"))
		self.assertEqual([c[0] for c in w.calls], ["count", "make", "count"])
		self.assertEqual(w.calls[0][1:], (["BLUE"], BASE_AT))
		self.assertEqual(w.calls[1][1], [("BLUE", 2.77, BASE_AT)])
		self.assertEqual(w.calls[2][1:], (["JAR"], "2026-12-03 12:00:00"))
		self.assertEqual([x["work_order"] for x in fixes["work_orders"]], ["MFG-WO-1"])
		self.assertEqual(len(fixes["stock_reconciliations"]), 2)
		self.assertIn("اتعمل 2.77 كيلو Blue (MFG-WO-1)", sh.fix_message(fixes))
		self.assertIn("واتضاف بالجرد", sh.fix_message(fixes))

	def test_a_retry_after_the_bases_were_made_does_not_make_them_again(self):
		w = blue_world()
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		w.calls.clear()
		w.shortages = [s for s in w.shortages if s["item_code"] != "LABEL"]
		again = w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertEqual(w.calls, [])
		self.assertEqual(again["work_orders"], [])

	def test_a_base_chosen_by_count_is_counted_not_made(self):
		w = World([short("BLUE", 2.7691)], raw=BLUE_RAW)
		w.run(lambda: sh.apply_fix(LINES, None, {"BLUE": "count"}, "u"))
		self.assertEqual([c[0] for c in w.calls], ["count"])
		self.assertEqual(w.calls[0][1], ["JAR"])

	def test_an_operator_may_make_but_not_count(self):
		w = World([short("BLUE", 2.7691)])
		w.run(lambda: sh.apply_fix(LINES, None, {}, "u"), roles=OPERATOR)  # no raw short: only making
		self.assertEqual([c[0] for c in w.calls], ["make"])
		w = blue_world()
		with self.assertRaises(a.DraftInvalid):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"), roles=OPERATOR)
		self.assertEqual(w.calls, [])

	def test_nobody_without_a_production_role_can_make(self):
		w = World([short("BLUE", 2.7691)])
		with self.assertRaises(a.DraftInvalid):
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"), roles=["Sales User"])
		self.assertEqual(w.calls, [])

	def test_a_make_item_still_short_after_the_bases_stops_before_the_jars(self):
		w = World([short("BLUE", 2.7691)])
		w.rollup = lambda lines, company: {"shortages": w.shortages}  # still short after making
		with self.assertRaises(RuntimeError) as cm:
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertIn("Still short", str(cm.exception))
		self.assertTrue(cm.exception.shortage)  # S2: tagged, not string-matched
		self.assertEqual(cm.exception.fixes["work_orders"][0]["work_order"], "MFG-WO-1")
		self.assertEqual([c[0] for c in w.calls], ["make", "make", "make"])  # three passes, then it gives up

	def test_a_failed_base_stops_and_reports(self):
		w = World([short("BLUE", 2.7691)])
		w.produce = lambda lines, strict_basket=1: {"results": [{"ok": False, "error": "short on cream"}]}
		with self.assertRaises(RuntimeError) as cm:
			w.run(lambda: sh.apply_fix(LINES, None, {}, "u"))
		self.assertIn("short on cream", str(cm.exception))


def plan_for(**over):
	item = {
		"item_code": "BLUE", "item_name": "Blueberry mix", "uom": "Kg", "warehouse": "Raw Material - J",
		"required": 3.77, "available": 1.0, "missing": 2.77, "method": "make", "allowed": ["make", "count"],
		"bom_name": "BOM-BLUE", "batch_qty": 2.0, "raw": [],
	}
	item.update(over)
	return {"production_at": "2026-12-03 12:00:00", "base_at": BASE_AT, "items": [item], "can_count": True, "can_make": True}


class DraftTest(unittest.TestCase):
	def run_draft(self, plan, fix, planner=None):
		raw = T.prod_action(T.pline("BISC", qty=20, uom="كيلو"))
		raw["production"]["fix_shortages"] = fix
		planner = planner or (lambda lines, when: plan)
		return a.postprocess(raw, T.pctx(shortage_plan=planner))

	def test_no_request_means_the_switch_is_off_and_the_user_is_asked(self):
		out = self.run_draft(plan_for(), False)
		fix = out["draft"]["shortage_fix"]
		self.assertEqual((fix["enabled"], fix["items"][0]["item_code"]), (False, "BLUE"))
		self.assertEqual(out["ask_back"], "أظبط الناقص؟")
		self.assertIn("Blueberry mix", out["say"])
		self.assertTrue(any("short by 2.77 Kg - can be made" in w for w in out["warnings"]))
		self.assertTrue(any("confirming fails" in w for w in out["warnings"]))

	def test_asking_for_it_turns_the_switch_on_and_does_not_ask(self):
		out = self.run_draft(plan_for(method="count", allowed=["count"], bom_name=None), True)
		self.assertTrue(out["draft"]["shortage_fix"]["enabled"])
		self.assertIsNone(out["ask_back"])
		self.assertTrue(any("will be added by stock count" in w for w in out["warnings"]))
		self.assertFalse(any("confirming fails" in w for w in out["warnings"]))
		self.assertNotIn("أأكدها", out["say"] or "")

	def test_nothing_short_has_no_block(self):
		out = self.run_draft({"items": []}, False)
		self.assertNotIn("shortage_fix", out["draft"])

	def test_a_failing_plan_never_breaks_the_draft(self):
		def boom(lines, when):
			raise RuntimeError("db down")

		with mock.patch.object(a, "_log_lookup"):
			out = self.run_draft(None, True, planner=boom)
		self.assertNotIn("shortage_fix", out["draft"])
		self.assertEqual(out["draft"]["lines"][0]["qty"], 20.0)

	def test_the_planner_gets_only_lines_with_a_bom_and_a_quantity(self):
		seen = []
		self.run_draft(None, False, planner=lambda lines, when: seen.append(lines) or {"items": []})
		self.assertEqual(seen, [[{"item_code": "BISC", "bom_name": "BOM-BISC-004", "item_qty": 20.0}]])

	def test_the_flat_schema_carries_the_flag_without_a_union(self):
		header = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["header"]["properties"]
		self.assertEqual(header["fix_shortages"], {"type": "boolean"})
		self.assertNotIn("anyOf", str(a.ASSISTANT_SCHEMA))
		flat = {**T.blank_action("production"), "lines": [T.pline("BISC", qty=1)]}
		flat["header"]["fix_shortages"] = True
		self.assertTrue(a.unflatten(flat)["production"]["fix_shortages"])
		self.assertIn("fix_shortages", a.SYSTEM_PROMPT)
		self.assertLessEqual(len(header), 46)


class ConfirmTest(unittest.TestCase):
	run_confirm = T.ConfirmTest.run_confirm

	def draft(self, enabled=True, **extra):
		return {
			"posting_datetime": "2026-12-03 12:00:00",
			"shortage_fix": {"enabled": enabled, "choices": {"BLUE": "make"}, "items": [{"missing": 99999}]},
			"lines": [{"item_code": "JAR", "bom_name": "BOM-JAR", "qty": 53}],
			**extra,
		}

	def test_enabled_fix_runs_before_the_jars_and_is_recorded(self):
		doc = T.FakeDoc("production")
		order = []
		fixes = {"work_orders": [{"item_code": "BLUE", "item_name": "Blue", "qty": 2.77, "uom": "Kg", "work_order": "MFG-WO-9"}], "counted": [], "stock_reconciliations": ["MAT-RECO-1"]}
		produce = mock.Mock(side_effect=lambda **kw: order.append("jars") or {"results": [{"ok": True, "work_order": "WO-JAR"}]})
		with mock.patch.object(sh, "apply_fix", side_effect=lambda *x, **k: order.append("fix") or fixes) as fix:
			out, _l = self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): produce})
		self.assertEqual(order, ["fix", "jars"])
		args = fix.call_args.args
		self.assertEqual(args[0], [{"item_code": "JAR", "bom_name": "BOM-JAR", "item_qty": 53.0, "scheduled_at": "2026-12-03 12:00:00"}])
		self.assertEqual(args[2], {"BLUE": "make"})  # only the choice; the card's quantities are never read
		self.assertIn("MFG-WO-9", out["message"])
		final = json.loads(doc.final_json)
		self.assertEqual(final["_fixes"]["work_orders"][0]["work_order"], "MFG-WO-9")
		self.assertEqual(doc.status, "Confirmed")

	def test_disabled_fix_does_not_touch_the_stock_side(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-JAR"}]})
		with mock.patch.object(sh, "apply_fix") as fix:
			self.run_confirm(doc, self.draft(enabled=False), {("manufacturing", "produce_now"): produce})
		fix.assert_not_called()

	def test_a_refused_fix_posts_nothing_and_keeps_the_draft(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock()
		with mock.patch.object(sh, "apply_fix", side_effect=a.DraftInvalid("needs a manager")), self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): produce})
		produce.assert_not_called()
		self.assertEqual(doc.status, "Draft")

	def test_a_partial_fix_is_recorded_when_a_later_step_fails(self):
		doc = T.FakeDoc("production")
		err = RuntimeError("Making the missing bases failed: short on cream")
		err.fixes = {"work_orders": [{"item_code": "BLUE", "item_name": "Blue", "qty": 2.77, "uom": "Kg", "work_order": "MFG-WO-9"}], "counted": [], "stock_reconciliations": []}
		with mock.patch.object(sh, "apply_fix", side_effect=err), self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): mock.Mock()})
		self.assertEqual(doc.status, "Failed")
		self.assertEqual(json.loads(doc.final_json)["_fixes"]["work_orders"][0]["work_order"], "MFG-WO-9")

	def test_a_shortage_failure_carries_a_fresh_switched_off_plan(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock(return_value={"results": [{"ok": False, "error": "Combined material shortage across the batch: Blueberry mix is short by 1.250 Kg"}]})
		fresh = plan_for(missing=1.25)
		with mock.patch.object(sh, "shortage_plan", return_value=fresh), self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(enabled=False), {("manufacturing", "produce_now"): produce})
		self.assertEqual(doc.status, "Failed")
		stored = json.loads(doc.final_json)["shortage_fix"]
		self.assertEqual((stored["enabled"], stored["items"][0]["missing"]), (False, 1.25))
		view = a.request_view(types.SimpleNamespace(
			name=doc.name, kind="production", status="Failed", transcript=None, answer=None, view_json=None,
			draft_json=json.dumps({"lines": []}), final_json=doc.final_json, batch=None, error=doc.error,
		))
		self.assertEqual(view["shortage_fix"]["items"][0]["item_code"], "BLUE")
		self.assertEqual(view["draft"]["shortage_fix"]["enabled"], False)

	def test_a_failure_that_is_not_a_shortage_gets_no_plan(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock(return_value={"results": [{"ok": False, "error": "Item is disabled"}]})
		with mock.patch.object(sh, "shortage_plan") as plan, self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(enabled=False), {("manufacturing", "produce_now"): produce})
		plan.assert_not_called()

	def test_the_request_after_a_retry_keeps_the_earlier_fixes(self):
		doc = T.FakeDoc("production", status="Failed")
		doc.final_json = json.dumps({"_fixes": {"work_orders": [{"item_code": "BLUE", "item_name": "Blue", "qty": 1.0, "uom": "Kg", "work_order": "MFG-WO-1"}], "counted": [], "stock_reconciliations": []}})
		produce = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-JAR"}]})
		more = {"work_orders": [], "counted": [], "stock_reconciliations": []}
		with mock.patch.object(sh, "apply_fix", return_value=more):
			out, _l = self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): produce})
		self.assertIn("MFG-WO-1", out["message"])


	def test_s2_a_tagged_failure_gets_a_fresh_plan_and_never_keeps_the_clients_block(self):
		doc = T.FakeDoc("production")
		err = RuntimeError("Still short after making the bases (BLUE); nothing more was posted")
		err.shortage = True
		err.fixes = {"work_orders": [], "counted": [], "stock_reconciliations": []}
		message = "Still short"  # no word "shortage" in it: only the tag identifies it
		self.assertNotIn("shortage", str(err).lower())
		with mock.patch.object(sh, "apply_fix", side_effect=err), mock.patch.object(
			sh, "shortage_plan", return_value=plan_for(missing=0.5)
		), self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): mock.Mock()})
		stored = json.loads(doc.final_json)["shortage_fix"]
		self.assertEqual((stored["enabled"], stored["items"][0]["missing"]), (False, 0.5))
		self.assertNotIn("choices", stored)  # the client's block (choices, 99999) is gone
		self.assertTrue(message)

	def test_w5_a_failure_with_no_fresh_plan_stores_no_client_block(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock(return_value={"results": [{"ok": False, "error": "Item is disabled"}]})
		with self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(enabled=False), {("manufacturing", "produce_now"): produce})
		self.assertNotIn("shortage_fix", json.loads(doc.final_json))

	def test_w1_the_fixes_survive_a_later_refusal(self):
		doc = T.FakeDoc("production", status="Failed")
		fixes = {"work_orders": [{"item_code": "BLUE", "item_name": "Blue", "qty": 1.0, "uom": "Kg", "work_order": "MFG-WO-1"}], "counted": [], "stock_reconciliations": []}
		doc.final_json = json.dumps({"_fixes": fixes})  # bases made earlier, no jar made yet
		with mock.patch.object(sh, "apply_fix", side_effect=a.DraftInvalid("needs a manager")), self.assertRaises(T.Thrown):
			self.run_confirm(doc, self.draft(), {("manufacturing", "produce_now"): mock.Mock()})
		self.assertEqual(json.loads(doc.final_json)["_fixes"]["work_orders"][0]["work_order"], "MFG-WO-1")

	def test_s3c_the_idempotent_reconfirm_returns_the_stored_message_and_result(self):
		doc = T.FakeDoc("production")
		produce = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-JAR"}]})
		first, _l = self.run_confirm(doc, self.draft(enabled=False), {("manufacturing", "produce_now"): produce})
		again = a._stored_result(doc)
		self.assertEqual((again["message"], again["result"]), (first["message"], first["result"]))
		self.assertTrue(again["already_confirmed"])
		view = a.request_view(types.SimpleNamespace(
			name=doc.name, kind="production", status="Confirmed", transcript=None, answer=None, view_json=None,
			draft_json="{}", final_json=doc.final_json, batch=None, error=None, result_doctype="Work Order", result_name="WO-JAR",
		))
		self.assertNotIn("_result", view["draft"] or {})

	def test_s3a_with_the_fix_on_info_warnings_do_not_make_the_say_a_warning(self):
		raw = T.prod_action(T.pline("BISC", qty=20, uom="كيلو"))
		raw["production"]["fix_shortages"] = True
		on = a.postprocess(raw, T.pctx(shortage_plan=lambda lines, when: plan_for()))
		self.assertNotIn("تراجعها", on["say"] or "")
		self.assertTrue(any("will be made" in w for w in on["warnings"]))


class LaterReceiptTest(unittest.TestCase):
	"""Stock that came in AFTER the production moment is not a miscount: never counted in on top of it."""

	EGGS_PINV = {
		"voucher_type": "Purchase Invoice",
		"voucher_no": "ACC-PINV-2026-00099",
		"at": datetime.datetime(2026, 12, 3, 14, 44),
		"actual_qty": 300.0,
	}

	def world(self, receipts, missing=50):
		w = World([short("EGG", missing, uom="Nos", wh="Raw Material - J")])
		w.receipts = {"EGG": receipts}
		return w

	def test_a_later_receipt_that_covers_the_gap_makes_the_item_non_countable(self):
		w = self.world([self.EGGS_PINV])
		plan = w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		item = plan["items"][0]
		self.assertEqual(item["later_receipt"]["voucher_no"], "ACC-PINV-2026-00099")
		self.assertEqual((item["later_receipt"]["at"], item["later_receipt"]["qty"]), ("2026-12-03 14:44:00", 300.0))
		self.assertEqual(item["allowed"], [])
		self.assertEqual(plan["suggested_at"], "2026-12-03 14:49:00")  # the receipt + 5 minutes
		self.assertEqual(sh.draft_block(plan, True)["suggested_at"], "2026-12-03 14:49:00")

	def test_a_receipt_that_does_not_cover_the_gap_changes_nothing(self):
		w = self.world([{**self.EGGS_PINV, "actual_qty": 10.0}])
		plan = w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		self.assertNotIn("later_receipt", plan["items"][0])
		self.assertEqual(plan["items"][0]["allowed"], ["count"])
		self.assertNotIn("suggested_at", plan)

	def test_two_receipts_together_cover_and_the_suggestion_is_after_the_last_one_needed(self):
		first = {**self.EGGS_PINV, "voucher_no": "PR-1", "voucher_type": "Purchase Receipt", "actual_qty": 30.0}
		second = {**self.EGGS_PINV, "voucher_no": "ACC-PINV-2", "at": datetime.datetime(2026, 12, 3, 15, 45), "actual_qty": 30.0}
		plan = self.world([first, second]).run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		item = plan["items"][0]
		self.assertEqual((item["later_receipt"]["voucher_no"], item["later_receipt"]["covered"]), ("ACC-PINV-2", 60.0))
		self.assertEqual(plan["suggested_at"], "2026-12-03 15:50:00")

	def test_apply_fix_refuses_before_posting_anything(self):
		w = self.world([self.EGGS_PINV])
		with self.assertRaises(a.DraftInvalid) as cm:
			w.run(lambda: sh.apply_fix(LINES, "2026-12-03 12:00:00", {}, "u"))
		message = str(cm.exception)
		self.assertIn("Egg", message)
		self.assertIn("ACC-PINV-2026-00099", message)
		self.assertIn("2026-12-03 14:44:00", message)
		self.assertEqual(w.calls, [])  # no count, no make

	def test_a_made_base_is_unaffected(self):
		w = World([short("BLUE", 2.7691)], raw=BLUE_RAW)
		w.receipts = {"BLUE": [{**self.EGGS_PINV, "actual_qty": 99.0}]}
		plan = w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		item = plan["items"][0]
		self.assertEqual((item["method"], item["allowed"]), ("make", ["make", "count"]))
		self.assertNotIn("later_receipt", item)

	def test_a_returned_and_re_entered_bill_counts_once(self):
		got = [
			{"voucher_no": "PINV-15", "at": "2026-12-05 15:45:18", "qty": 14.4},
			{"voucher_no": "PINV-16", "at": "2026-12-05 15:48:28", "qty": -14.4},
			{"voucher_no": "PINV-17", "at": "2026-12-05 15:59:37", "qty": 14.4},
		]
		self.assertIsNone(sh.covering_receipt(20.0, got))
		cover = sh.covering_receipt(10.0, got)
		self.assertEqual((cover["voucher_no"], cover["covered"]), ("PINV-17", 14.4))  # PINV-15 was returned
		self.assertEqual(sh.covering_receipt(14.4, got)["voucher_no"], "PINV-17")

	def test_the_receipt_lookup_asks_for_stock_in_after_the_moment(self):
		w = self.world([])
		w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		call = [c for c in w.db.sql.call_args_list if "Stock Ledger Entry" in c.args[0]][0]
		query, params = call.args[0], call.args[1]
		self.assertIn("actual_qty != 0", query)  # a purchase return takes its stock back
		self.assertIn("is_cancelled = 0", query)
		self.assertIn("Material Receipt", query)
		self.assertEqual(set(params["types"]), {"Purchase Receipt", "Purchase Invoice", "Stock Entry"})
		self.assertEqual((params["item"], params["wh"], params["after"]), ("EGG", "Raw Material - J", "2026-12-03 12:00:00"))

	def test_the_draft_names_the_receipt_and_the_better_time_and_offers_no_count(self):
		w = self.world([self.EGGS_PINV])
		plan = w.run(lambda: sh.shortage_plan(LINES, "2026-12-03 12:00:00", "u"))
		raw = T.prod_action(T.pline("BISC", qty=20, uom="كيلو"))
		raw["production"]["fix_shortages"] = True
		out = a.postprocess(raw, T.pctx(shortage_plan=lambda lines, when: plan))
		text = " | ".join(out["warnings"])
		self.assertIn("Egg: short at 12:00, but 300 Nos came in at 14:44 on 3 Dec (ACC-PINV-2026-00099)", text)
		self.assertIn("set the real time", text)
		self.assertIn("would not be short of the materials above from 14:49 on 3 Dec", text)
		self.assertFalse(any("stock count" in x for x in out["warnings"]))
		self.assertNotIn("أظبط الناقص", out["say"] or "")


class MessageTest(unittest.TestCase):
	def test_message_names_what_was_made_and_counted(self):
		fixes = {
			"work_orders": [{"item_code": "BLUE", "item_name": "Blueberry mix", "qty": 2.77, "uom": "Kg", "work_order": "MFG-WO-1"}],
			"counted": [{"item_code": "LBL", "item_name": "Label", "qty": 53, "uom": "Nos"}],
			"stock_reconciliations": ["MAT-RECO-1"],
		}
		self.assertEqual(sh.fix_message(fixes), "اتعمل 2.77 كيلو Blueberry mix (MFG-WO-1)، واتضاف بالجرد: 53 حبة Label")
		self.assertEqual(sh.fix_message({}), "")


if __name__ == "__main__":  # pragma: no cover
	unittest.main()
