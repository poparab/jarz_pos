"""Jarz Staff Assistant "Ask Anything" -- mocked, no network, no site data.

Pins: the safe calculator (exact, rejects names / attributes / huge powers), every tool's gate,
recipe explosion through sub-assembly BOMs with UOM conversion, the scripted tool loop (limits,
parameters, tool_choice auto, never a write), result size caps and the briefing sections per role.
"""

import json
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import frappe

from jarz_pos.services import assistant_ask as ask

MANAGER = {"JARZ Manager", "System Manager"}
LINE = {"JARZ line manager"}
PURCHASER = {"Purchase Manager"}
FLOOR = {"Production Operator"}
NOBODY = {"Employee"}
POS_USER = {"POS User"}


def setUpModule():
	# The stock gate asks the session for the user's POS profiles; tests that need one patch it themselves.
	global _PROFILE_PATCH
	_PROFILE_PATCH = mock.patch.object(ask, "_profile_names", return_value=[])
	_PROFILE_PATCH.start()


def tearDownModule():
	_PROFILE_PATCH.stop()


def access(roles, *, profiles=None, sides=None, profile_names=None):
	"""An Access whose role set, profiles and handover sides are fixed (no database)."""
	a = ask.Access("someone@example.com", roles=set(roles))
	a.profiles = lambda: dict(profiles or {})
	a.side_warehouses = lambda: list(sides or [])
	a._profile_names = profile_names or []
	return a


def tool_use(name, args, tid="t1"):
	return SimpleNamespace(type="tool_use", id=tid, name=name, input=args)


def text_block(text):
	return SimpleNamespace(type="text", text=text)


def response(blocks, in_tokens=100, out_tokens=20):
	return SimpleNamespace(
		content=blocks,
		usage=SimpleNamespace(input_tokens=in_tokens, output_tokens=out_tokens),
		stop_reason="tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn",
	)


FINAL = json.dumps({"answer": "الإجابة 13 جار", "say": "13 جار", "rows": [{"label": "جارات", "value": "13"}]}, ensure_ascii=False)


def fake_anthropic(client):
	"""The SDK may not be installed where tests run: register a stand-in module for ``import anthropic``."""
	return mock.patch.dict(sys.modules, {"anthropic": SimpleNamespace(Anthropic=lambda **kwargs: client)})


class FakeClient:
	"""Plays a list of responses and records every create() call."""

	def __init__(self, script):
		self.script = list(script)
		self.calls = []
		self.messages = SimpleNamespace(create=self.create)

	def create(self, **kwargs):
		self.calls.append(json.loads(json.dumps(kwargs, default=str)))
		self.calls[-1]["_messages_len"] = len(kwargs["messages"])
		item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
		return item

	def with_options(self, **kwargs):
		return self


class CalculateTests(unittest.TestCase):
	def test_exact_arithmetic(self):
		self.assertEqual(ask.calculate("15 * 0.0646")["result"], 0.969)
		self.assertEqual(ask.calculate("0.969 / 0.0793")["result"], 12.2194199243)
		self.assertEqual(ask.calculate("1 / 3 * 3")["result"], 1)
		self.assertEqual(ask.calculate("0.1 + 0.2")["result"], 0.3)

	def test_functions(self):
		self.assertEqual(ask.calculate("ceil(12.2)")["result"], 13)
		self.assertEqual(ask.calculate("floor(12.9)")["result"], 12)
		self.assertEqual(ask.calculate("round(2.5)")["result"], 3)
		self.assertEqual(ask.calculate("round(1.2345, 2)")["result"], 1.23)
		self.assertEqual(ask.calculate("min(3, 1, 2) + max(1, 5) + abs(-2)")["result"], 8)
		self.assertEqual(ask.calculate("7 // 2")["result"], 3)
		self.assertEqual(ask.calculate("7 % 4")["result"], 3)
		self.assertEqual(ask.calculate("2 ** 10")["result"], 1024)
		self.assertEqual(ask.calculate("-(2 + 3)")["result"], -5)

	def test_arabic_digits_and_symbols(self):
		self.assertEqual(ask.calculate("١٥ × ٢")["result"], 30)
		self.assertEqual(ask.calculate("10 ÷ 4")["result"], 2.5)

	def test_rejects_names_and_attributes(self):
		for bad in (
			"__import__('os').system('x')",
			"open('/etc/passwd')",
			"(1).real",
			"x + 1",
			"abs.__call__(1)",
			"'a' * 3",
			"[1, 2][0]",
			"lambda: 1",
			"[i for i in range(3)]",
			"True + 1",
			"None",
			"1 if 1 else 2",
			"round(1, ndigits=2)",
			"max(*[1, 2])",
			"print(1)",
			"1 < 2",
			"1; 2",
			"1 ^ 2",
		):
			res = ask.calculate(bad)
			self.assertIn("error", res, bad)

	def test_rejects_huge_numbers(self):
		self.assertIn("error", ask.calculate("9 ** 9 ** 9"))
		self.assertIn("error", ask.calculate("10 ** 1000"))
		self.assertIn("error", ask.calculate("(2 ** 100) ** 100"))
		self.assertIn("error", ask.calculate("2 ** 0.5 ** 999"))
		self.assertIn("error", ask.calculate("(" * 150 + "1" + ")" * 150))
		self.assertIn("error", ask.calculate("9" * 400))

	def test_limits_and_errors(self):
		self.assertIn("error", ask.calculate("1 / 0"))
		self.assertIn("error", ask.calculate("1 // 0"))
		self.assertIn("error", ask.calculate("0 ** -1"))
		self.assertIn("error", ask.calculate(""))
		self.assertIn("error", ask.calculate("1 + " * 120 + "1"))
		self.assertIn("error", ask.calculate("1 +"))

	def test_fractional_power_uses_float_safely(self):
		self.assertAlmostEqual(ask.calculate("4 ** 0.5")["result"], 2.0)
		self.assertIn("error", ask.calculate("(-4) ** 0.5"))


class CapTests(unittest.TestCase):
	def test_small_result_is_untouched(self):
		self.assertEqual(json.loads(ask.cap_result({"a": 1})), {"a": 1})

	def test_big_lists_are_shortened_and_stay_valid_json(self):
		big = {"rows": [{"name": "item %d" % i, "qty": i * 1.5, "note": "x" * 40} for i in range(500)]}
		text = ask.cap_result(big)
		self.assertLessEqual(len(text), ask.TOOL_RESULT_CHARS)
		data = json.loads(text)
		self.assertLess(len(data["rows"]), 500)
		self.assertIn("more not shown", json.dumps(data))

	def test_unshortenable_text_is_cut(self):
		text = ask.cap_result({"blob": "y" * 20000})
		self.assertLessEqual(len(text), ask.TOOL_RESULT_CHARS)
		self.assertTrue(json.loads(text)["truncated"])


class GateTests(unittest.TestCase):
	def tools(self, a):
		return [n for n in ask.TOOL_NAMES if a.allows(n)]

	def test_manager_gets_everything(self):
		self.assertEqual(self.tools(access(MANAGER)), list(ask.TOOL_NAMES))

	def test_line_manager(self):
		got = self.tools(access(LINE, profiles={"Dokki": "Dokki - J"}))
		self.assertIn("get_sales", got)
		self.assertIn("get_branch_cash", got)
		self.assertIn("get_item_price", got)
		self.assertIn("calculate", got)
		self.assertNotIn("get_supplier_balance", got)
		self.assertNotIn("get_production", got)

	def test_purchaser(self):
		got = self.tools(access(PURCHASER))
		for name in ("get_supplier_balance", "find_items", "get_recipe", "get_stock", "get_production"):
			self.assertIn(name, got)
		self.assertNotIn("get_sales", got)
		self.assertNotIn("get_branch_cash", got)

	def test_floor_operator(self):
		got = self.tools(access(FLOOR))
		for name in ("find_items", "get_recipe", "get_stock", "get_production", "calculate"):
			self.assertIn(name, got)
		self.assertNotIn("get_sales", got)
		self.assertNotIn("get_supplier_balance", got)

	def test_pos_user_role_reads_stock_but_not_recipes(self):
		got = self.tools(access(POS_USER))
		self.assertEqual(got, ["find_items", "get_stock", "get_item_price", "calculate"])
		self.assertEqual(ask.run_tool(access(POS_USER), "get_recipe", {"item_code": "TIRA-M"}), {"error": "not allowed"})

	def test_plain_user_only_calculates(self):
		with mock.patch.object(ask, "_profile_names", return_value=[]):
			self.assertEqual(self.tools(access(NOBODY)), ["calculate"])

	def test_pos_profile_holder_may_read_stock(self):
		with mock.patch.object(ask, "_profile_names", return_value=["Dokki"]):
			got = self.tools(access(NOBODY))
		self.assertIn("get_stock", got)
		self.assertNotIn("get_recipe", got)
		self.assertNotIn("get_sales", got)

	def test_handover_side_opens_stock(self):
		with mock.patch.object(ask, "_profile_names", return_value=[]):
			got = self.tools(access(NOBODY, sides=["Factory - J"]))
		self.assertIn("find_items", got)

	def test_blocked_tool_returns_not_allowed_and_never_runs(self):
		a = access(NOBODY)
		for name in ask.TOOL_NAMES:
			if name == "calculate":
				continue
			with mock.patch.object(ask, "_profile_names", return_value=[]), mock.patch.dict(
				ask.TOOL_FUNCS, {name: mock.Mock(side_effect=AssertionError("ran"))}
			):
				self.assertEqual(ask.run_tool(a, name, {"item_code": "X"}), {"error": "not allowed"}, name)

	def test_unknown_tool_and_tool_errors_are_data(self):
		a = access(MANAGER)
		self.assertIn("unknown tool", ask.run_tool(a, "drop_table", {})["error"])
		with mock.patch.dict(ask.TOOL_FUNCS, {"get_stock": mock.Mock(side_effect=RuntimeError("boom"))}), mock.patch.object(
			ask, "_log"
		):
			res = ask.run_tool(a, "get_stock", {"item_code": "X"})
		self.assertIn("failed", res["error"])
		self.assertNotIn("boom", json.dumps(res))
		with mock.patch.dict(ask.TOOL_FUNCS, {"get_stock": mock.Mock(side_effect=frappe.PermissionError())}):
			self.assertEqual(ask.run_tool(a, "get_stock", {}), {"error": "not allowed"})

	def test_available_tools_by_user(self):
		with mock.patch.object(ask, "_as_user", mock.MagicMock()), mock.patch.object(
			ask.frappe, "get_roles", return_value=list(PURCHASER)
		), mock.patch.object(ask.Access, "side_warehouses", return_value=[]):
			got = ask.available_tools("p@example.com")
		self.assertIn("get_supplier_balance", got)
		self.assertNotIn("get_sales", got)


# A small BOM graph: Tiramisu Medium (1 jar) uses Cheesecake Mix (kg) and biscuit (entered in grams);
# Cheesecake Mix has its own default BOM (10 kg from 6 kg cheese + 4 kg cream); Hazelnut Medium uses
# the same mix.
ITEMS = {
	"TIRA-M": {"name": "TIRA-M", "item_name": "Tiramisu Medium", "stock_uom": "Nos"},
	"HAZ-M": {"name": "HAZ-M", "item_name": "Chocolate Hazelnut Medium", "stock_uom": "Nos"},
	"MIX": {"name": "MIX", "item_name": "Cheesecake Mix", "stock_uom": "Kg"},
	"BISC": {"name": "BISC", "item_name": "Biscuit", "stock_uom": "Kg"},
	"CHEESE": {"name": "CHEESE", "item_name": "Cream Cheese", "stock_uom": "Kg"},
	"CREAM": {"name": "CREAM", "item_name": "Cream", "stock_uom": "Kg"},
	"LOOP-A": {"name": "LOOP-A", "item_name": "Loop A", "stock_uom": "Kg"},
	"LOOP-B": {"name": "LOOP-B", "item_name": "Loop B", "stock_uom": "Kg"},
}
BOMS = {
	"TIRA-M": {"name": "BOM-T", "quantity": 1.0, "uom": "Nos", "is_phantom": False},
	"HAZ-M": {"name": "BOM-H", "quantity": 1.0, "uom": "Nos", "is_phantom": False},
	"MIX": {"name": "BOM-MIX", "quantity": 10.0, "uom": "Kg", "is_phantom": True},
	"LOOP-A": {"name": "BOM-LA", "quantity": 1.0, "uom": "Kg", "is_phantom": False},
	"LOOP-B": {"name": "BOM-LB", "quantity": 1.0, "uom": "Kg", "is_phantom": False},
}


def line(parent, code, qty, uom, stock_qty, stock_uom, idx=1):
	return {
		"parent": parent,
		"item_code": code,
		"item_name": ITEMS[code]["item_name"],
		"qty": qty,
		"uom": uom,
		"stock_qty": stock_qty,
		"stock_uom": stock_uom,
		"conversion_factor": 1,
		"idx": idx,
	}


LINES = [
	line("BOM-T", "MIX", 0.0646, "Kg", 0.0646, "Kg", 1),
	line("BOM-T", "BISC", 5, "Gram", 0.005, "Kg", 2),
	line("BOM-H", "MIX", 0.0793, "Kg", 0.0793, "Kg", 1),
	line("BOM-MIX", "CHEESE", 6, "Kg", 6, "Kg", 1),
	line("BOM-MIX", "CREAM", 4, "Kg", 4, "Kg", 2),
	line("BOM-LA", "LOOP-B", 1, "Kg", 1, "Kg", 1),
	line("BOM-LB", "LOOP-A", 1, "Kg", 1, "Kg", 1),
]


def patch_boms():
	def default_boms(codes):
		return {c: BOMS[c] for c in codes if c in BOMS}

	def bom_lines(names):
		return [x for x in LINES if x["parent"] in names]

	def items(codes):
		return {c: ITEMS[c] for c in codes if c in ITEMS}

	return [
		mock.patch.object(ask, "_db_default_boms", side_effect=default_boms),
		mock.patch.object(ask, "_db_bom_lines", side_effect=bom_lines),
		mock.patch.object(ask, "_db_items_by_codes", side_effect=items),
	]


class RecipeTests(unittest.TestCase):
	def setUp(self):
		self.patches = patch_boms()
		for p in self.patches:
			p.start()
		self.addCleanup(lambda: [p.stop() for p in self.patches])
		self.a = access(MANAGER)

	def recipe(self, code, qty=1, explode=True):
		return ask.tool_get_recipe(self.a, {"item_code": code, "qty": qty, "explode": explode})

	def test_scales_top_lines_and_converts_uom(self):
		res = self.recipe("TIRA-M", 15, explode=False)
		lines = {x["item_code"]: x for x in res["lines"]}
		self.assertAlmostEqual(lines["MIX"]["qty"], 0.969, places=6)
		# 5 g per jar entered in grams: the stock quantity (kg) is what is scaled
		self.assertAlmostEqual(lines["BISC"]["qty"], 0.075, places=6)
		self.assertEqual(lines["BISC"]["uom"], "Kg")
		self.assertEqual(lines["BISC"]["bom_uom"], "Gram")
		self.assertAlmostEqual(lines["BISC"]["bom_qty"], 75.0, places=6)
		self.assertNotIn("leaves", res)

	def test_explosion_walks_sub_assemblies(self):
		res = self.recipe("TIRA-M", 15)
		leaves = {x["item_code"]: x["qty"] for x in res["leaves"]}
		# 0.969 kg of mix from a 10 kg BOM: 60% cheese, 40% cream
		self.assertAlmostEqual(leaves["CHEESE"], 0.5814, places=5)
		self.assertAlmostEqual(leaves["CREAM"], 0.3876, places=5)
		self.assertAlmostEqual(leaves["BISC"], 0.075, places=6)
		self.assertNotIn("MIX", leaves)
		subs = {s["item_code"]: s for s in res["sub_assemblies"]}
		self.assertAlmostEqual(subs["MIX"]["qty"], 0.969, places=6)
		self.assertEqual(subs["MIX"]["bom"], "BOM-MIX")
		# the direct lines still show the mix, which is what a swap question needs
		self.assertEqual({x["item_code"] for x in res["lines"]}, {"MIX", "BISC"})

	def test_the_motivating_swap_question(self):
		need = self.recipe("TIRA-M", 15, explode=False)
		mix = next(x["qty"] for x in need["lines"] if x["item_code"] == "MIX")
		per_jar = next(x["qty"] for x in self.recipe("HAZ-M", 1, explode=False)["lines"] if x["item_code"] == "MIX")
		self.assertEqual(ask.calculate(f"ceil({mix} / {per_jar})")["result"], 13)
		self.assertEqual(ask.calculate(f"floor({mix} / {per_jar})")["result"], 12)

	def test_no_bom_and_unknown_item(self):
		res = self.recipe("CREAM")
		self.assertIn("no default", res["error"])
		self.assertEqual(self.recipe("NOPE")["error"], "item not found")
		self.assertIn("error", self.recipe(""))
		self.assertIn("error", self.recipe("TIRA-M", 0))
		self.assertIn("error", self.recipe("TIRA-M", 10**9))

	def test_cyclic_recipe_terminates(self):
		res = self.recipe("LOOP-A", 1)
		self.assertIn("note", res)
		self.assertLessEqual(len(res["sub_assemblies"]), ask.MAX_RECIPE_DEPTH)

	def test_gate(self):
		self.assertEqual(ask.run_tool(access(NOBODY), "get_recipe", {"item_code": "TIRA-M"}), {"error": "not allowed"})


class FindItemsTests(unittest.TestCase):
	def run_find(self, query, aliases=(), like_rows=()):
		fake_assistant = SimpleNamespace(normalize_alias=lambda t: " ".join(str(t).lower().split()))
		with mock.patch.object(ask, "_assistant", return_value=fake_assistant), mock.patch.object(
			ask, "_db_aliases", return_value=list(aliases)
		), mock.patch.object(ask, "_db_items_like", return_value=list(like_rows)), mock.patch.object(
			ask, "_db_items_by_codes", side_effect=lambda codes: {c: ITEMS[c] for c in codes if c in ITEMS}
		), mock.patch.object(ask, "_db_default_boms", side_effect=lambda codes: {c: BOMS[c] for c in codes if c in BOMS}):
			return ask.tool_find_items(access(MANAGER), {"query": query})

	def test_alias_comes_first_and_has_bom_flag(self):
		res = self.run_find(
			"تيراميسو وسط",
			aliases=[{"source_text": "تيراميسو وسط", "item_code": "TIRA-M"}],
			like_rows=[ITEMS["CHEESE"]],
		)
		self.assertEqual([i["code"] for i in res["items"]], ["TIRA-M", "CHEESE"])
		self.assertEqual(res["items"][0]["via"], "alias")
		self.assertTrue(res["items"][0]["has_bom"])
		self.assertFalse(res["items"][1]["has_bom"])

	def test_empty_query_and_no_matches(self):
		self.assertIn("error", self.run_find("   "))
		self.assertEqual(self.run_find("zzz")["items"], [])

	def test_words_are_all_required_in_the_query(self):
		with mock.patch.object(ask, "_db_items_like", return_value=[]) as like, mock.patch.object(
			ask, "_db_aliases", return_value=[]
		), mock.patch.object(ask, "_assistant", return_value=None):
			ask.tool_find_items(access(MANAGER), {"query": "Tiramisu  Medium", "limit": 99})
		self.assertEqual(like.call_args[0][0], ["tiramisu", "medium"])
		self.assertEqual(like.call_args[0][1], 20)


class DataToolTests(unittest.TestCase):
	def test_stock_scope_manager_sees_all(self):
		with mock.patch.object(ask, "_db_items_by_codes", return_value={"MIX": ITEMS["MIX"]}), mock.patch.object(
			ask, "_db_bins", return_value=[{"warehouse": "A", "actual_qty": 2.5}, {"warehouse": "B", "actual_qty": 1}]
		) as bins:
			res = ask.tool_get_stock(access(MANAGER), {"item_code": "MIX"})
		self.assertIsNone(bins.call_args[0][1])
		self.assertEqual(res["total"], 3.5)
		self.assertEqual(res["scope"], "all warehouses")

	def test_stock_scope_branch_user_is_limited(self):
		a = access(NOBODY, profiles={"Dokki": "Dokki - J"}, sides=["Factory - J"])
		with mock.patch.object(ask, "_db_items_by_codes", return_value={"MIX": ITEMS["MIX"]}), mock.patch.object(
			ask, "_db_bins", return_value=[]
		) as bins:
			ask.tool_get_stock(a, {"item_code": "MIX"})
		self.assertEqual(bins.call_args[0][1], ["Dokki - J", "Factory - J"])

	def test_stock_unknown_item(self):
		with mock.patch.object(ask, "_db_items_by_codes", return_value={}):
			self.assertEqual(ask.tool_get_stock(access(MANAGER), {"item_code": "X"})["error"], "item not found")

	def sales_patches(self, rows):
		report = mock.Mock(return_value=rows)
		return report, mock.patch.object(ask, "_assistant_fn", return_value=report)

	def test_sales_manager_all_branches_and_totals(self):
		report, patch = self.sales_patches(
			[
				{"pos_profile": "Dokki", "net": 1000, "orders": 4, "returns": 0},
				{"pos_profile": "Nasr", "net": 2500.5, "orders": 6, "returns": -50},
			]
		)
		a = access(MANAGER, profiles={"Dokki": "D", "Nasr": "N"})
		with patch:
			res = ask.tool_get_sales(a, {"date_from": "2026-12-01", "date_to": "2026-12-02"})
		self.assertEqual(report.call_args[0], ("2026-12-01", "2026-12-02", None))
		self.assertEqual(res["total_net_sales"], 3500.5)
		self.assertEqual(res["total_orders"], 10)
		self.assertEqual(res["branches"][0]["branch"], "Nasr")

	def test_sales_line_manager_is_limited_to_own_profiles(self):
		report, patch = self.sales_patches([])
		a = access(LINE, profiles={"Dokki": "D"})
		with patch:
			ask.tool_get_sales(a, {"date_from": "2026-12-01"})
		self.assertEqual(report.call_args[0][2], ["Dokki"])

	def test_sales_unknown_branch_bad_dates_and_no_profiles(self):
		report, patch = self.sales_patches([])
		with patch:
			a = access(LINE, profiles={"Dokki": "D"})
			self.assertIn("unknown branch", ask.tool_get_sales(a, {"date_from": "2026-12-01", "branch": "Mars"})["error"])
			self.assertIn("error", ask.tool_get_sales(a, {"date_from": "not a date"}))
			self.assertIn("400 days", ask.tool_get_sales(a, {"date_from": "2024-01-01", "date_to": "2026-01-01"})["error"])
			self.assertIn("no branch", ask.tool_get_sales(access(LINE, profiles={}), {"date_from": "2026-12-01"})["error"])
		report.assert_not_called()

	def test_sales_gate(self):
		self.assertEqual(ask.run_tool(access(PURCHASER), "get_sales", {"date_from": "2026-12-01"}), {"error": "not allowed"})

	def test_cash(self):
		cash = mock.Mock(return_value={"branches": [{"name": "A", "title": "Alpha", "balance": 10}, {"name": "B", "balance": 5.5}]})
		with mock.patch.object(ask, "_assistant_fn", return_value=cash):
			res = ask.tool_get_branch_cash(access(MANAGER), {})
		self.assertEqual(res["total"], 15.5)
		self.assertEqual(ask.run_tool(access(PURCHASER), "get_branch_cash", {}), {"error": "not allowed"})

	def test_supplier_balance(self):
		fns = {
			"_payables": lambda: {"SUP-1": 5000.0, "SUP-2": 100.0},
			"outstanding_invoices": lambda s: [{"name": "PI-1", "bill_no": "B1", "posting_date": "2026-11-01", "outstanding": 5000.0}],
		}
		with mock.patch.object(ask, "_assistant_fn", side_effect=lambda n: fns[n]), mock.patch.object(
			ask, "_db_suppliers", return_value=[{"name": "SUP-1", "supplier_name": "Milkana"}]
		):
			res = ask.tool_get_supplier_balance(access(PURCHASER), {"supplier": "milk"})
			top = ask.tool_get_supplier_balance(access(PURCHASER), {})
		self.assertEqual(res["owed"], 5000.0)
		self.assertEqual(res["invoices"][0]["bill_no"], "B1")
		self.assertEqual(top["total_owed"], 5100.0)
		self.assertEqual(ask.run_tool(access(LINE), "get_supplier_balance", {}), {"error": "not allowed"})

	def test_supplier_ambiguous(self):
		with mock.patch.object(ask, "_assistant_fn", return_value=lambda: {}), mock.patch.object(
			ask, "_db_suppliers", return_value=[{"name": "S1", "supplier_name": "Mil A"}, {"name": "S2", "supplier_name": "Mil B"}]
		):
			res = ask.tool_get_supplier_balance(access(PURCHASER), {"supplier": "mil"})
		self.assertEqual(res["error"], "several suppliers match")

	def test_production(self):
		rows = [{"item_code": "TIRA-M", "item_name": "Tiramisu Medium", "stock_uom": "Nos", "produced": 120, "orders": 3}]
		with mock.patch.object(ask, "_db_production", return_value=rows) as q:
			res = ask.tool_get_production(access(FLOOR), {"item_code": "TIRA-M", "date_from": "2026-12-01", "date_to": "2026-12-03"})
		self.assertEqual(q.call_args[0], ("TIRA-M", "2026-12-01", "2026-12-03"))
		self.assertEqual(res["produced"][0]["qty"], 120)
		self.assertEqual(ask.run_tool(access(LINE), "get_production", {"date_from": "2026-12-01"}), {"error": "not allowed"})

	def test_item_price(self):
		with mock.patch.object(ask, "_db_items_by_codes", return_value={"TIRA-M": ITEMS["TIRA-M"]}), mock.patch.object(
			ask, "_db_selling_price_list", return_value="Standard Selling"
		), mock.patch.object(ask, "_db_price_list_exists", return_value=True), mock.patch.object(
			ask, "_db_price", return_value=[{"price_list_rate": 120, "currency": "EGP", "uom": "Nos"}]
		):
			res = ask.tool_get_item_price(access(MANAGER), {"item_code": "TIRA-M"})
		self.assertEqual(res["rate"], 120)
		self.assertEqual(res["price_list"], "Standard Selling")
		with mock.patch.object(ask, "_db_items_by_codes", return_value={"TIRA-M": ITEMS["TIRA-M"]}), mock.patch.object(
			ask, "_db_price_list_exists", return_value=False
		):
			self.assertIn("not an enabled", ask.tool_get_item_price(access(MANAGER), {"item_code": "TIRA-M", "price_list": "Secret"})["error"])


class LoopTests(unittest.TestCase):
	def setUp(self):
		self.settings = mock.patch(
			"jarz_pos.services.chat_settings.get_chat_settings",
			return_value={"anthropic_api_key": "k", "draft_model": "claude-test"},
		)
		self.settings.start()
		self.addCleanup(self.settings.stop)
		self.user = mock.patch.object(ask, "_as_user", mock.MagicMock())
		self.user.start()
		self.addCleanup(self.user.stop)
		self.access = access(MANAGER)
		patcher = mock.patch.object(ask, "Access", return_value=self.access)
		patcher.start()
		self.addCleanup(patcher.stop)

	def run_with(self, script, question="سؤال"):
		client = FakeClient(script)
		with fake_anthropic(client):
			out = ask.answer("u@example.com", question)
		return out, client

	def test_tool_round_then_answer(self):
		script = [
			response([text_block("بدور"), tool_use("calculate", {"expression": "15 * 0.0646"}, "c1")], 1000, 50),
			response([text_block(FINAL)], 1200, 80),
		]
		out, client = self.run_with(script)
		self.assertEqual(out["answer"], "الإجابة 13 جار")
		self.assertEqual(out["say"], "13 جار")
		self.assertEqual(out["rows"], [{"label": "جارات", "value": "13"}])
		self.assertEqual(out["input_tokens"], 2200)
		self.assertEqual(out["output_tokens"], 130)
		self.assertEqual(out["model"], "claude-test")
		self.assertEqual(out["tools"][0]["name"], "calculate")
		self.assertIn("0.969", out["tools"][0]["summary"])
		# the second request carries the assistant tool_use turn and the tool_result
		second = client.calls[1]
		self.assertEqual(second["_messages_len"], 3)
		self.assertEqual(second["messages"][1]["role"], "assistant")
		result_block = second["messages"][2]["content"][0]
		self.assertEqual(result_block["type"], "tool_result")
		self.assertEqual(result_block["tool_use_id"], "c1")
		self.assertEqual(json.loads(result_block["content"])["result"], 0.969)

	def test_request_parameters(self):
		_, client = self.run_with([response([text_block(FINAL)])])
		call = client.calls[0]
		self.assertEqual(call["model"], "claude-test")
		self.assertEqual(call["tool_choice"], {"type": "auto"})
		self.assertEqual(call["max_tokens"], 6000)
		self.assertEqual(call["extra_body"], {"output_config": {"effort": "medium"}})
		self.assertNotIn("thinking", call)
		self.assertEqual({t["name"] for t in call["tools"]}, set(ask.TOOL_NAMES))
		for tool in call["tools"]:
			self.assertEqual(tool["input_schema"]["type"], "object")

	def test_only_allowed_tools_are_offered_and_blocked_calls_fail(self):
		self.access.roles = set(NOBODY)
		self.access._stock = False
		script = [
			response([tool_use("get_sales", {"date_from": "2026-12-01"}, "c1")]),
			response([text_block(FINAL)]),
		]
		with mock.patch.object(ask, "_profile_names", return_value=[]):
			out, client = self.run_with(script)
		self.assertEqual([t["name"] for t in client.calls[0]["tools"]], ["calculate"])
		result = client.calls[1]["messages"][2]["content"][0]["content"]
		self.assertEqual(json.loads(result), {"error": "not allowed"})
		self.assertIn("not allowed", out["tools"][0]["summary"])

	def test_round_limit_then_wrap_up_without_tools(self):
		# the model never stops asking; after 8 rounds one call with tool_choice none
		always = [response([tool_use("calculate", {"expression": "1+1"})])] * 8 + [response([text_block(FINAL)])]
		client = FakeClient(always)
		with fake_anthropic(client):
			out = ask.answer("u@example.com", "q")
		self.assertEqual(len(client.calls), ask.MAX_ROUNDS + 1)
		self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
		self.assertTrue(all(c["tool_choice"] == {"type": "auto"} for c in client.calls[:-1]))
		self.assertEqual(out["answer"], "الإجابة 13 جار")
		self.assertEqual(len(out["tools"]), ask.MAX_ROUNDS)

	def test_wall_clock_limit(self):
		ticks = iter([0.0, 0.0, 0.0] + [100.0] * 50)
		script = [
			response([tool_use("calculate", {"expression": "2+2"}, "c1")]),
			response([text_block(FINAL)]),
		]
		client = FakeClient(script)
		with fake_anthropic(client), mock.patch.object(
			ask, "_now", side_effect=lambda: next(ticks)
		):
			out = ask.answer("u@example.com", "q")
		self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
		self.assertEqual(out["answer"], "الإجابة 13 جار")

	def test_plain_text_final_is_kept_and_digits_are_western(self):
		out, _ = self.run_with([response([text_block("المجموع ١٣ جار")])])
		self.assertEqual(out["answer"], "المجموع 13 جار")
		self.assertEqual(out["rows"], [])
		self.assertTrue(out["say"])

	def test_json_in_fences_and_row_cleaning(self):
		raw = "```json\n" + json.dumps(
			{"answer": "a", "say": "", "rows": [{"label": "x", "value": "١٢"}, {"label": "", "value": "1"}, "junk"] + [{"label": "r", "value": "1"}] * 30},
			ensure_ascii=False,
		) + "\n```"
		out, _ = self.run_with([response([text_block(raw)])])
		self.assertEqual(out["rows"][0], {"label": "x", "value": "12"})
		self.assertLessEqual(len(out["rows"]), ask.MAX_ROWS)
		self.assertEqual(out["say"], "a")

	def test_no_api_key_and_empty_question(self):
		with mock.patch("jarz_pos.services.chat_settings.get_chat_settings", return_value={}):
			out = ask.answer("u@example.com", "سؤال")
		self.assertEqual(out["tools"], [])
		self.assertEqual(out["input_tokens"], 0)
		self.assertTrue(out["answer"])
		self.assertTrue(ask.answer("u@example.com", "   ")["answer"])

	def test_context_note_reaches_the_model(self):
		client = FakeClient([response([text_block(FINAL)])])
		with fake_anthropic(client):
			ask.answer("u@example.com", "كام؟", context_note="the user is looking at Dokki")
		self.assertIn("Dokki", client.calls[0]["messages"][0]["content"])

	def test_tool_result_is_capped(self):
		huge = {"rows": [{"k": "v" * 50, "i": i} for i in range(2000)]}
		with mock.patch.dict(ask.TOOL_FUNCS, {"get_stock": lambda a, args: huge}):
			script = [response([tool_use("get_stock", {"item_code": "X"}, "c1")]), response([text_block(FINAL)])]
			_, client = self.run_with(script)
		content = client.calls[1]["messages"][2]["content"][0]["content"]
		self.assertLessEqual(len(content), ask.TOOL_RESULT_CHARS)

	def test_nothing_in_the_module_writes(self):
		import inspect
		import re

		src = inspect.getsource(ask)
		for needle in (".insert(", ".save(", ".submit(", ".delete(", "db.set_value", "db.commit", "frappe.get_doc(", "new_doc("):
			self.assertNotIn(needle, src, needle)
		self.assertIsNone(re.search(r"(?<![\w.])(eval|exec)\(", src))


class PriceScopeTests(unittest.TestCase):
	def price(self, a, args):
		with mock.patch.object(ask, "_db_items_by_codes", return_value={"TIRA-M": ITEMS["TIRA-M"]}), mock.patch.object(
			ask, "_db_profile_price_lists", return_value=["Dokki List"]
		), mock.patch.object(ask, "_db_selling_price_list", return_value="Standard Selling"), mock.patch.object(
			ask, "_db_price_list_exists", return_value=True
		), mock.patch.object(ask, "_db_price", return_value=[{"price_list_rate": 99, "currency": "EGP"}]):
			return ask.tool_get_item_price(a, {"item_code": "TIRA-M", **args})

	def test_non_manager_uses_own_profile_list_by_default(self):
		res = self.price(access(LINE, profiles={"Dokki": "D"}), {})
		self.assertEqual(res["price_list"], "Dokki List")

	def test_non_manager_cannot_pick_another_list(self):
		res = self.price(access(LINE, profiles={"Dokki": "D"}), {"price_list": "Standard Selling"})
		self.assertEqual(res["error"], "not allowed")

	def test_manager_may_pick_any(self):
		res = self.price(access(MANAGER), {"price_list": "Anything"})
		self.assertEqual(res["price_list"], "Anything")


class LoopGuardTests(unittest.TestCase):
	def setUp(self):
		for target, ret in (
			("jarz_pos.services.chat_settings.get_chat_settings", {"anthropic_api_key": "k", "draft_model": "m"}),
		):
			p = mock.patch(target, return_value=ret)
			p.start()
			self.addCleanup(p.stop)
		p = mock.patch.object(ask, "_as_user", mock.MagicMock())
		p.start()
		self.addCleanup(p.stop)
		self.a = access(MANAGER)
		p = mock.patch.object(ask, "Access", return_value=self.a)
		p.start()
		self.addCleanup(p.stop)

	def test_model_error_stops_the_loop_with_an_apology(self):
		client = FakeClient([response([text_block(FINAL)])])
		client.messages = SimpleNamespace(create=mock.Mock(side_effect=TimeoutError("slow")))
		with fake_anthropic(client), mock.patch.object(ask, "_log"):
			out = ask.answer("u@example.com", "q")
		self.assertTrue(out["answer"])
		self.assertEqual(client.messages.create.call_count, 1)

	def test_error_after_tools_keeps_what_was_looked_up(self):
		client = FakeClient([])
		client.messages = SimpleNamespace(
			create=mock.Mock(side_effect=[response([tool_use("calculate", {"expression": "2+2"})]), RuntimeError("529")])
		)
		with fake_anthropic(client), mock.patch.object(ask, "_log"):
			out = ask.answer("u@example.com", "q")
		self.assertEqual(out["tools"][0]["name"], "calculate")
		self.assertEqual(client.messages.create.call_count, 2)

	def test_calls_per_round_are_capped(self):
		many = [tool_use("calculate", {"expression": "1+1"}, "c%d" % i) for i in range(9)]
		client = FakeClient([response(many), response([text_block(FINAL)])])
		with fake_anthropic(client):
			ask.answer("u@example.com", "q")
		results = client.calls[1]["messages"][2]["content"]
		self.assertEqual(len(results), 9)
		self.assertIn("too many tool calls", results[-1]["content"])
		self.assertNotIn("too many", results[0]["content"])

	def test_input_token_budget_stops_tool_use(self):
		client = FakeClient([response([tool_use("calculate", {"expression": "1+1"})], 130_000, 10), response([text_block(FINAL)])])
		with fake_anthropic(client):
			out = ask.answer("u@example.com", "q")
		self.assertEqual(client.calls[-1]["tool_choice"], {"type": "none"})
		self.assertEqual(out["answer"], "الإجابة 13 جار")


class BriefingTests(unittest.TestCase):
	def setUp(self):
		self.user = mock.patch.object(ask, "_as_user", mock.MagicMock())
		self.user.start()
		self.addCleanup(self.user.stop)
		self.sales = mock.Mock(return_value=[{"pos_profile": "Dokki", "net": 1500, "orders": 5, "returns": 0}])
		self.cash = mock.Mock(return_value={"branches": [{"name": "Dokki", "balance": 900}]})
		self.fns = {"sales_report": self.sales, "cash_summary": self.cash}
		p = mock.patch.object(ask, "_assistant_fn", side_effect=lambda n: self.fns[n])
		p.start()
		self.addCleanup(p.stop)
		self.approvals = mock.patch(
			"jarz_pos.api.approvals.get_pending_approvals",
			return_value={"eligible": True, "total": 3, "queues": [{"key": "expenses", "count": 2}, {"key": "tasks_review", "count": 1}, {"key": "item_requests", "count": 0}]},
		)
		self.approvals.start()
		self.addCleanup(self.approvals.stop)
		self.monthly = mock.patch(
			"jarz_pos.api.monthly_expenses.get_monthly_expenses",
			return_value={
				"recurring": [{"expense_name": "Rent Dokki", "remaining": 20000}, {"expense_name": "Paid", "remaining": 0}],
				"payroll": {"rows": [{"employee_name": "Belal", "remaining": 9000}]},
			},
		)
		self.monthly_mock = self.monthly.start()
		self.addCleanup(self.monthly.stop)
		self.shortage = mock.patch(
			"jarz_pos.api.production.get_production_suggestions",
			return_value={"items": [{"item_name": "Strawberry Medium", "status": "critical", "on_hand": 1, "stock_uom": "Nos", "days_of_cover": 1.2}, {"item_name": "Ok", "status": "ok"}]},
		)
		self.shortage.start()
		self.addCleanup(self.shortage.stop)

	def brief(self, roles, **kw):
		a = access(roles, profiles={"Dokki": "D"})
		with mock.patch.object(ask, "Access", return_value=a):
			return ask.briefing("u@example.com", date="2026-12-03", **kw)

	def titles(self, out):
		return [s["title"] for s in out["sections"]]

	def test_manager_sees_every_section(self):
		out = self.brief(MANAGER)
		self.assertEqual(
			self.titles(out),
			["مبيعات امبارح", "مبيعات النهاردة لحد دلوقتي", "موافقات مستنياك", "لسه مستحق الشهر ده", "نواقص إنتاج", "كاش الفروع"],
		)
		self.assertEqual(self.sales.call_args_list[0][0][:2], ("2026-12-02", "2026-12-02"))
		self.assertEqual(self.sales.call_args_list[1][0][:2], ("2026-12-03", "2026-12-03"))
		due = next(s for s in out["sections"] if s["title"].startswith("لسه"))
		self.assertTrue(due["rows"][0]["label"].startswith("Rent Dokki"))
		# 3 Dec is before the arrears cut-off: the previous month AND the current one are read
		months = [c.kwargs["month"] for c in self.monthly_mock.call_args_list]
		self.assertEqual(months, ["2026-11", "2026-12"])
		self.assertEqual(len(due["rows"]), 4)
		self.assertIn("1,500", out["answer"])
		self.assertTrue(out["say"].startswith("صباح الخير"))
		for key in ("answer", "say", "rows", "tools", "input_tokens", "output_tokens", "model", "sections"):
			self.assertIn(key, out)

	def test_line_manager_gets_sales_cash_approvals_only(self):
		out = self.brief(LINE)
		self.assertEqual(self.titles(out), ["مبيعات امبارح", "مبيعات النهاردة لحد دلوقتي", "موافقات مستنياك", "كاش الفروع"])
		self.assertEqual(self.sales.call_args_list[0][0][2], ["Dokki"])
		from jarz_pos.api import monthly_expenses, production

		monthly_expenses.get_monthly_expenses.assert_not_called()
		production.get_production_suggestions.assert_not_called()

	def test_floor_operator_gets_shortages_and_approvals(self):
		out = self.brief(FLOOR)
		self.assertEqual(self.titles(out), ["موافقات مستنياك", "نواقص إنتاج"])
		self.sales.assert_not_called()
		self.cash.assert_not_called()

	def test_bad_date_falls_back_to_today(self):
		a = access(MANAGER, profiles={"Dokki": "D"})
		with mock.patch.object(ask, "Access", return_value=a):
			out = ask.briefing("u@example.com", date="garbage")
		self.assertTrue(out["sections"])

	def test_user_with_nothing(self):
		with mock.patch("jarz_pos.api.approvals.get_pending_approvals", return_value={"eligible": False, "total": 0, "queues": []}):
			out = self.brief(NOBODY)
		self.assertEqual(out["sections"], [])
		self.assertTrue(out["answer"])

	def test_a_failing_source_does_not_break_the_rest(self):
		self.fns["cash_summary"] = mock.Mock(side_effect=RuntimeError("slow"))
		with mock.patch.object(ask, "_log"):
			out = self.brief(MANAGER)
		self.assertNotIn("كاش الفروع", self.titles(out))
		self.assertIn("نواقص إنتاج", self.titles(out))
		self.assertTrue(any("unavailable" in t["summary"] for t in out["tools"]))

	def test_permission_error_skips_the_section_silently(self):
		with mock.patch("jarz_pos.api.monthly_expenses.get_monthly_expenses", side_effect=frappe.PermissionError()):
			out = self.brief(MANAGER)
		self.assertNotIn("لسه مستحق الشهر ده", self.titles(out))

	def test_time_budget_skips_late_sections(self):
		ticks = iter([0.0, 0.0, 0.0, 0.1] + [999.0] * 100)
		with mock.patch.object(ask, "_now", side_effect=lambda: next(ticks)):
			out = self.brief(MANAGER)
		self.assertIn("مبيعات امبارح", self.titles(out))
		self.assertNotIn("كاش الفروع", self.titles(out))
		self.assertTrue(any("out of time" in t["summary"] for t in out["tools"]))

	def test_quiet_day_has_sales_rows(self):
		self.sales.return_value = []
		out = self.brief(MANAGER)
		self.assertEqual(out["sections"][0]["rows"][0]["value"], "0 ج.م")
