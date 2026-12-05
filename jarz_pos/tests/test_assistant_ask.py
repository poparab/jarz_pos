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
	def setUp(self):
		# Nobody in these cases is an owner-loan recorder (that gate has its own tests below).
		patcher = mock.patch.object(ask.owner_loans, "is_recorder", return_value=False)
		patcher.start()
		self.addCleanup(patcher.stop)

	def tools(self, a):
		return [n for n in ask.TOOL_NAMES if a.allows(n)]

	def test_manager_gets_everything_but_the_owner_loans(self):
		# A role, even JARZ Manager, never opens get_owner_loans: only the listed recorders do.
		self.assertEqual(
			self.tools(access(MANAGER)), [n for n in ask.TOOL_NAMES if n != "get_owner_loans"]
		)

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
		self.assertEqual(got, ["find_items", "get_stock", "get_item_price", "get_low_stock", "convert_units", "calculate"])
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
		# a manager is offered every tool except the owner-loan one (only the listed recorders get that)
		self.assertEqual({t["name"] for t in call["tools"]}, set(ask.TOOL_NAMES) - {"get_owner_loans"})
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
		self.low = mock.patch.object(ask, "tool_get_low_stock", return_value={"items": [], "flagged": 0})
		self.low_mock = self.low.start()
		self.addCleanup(self.low.stop)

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

	LOW_ITEMS = {
		"items": [
			{"item_name": "Cream Cheese", "item_code": "CHEESE", "qty": 6, "uom": "Kg", "cover_days": 3.0},
			{"item_name": "Jar Label", "item_code": "LBL", "qty": 4, "uom": "Nos", "cover_days": None, "below_reorder_level": True},
		],
		"flagged": 2,
	}

	def test_low_stock_section_for_a_manager_asks_for_five_factory_rows(self):
		self.low_mock.return_value = self.LOW_ITEMS
		out = self.brief(MANAGER)
		titles = self.titles(out)
		self.assertIn("قرب يخلص", titles)
		section = next(s for s in out["sections"] if s["title"] == "قرب يخلص")
		self.assertEqual(section["rows"][0], {"label": "Cream Cheese", "value": "6 Kg — 3 يوم"})
		self.assertIn("تحت حد الطلب", section["rows"][1]["value"])
		args = self.low_mock.call_args[0][1]
		self.assertEqual((args["limit"], args["factory_only"]), (5, True))
		self.assertIn("قرب يخلص: 2 صنف", out["answer"])
		# after the production shortages, before the cash
		self.assertLess(titles.index("نواقص إنتاج"), titles.index("قرب يخلص"))
		self.assertLess(titles.index("قرب يخلص"), titles.index("كاش الفروع"))

	def test_low_stock_section_needs_stock_access(self):
		self.low_mock.return_value = self.LOW_ITEMS
		out = self.brief(NOBODY)
		self.assertNotIn("قرب يخلص", self.titles(out))
		self.low_mock.assert_not_called()

	def test_nothing_low_means_no_section(self):
		out = self.brief(MANAGER)
		self.assertNotIn("قرب يخلص", self.titles(out))

	def test_a_failing_low_stock_read_does_not_break_the_rest(self):
		self.low_mock.side_effect = RuntimeError("slow query")
		with mock.patch.object(ask, "_log"):
			out = self.brief(MANAGER)
		self.assertIn("كاش الفروع", self.titles(out))
		self.assertTrue(any("low_stock: unavailable" in t["summary"] for t in out["tools"]))

	def test_a_refusal_inside_the_low_stock_read_is_silent(self):
		self.low_mock.return_value = {"error": "not allowed"}
		out = self.brief(MANAGER)
		self.assertNotIn("قرب يخلص", self.titles(out))

	def test_low_stock_is_skipped_when_the_briefing_is_out_of_time(self):
		self.low_mock.return_value = self.LOW_ITEMS
		ticks = iter([0.0, 0.0, 0.0, 0.1] + [999.0] * 100)
		with mock.patch.object(ask, "_now", side_effect=lambda: next(ticks)):
			out = self.brief(MANAGER)
		self.assertNotIn("قرب يخلص", self.titles(out))
		self.low_mock.assert_not_called()


# ── version 4 tools ─────────────────────────────────────────────────────────────────────────────

NEW_TOOLS = ("get_top_items", "get_low_stock", "get_item_cost", "get_roster", "get_courier_stats", "get_customer_stats")


class V4GateTests(unittest.TestCase):
	def names(self, a):
		return [n for n in ask.TOOL_NAMES if a.allows(n)]

	def test_every_new_tool_is_wired(self):
		for name in NEW_TOOLS:
			self.assertIn(name, ask.TOOL_NAMES)
			self.assertEqual(ask.TOOL_DEFS[name]["input_schema"]["type"], "object")
		self.assertEqual(set(ask.TOOL_FUNCS), set(ask.TOOL_NAMES))
		self.assertEqual(set(ask.TOOL_DEFS), set(ask.TOOL_NAMES))

	def test_manager_gets_all_new_tools(self):
		got = self.names(access(MANAGER))
		for name in NEW_TOOLS:
			self.assertIn(name, got)

	def test_line_manager_tier(self):
		got = self.names(access(LINE, profiles={"Dokki": "D"}))
		for name in ("get_top_items", "get_customer_stats", "get_roster", "get_courier_stats"):
			self.assertIn(name, got)
		self.assertNotIn("get_item_cost", got)

	def test_purchaser_and_floor_read_stock_not_sales_or_cost(self):
		for roles in (PURCHASER, FLOOR):
			got = self.names(access(roles))
			self.assertIn("get_low_stock", got)
			for name in ("get_top_items", "get_customer_stats", "get_item_cost", "get_roster", "get_courier_stats"):
				self.assertNotIn(name, got)

	def test_cost_is_admin_or_jarz_manager_only(self):
		self.assertTrue(access({"JARZ Manager"}).allows("get_item_cost"))
		self.assertTrue(access({"System Manager"}).allows("get_item_cost"))
		self.assertFalse(access({"JARZ line manager", "Purchase Manager"}).allows("get_item_cost"))

	def test_cost_also_needs_the_recipe_gate(self):
		# POS Manager is an admin role but holds no production role: it must not read recipe lines through the cost tool.
		pos_manager = access({"POS Manager"})
		self.assertTrue(pos_manager.cost)
		self.assertFalse(pos_manager.production)
		self.assertFalse(pos_manager.allows("get_item_cost"))
		self.assertEqual(ask.run_tool(pos_manager, "get_item_cost", {"item_code": "TIRA-M"}), {"error": "not allowed"})
		self.assertNotIn("get_item_cost", self.names(pos_manager))
		with mock.patch.object(ask, "_as_user", mock.MagicMock()), mock.patch.object(
			ask.frappe, "get_roles", return_value=["POS Manager"]
		), mock.patch.object(ask.Access, "side_warehouses", return_value=[]):
			self.assertNotIn("get_item_cost", ask.available_tools("p@example.com"))

	def test_refused_tools_never_run(self):
		cases = {
			"get_top_items": PURCHASER,
			"get_customer_stats": FLOOR,
			"get_item_cost": LINE,
			"get_roster": PURCHASER,
			"get_courier_stats": FLOOR,
			"get_low_stock": NOBODY,
		}
		for name, roles in cases.items():
			with mock.patch.object(ask, "_profile_names", return_value=[]), mock.patch.dict(
				ask.TOOL_FUNCS, {name: mock.Mock(side_effect=AssertionError("ran"))}
			):
				res = ask.run_tool(access(roles, profiles={"Dokki": "D"}), name, {"date_from": "2026-12-01", "item_code": "X"})
			self.assertEqual(res, {"error": "not allowed"}, name)

	def test_system_prompt_lists_tools_and_the_cannot_rule(self):
		text = ask._system_prompt(access(MANAGER), list(ask.TOOL_NAMES), "ar")
		for name in NEW_TOOLS:
			self.assertIn(name, text)
		self.assertIn("«مقدرش»", text)
		self.assertIn("NEVER write «مقدر» alone", text)
		self.assertIn("`truncated: true`", text)


def sql_capture(rows=None):
	"""A stand-in for ``frappe.db`` whose ``sql`` records (query, params) and returns ``rows``."""
	calls = []

	def sql(query, params=None, **kwargs):
		calls.append((query, params))
		return list(rows or [])

	db = SimpleNamespace(
		sql=sql,
		has_column=lambda *a: True,
		get_single_value=lambda *a: None,
		get_value=lambda *a, **k: None,
	)
	return calls, mock.patch.object(ask.frappe, "db", db, create=True)


class TopItemsTests(unittest.TestCase):
	def rows(self, n):
		return [
			{"item_code": f"I{i}", "item_name": f"Item {i}", "uom": "Nos", "total_qty": 100 - i, "total_amount": 1000 + i}
			for i in range(n)
		]

	def run_tool(self, a, args, rows=None, bundles=True):
		with mock.patch.object(ask, "_db_top_items", return_value=rows or []) as q, mock.patch.object(
			ask, "_db_bundle_columns", return_value=bundles
		), mock.patch.object(ask, "_db_bundles_sold", return_value=[]):
			return ask.tool_get_top_items(a, args), q

	def test_ranking_share_and_totals(self):
		rows = [
			{"item_code": "A", "item_name": "Tiramisu Medium", "uom": "Nos", "total_qty": 60, "total_amount": 3000},
			{"item_code": "B", "item_name": "Hazelnut Medium", "uom": "Nos", "total_qty": 40, "total_amount": 6000},
			{"item_code": "R", "item_name": "Refunded only", "uom": "Nos", "total_qty": -2, "total_amount": -90},
		]
		res, q = self.run_tool(access(MANAGER), {"date_from": "2026-12-01", "date_to": "2026-12-02"}, rows)
		self.assertEqual([i["item_code"] for i in res["items"]], ["A", "B"])
		self.assertEqual(res["items"][0]["share_pct"], 60.0)
		self.assertEqual(res["ranked_by"], "qty")
		self.assertEqual(q.call_args[0][3], "qty")
		res, q = self.run_tool(access(MANAGER), {"date_from": "2026-12-01", "by": "amount"}, rows)
		self.assertEqual([i["item_code"] for i in res["items"]], ["B", "A"])
		self.assertAlmostEqual(res["items"][0]["share_pct"], 66.7)
		self.assertEqual(res["total_net_amount"], 9000)
		self.assertEqual(q.call_args[0][3], "amount")

	def test_rows_are_capped(self):
		res, _ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01", "limit": 500}, self.rows(40))
		self.assertEqual(len(res["items"]), ask.MAX_ROWS)
		self.assertEqual(res["distinct_items"], 40)
		self.assertEqual((res["total"], res["truncated"]), (40, True))

	def test_branch_scoping(self):
		a = access(LINE, profiles={"Dokki": "D", "Nasr": "N"})
		_, q = self.run_tool(a, {"date_from": "2026-12-01"})
		self.assertEqual(sorted(q.call_args[0][2]), ["Dokki", "Nasr"])
		_, q = self.run_tool(a, {"date_from": "2026-12-01", "branch": "nasr"})
		self.assertEqual(q.call_args[0][2], ["Nasr"])
		_, q = self.run_tool(access(MANAGER, profiles={"Dokki": "D"}), {"date_from": "2026-12-01"})
		self.assertIsNone(q.call_args[0][2])
		res, q = self.run_tool(a, {"date_from": "2026-12-01", "branch": "Mars"})
		self.assertIn("unknown branch", res["error"])
		q.assert_not_called()
		res, q = self.run_tool(access(LINE, profiles={}), {"date_from": "2026-12-01"})
		self.assertIn("no branch", res["error"])
		q.assert_not_called()

	def test_bad_dates(self):
		res, q = self.run_tool(access(MANAGER), {"date_from": "soon"})
		self.assertIn("error", res)
		q.assert_not_called()

	def test_sql_leaves_bundle_parents_out_and_is_parameterised(self):
		calls, patch = sql_capture()
		with patch:
			ask._db_top_items("2026-12-01", "2026-12-02", ["Dokki"], "amount", True)
			ask._db_top_items("2026-12-01", "2026-12-02", None, "qty", False)
		query, params = calls[0]
		self.assertIn("coalesce(sii.is_bundle_parent, 0) = 0", query)
		self.assertIn("si.pos_profile in %(profiles)s", query)
		self.assertIn("si.docstatus = 1", query)
		self.assertNotIn("is_return", query)  # returns stay in, as negative lines: the totals are net
		self.assertIn("order by total_amount desc", query)
		self.assertEqual(params["profiles"], ("Dokki",))
		self.assertNotIn("Dokki", query)
		query, _ = calls[1]
		self.assertNotIn("is_bundle_parent", query)
		self.assertNotIn("pos_profile", query)
		self.assertIn("order by total_qty desc", query)

	def test_bundles_sold_listed_apart_not_ranked(self):
		with mock.patch.object(ask, "_db_top_items", return_value=self.rows(2)), mock.patch.object(
			ask, "_db_bundle_columns", return_value=True
		), mock.patch.object(
			ask, "_db_bundles_sold", return_value=[{"item_code": "BUN", "item_name": "Trio Box", "bundle_qty": 7}]
		):
			res = ask.tool_get_top_items(access(MANAGER), {"date_from": "2026-12-01"})
		self.assertEqual(res["bundles_sold"], [{"bundle": "Trio Box", "qty": 7.0}])
		self.assertNotIn("BUN", [i["item_code"] for i in res["items"]])

	def test_bundle_children_count_once_and_parent_is_not_double_counted(self):
		# What the SQL leaves after dropping the parent line: only the real items carry qty and money.
		rows = [
			{"item_code": "TIRA-M", "item_name": "Tiramisu Medium", "uom": "Nos", "total_qty": 5, "total_amount": 500},
			{"item_code": "HAZ-M", "item_name": "Hazelnut Medium", "uom": "Nos", "total_qty": 5, "total_amount": 500},
		]
		res, _ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01"}, rows)
		self.assertEqual(res["total_qty"], 10)
		self.assertEqual(res["total_net_amount"], 1000)


class LowStockTests(unittest.TestCase):
	def setUp(self):
		self.today = str(ask.frappe.utils.nowdate())
		p = mock.patch.object(ask, "_db_excluded_warehouses", return_value={"Transit - J"})
		p.start()
		self.addCleanup(p.stop)
		for name in ("_factory_warehouses", "_db_warehouses_like"):
			q = mock.patch.object(ask, name, return_value=[])
			q.start()
			self.addCleanup(q.stop)

	def run_tool(self, a, args, usage=(), bins=(), reorder=(), items=None):
		codes = {u["item_code"] for u in usage} | {r["parent"] for r in reorder}
		items = items or {c: {"name": c, "item_name": f"Name {c}", "stock_uom": "Kg"} for c in codes}
		with mock.patch.object(ask, "_db_usage", return_value=list(usage)) as u, mock.patch.object(
			ask, "_db_bins_of", return_value=list(bins)
		), mock.patch.object(ask, "_db_reorder_levels", return_value=list(reorder)), mock.patch.object(
			ask, "_db_items_by_codes", side_effect=lambda codes: {c: items[c] for c in codes if c in items}
		):
			return ask.tool_get_low_stock(a, args), u

	def test_cover_maths_and_ordering(self):
		usage = [
			{"item_code": "CHEESE", "warehouse": "Raw - J", "used": 28},  # 2 a day
			{"item_code": "CREAM", "warehouse": "Raw - J", "used": 14},  # 1 a day
			{"item_code": "SUGAR", "warehouse": "Raw - J", "used": 14},  # plenty left
		]
		bins = [
			{"item_code": "CHEESE", "warehouse": "Raw - J", "actual_qty": 6},  # 3 days
			{"item_code": "CREAM", "warehouse": "Raw - J", "actual_qty": 2},  # 2 days
			{"item_code": "SUGAR", "warehouse": "Raw - J", "actual_qty": 100},
		]
		res, _ = self.run_tool(access(MANAGER), {}, usage, bins)
		self.assertEqual([i["item_code"] for i in res["items"]], ["CREAM", "CHEESE"])
		cheese = res["items"][1]
		self.assertEqual((cheese["avg_daily"], cheese["cover_days"], cheese["qty"], cheese["uom"]), (2.0, 3.0, 6.0, "Kg"))
		self.assertEqual(res["flagged"], 2)

	def test_cover_threshold_and_window_are_arguments(self):
		usage = [{"item_code": "X", "warehouse": "Raw - J", "used": 70}]  # 5 a day over 14 days
		bins = [{"item_code": "X", "warehouse": "Raw - J", "actual_qty": 20}]  # 4 days
		res, _ = self.run_tool(access(MANAGER), {"cover_days": 3}, usage, bins)
		self.assertEqual(res["items"], [])
		res, u = self.run_tool(access(MANAGER), {"cover_days": 5, "days": 7}, usage, bins)
		self.assertEqual(res["items"][0]["avg_daily"], 10.0)
		self.assertEqual(u.call_args[0][0], str(ask.frappe.utils.add_days(self.today, -7)))

	def test_reorder_level_flags_even_without_usage(self):
		reorder = [{"parent": "LABEL", "warehouse": "Raw - J", "warehouse_reorder_level": 10}]
		bins = [{"item_code": "LABEL", "warehouse": "Raw - J", "actual_qty": 4}]
		res, _ = self.run_tool(access(MANAGER), {}, bins=bins, reorder=reorder)
		self.assertEqual(len(res["items"]), 1)
		row = res["items"][0]
		self.assertTrue(row["below_reorder_level"])
		self.assertIsNone(row["cover_days"])
		self.assertEqual(row["reorder_level"], 10)
		bins[0]["actual_qty"] = 11
		res, _ = self.run_tool(access(MANAGER), {}, bins=bins, reorder=reorder)
		self.assertEqual(res["items"], [])

	def test_negative_stock_is_zero_cover_and_flagged(self):
		usage = [{"item_code": "X", "warehouse": "Raw - J", "used": 14}]
		bins = [{"item_code": "X", "warehouse": "Raw - J", "actual_qty": -3}]
		res, _ = self.run_tool(access(MANAGER), {}, usage, bins)
		self.assertEqual(res["items"][0]["cover_days"], 0.0)
		self.assertTrue(res["items"][0]["negative_stock"])

	def test_transit_and_disabled_items_are_left_out(self):
		usage = [
			{"item_code": "X", "warehouse": "Transit - J", "used": 14},
			{"item_code": "GONE", "warehouse": "Raw - J", "used": 14},
			{"item_code": "X", "warehouse": "Raw - J", "used": 14},
		]
		items = {"X": {"name": "X", "item_name": "X", "stock_uom": "Kg"}}
		res, _ = self.run_tool(access(MANAGER), {}, usage, [], items=items)
		self.assertEqual([(i["item_code"], i["warehouse"]) for i in res["items"]], [("X", "Raw - J")])

	def test_usage_sql_counts_consumption_and_never_transfers(self):
		calls, patch = sql_capture()
		with patch:
			ask._db_usage("2026-11-19", "2026-12-03", ["Raw - J"])
		query, params = calls[0]
		self.assertIn("sle.actual_qty < 0", query)
		self.assertIn("coalesce(sle.is_cancelled, 0) = 0", query)
		self.assertIn("sle.warehouse in %(warehouses)s", query)
		self.assertIn("se.purpose in %(purposes)s", query)
		self.assertEqual(params["warehouses"], ("Raw - J",))
		purposes = set(params["purposes"])
		for transfer in ("Material Transfer", "Send to Warehouse", "Receive at Warehouse", "Material Receipt"):
			self.assertNotIn(transfer, purposes)
		self.assertTrue({"Material Issue", "Manufacture"} <= purposes)
		self.assertIn("Sales Invoice", params["vouchers"])
		self.assertNotIn("Stock Entry", params["vouchers"])
		calls.clear()
		with patch:
			self.assertEqual(ask._db_usage("2026-11-19", "2026-12-03", []), [])
		self.assertEqual(calls, [])  # an empty scope never reaches the database

	def test_scope_branch_user_manager_and_named_warehouse(self):
		a = access(NOBODY, profiles={"Dokki": "Dokki - J"}, sides=["Factory - J"])
		_, u = self.run_tool(a, {})
		self.assertEqual(u.call_args[0][2], ["Dokki - J", "Factory - J"])
		_, u = self.run_tool(access(MANAGER), {})
		self.assertIsNone(u.call_args[0][2])
		with mock.patch.object(ask, "_db_warehouses_like", return_value=["Dokki - J", "Dokki Store - J"]):
			_, u = self.run_tool(a, {"warehouse": "dokki"})
		self.assertEqual(u.call_args[0][2], ["Dokki - J"])  # never wider than the user's scope
		with mock.patch.object(ask, "_db_warehouses_like", return_value=["Mars - J"]):
			res, u = self.run_tool(a, {"warehouse": "mars"})
		self.assertIn("error", res)
		u.assert_not_called()

	def test_factory_only_for_the_briefing(self):
		with mock.patch.object(ask, "_factory_warehouses", return_value=["Raw Material - J", "Finished Goods - J"]):
			_, u = self.run_tool(access(MANAGER), {"factory_only": True})
			self.assertEqual(u.call_args[0][2], ["Raw Material - J", "Finished Goods - J"])
			_, u = self.run_tool(access(NOBODY, profiles={}, sides=["Finished Goods - J"]), {"factory_only": True})
			self.assertEqual(u.call_args[0][2], ["Finished Goods - J"])

	def test_rows_are_capped(self):
		usage = [{"item_code": f"I{i}", "warehouse": "Raw - J", "used": 14} for i in range(30)]
		res, _ = self.run_tool(access(MANAGER), {"limit": 100}, usage, [])
		self.assertEqual(len(res["items"]), ask.MAX_ROWS)
		self.assertEqual(res["flagged"], 30)


	def test_factory_words_resolve_to_the_raw_material_warehouse(self):
		a = access(MANAGER)
		for word in ("factory", "Factory", "المصنع", "مصنع", "raw", "خامات"):
			with mock.patch.object(ask, "_db_warehouses_like", return_value=["Raw Material - J"]) as like, mock.patch.object(
				ask, "_factory_warehouses", return_value=["Finished Goods - J"]
			):
				res, u = self.run_tool(a, {"warehouse": word})
			self.assertNotIn("error", res, word)
			self.assertEqual(u.call_args[0][2], ["Raw Material - J", "Finished Goods - J"], word)
			like.assert_called_once_with("raw material")

	def test_default_is_the_factory_not_the_branches(self):
		with mock.patch.object(ask, "_db_warehouses_like", return_value=["Raw Material - J"]), mock.patch.object(
			ask, "_factory_warehouses", return_value=["Finished Goods - J"]
		):
			_, u = self.run_tool(access(MANAGER, profiles={"Dokki": "Dokki - J"}), {})
			self.assertEqual(u.call_args[0][2], ["Raw Material - J", "Finished Goods - J"])
			# a branch user whose scope holds no factory warehouse keeps their own scope
			_, u = self.run_tool(access(NOBODY, profiles={"Dokki": "Dokki - J"}), {})
			self.assertEqual(u.call_args[0][2], ["Dokki - J"])
			# naming a branch goes to that branch, not the factory
			with mock.patch.object(ask, "_db_warehouses_like", return_value=["Dokki - J"]):
				_, u = self.run_tool(access(MANAGER), {"warehouse": "dokki"})
			self.assertEqual(u.call_args[0][2], ["Dokki - J"])

	def test_factory_word_never_widens_a_branch_users_scope(self):
		a = access(NOBODY, profiles={"Dokki": "Dokki - J"})
		with mock.patch.object(ask, "_db_warehouses_like", return_value=["Raw Material - J"]), mock.patch.object(
			ask, "_factory_warehouses", return_value=[]
		):
			res, u = self.run_tool(a, {"warehouse": "factory"})
		self.assertIn("error", res)
		u.assert_not_called()

	def test_truncated_total(self):
		usage = [{"item_code": f"I{i}", "warehouse": "Raw - J", "used": 14} for i in range(21)]
		res, _ = self.run_tool(access(MANAGER), {"limit": 100}, usage, [])
		self.assertEqual((len(res["items"]), res["total"], res["truncated"]), (ask.MAX_ROWS, 21, True))
		res, _ = self.run_tool(access(MANAGER), {"limit": 100}, usage[:3], [])
		self.assertEqual((res["total"], res["truncated"]), (3, False))


class ItemCostTests(unittest.TestCase):
	def setUp(self):
		self.patches = patch_boms()
		for p in self.patches:
			p.start()
		self.addCleanup(lambda: [p.stop() for p in self.patches])
		self.bins = [
			{"item_code": "CHEESE", "warehouse": "Raw - J", "actual_qty": 5, "valuation_rate": 100},
			{"item_code": "CHEESE", "warehouse": "Dokki - J", "actual_qty": 5, "valuation_rate": 120},
			{"item_code": "CHEESE", "warehouse": "Empty - J", "actual_qty": 0, "valuation_rate": 999},
		]
		self.rates = {
			"CHEESE": {"name": "CHEESE", "valuation_rate": 1, "last_purchase_rate": 1},
			"CREAM": {"name": "CREAM", "valuation_rate": 80, "last_purchase_rate": 70},
			"BISC": {"name": "BISC", "valuation_rate": 0, "last_purchase_rate": 50},
		}
		self.price = {"rate": 20, "price_list": "Standard Selling"}

	def cost(self, a=None, args=None):
		args = args or {"item_code": "TIRA-M", "qty": 10}
		with mock.patch.object(ask, "_db_cost_bins", side_effect=lambda codes, scope: list(self.bins)) as b, mock.patch.object(
			ask, "_db_item_rates", side_effect=lambda codes: {c: self.rates[c] for c in codes if c in self.rates}
		), mock.patch.object(ask, "tool_get_item_price", return_value=self.price):
			self.last_bins = b
			return ask.tool_get_item_cost(a or access(MANAGER), args)

	def test_rate_chain_and_margin_maths(self):
		res = self.cost()
		by = {ln["item_code"]: ln for ln in res["lines"]}
		self.assertEqual(by["CHEESE"]["rate_source"], "bin_valuation")
		self.assertAlmostEqual(by["CHEESE"]["rate"], 110.0)  # weighted over the two warehouses with stock
		self.assertEqual(by["CREAM"]["rate_source"], "item_valuation_rate")
		self.assertEqual(by["BISC"]["rate_source"], "last_purchase_rate")
		# 10 jars: 0.3876 kg cheese * 110 + 0.2584 kg cream * 80 + 0.05 kg biscuit * 50
		self.assertAlmostEqual(res["total_cost"], 65.81, places=2)
		self.assertAlmostEqual(res["unit_cost"], 6.58, places=2)
		self.assertEqual(res["selling_price"], 20.0)
		self.assertAlmostEqual(res["margin"], 13.42, places=2)
		self.assertAlmostEqual(res["margin_pct"], 67.1, places=1)
		self.assertTrue(res["complete"])
		self.assertEqual(res["missing_rates"], [])

	def test_missing_rate_is_flagged_not_hidden(self):
		del self.rates["BISC"]
		res = self.cost()
		self.assertFalse(res["complete"])
		self.assertEqual(res["missing_rates"], ["Biscuit"])
		by = {ln["item_code"]: ln for ln in res["lines"]}
		self.assertIsNone(by["BISC"]["rate"])
		self.assertEqual(by["BISC"]["rate_source"], "missing")
		self.assertAlmostEqual(res["total_cost"], 63.31, places=2)
		self.assertIn("UNDER-stated", res["note"])

	def test_item_with_no_bin_stock_falls_to_item_rate(self):
		self.bins = []
		res = self.cost()
		by = {ln["item_code"]: ln for ln in res["lines"]}
		self.assertEqual(by["CHEESE"]["rate_source"], "item_valuation_rate")
		self.assertEqual(by["CHEESE"]["rate"], 1.0)

	def test_no_price_means_no_margin(self):
		self.price = {"error": "no price"}
		res = self.cost()
		self.assertIsNone(res["selling_price"])
		self.assertIsNone(res["margin"])
		self.assertIsNone(res["margin_pct"])

	def test_errors(self):
		self.assertIn("required", self.cost(args={"item_code": ""})["error"])
		self.assertIn("qty", self.cost(args={"item_code": "TIRA-M", "qty": 0})["error"])
		self.assertEqual(self.cost(args={"item_code": "CHEESE"})["error"], "no default active BOM for this item")

	def test_truncated_recipe_makes_the_cost_incomplete(self):
		real = ask.tool_get_recipe
		with mock.patch.object(ask, "tool_get_recipe", side_effect=lambda a, args: {**real(a, args), "note": "recipe is deeper than 5 levels"}):
			res = self.cost()
		self.assertTrue(res["truncated"])
		self.assertFalse(res["complete"])
		self.assertEqual(res["missing_rates"], [])
		self.assertIn("INCOMPLETE: recipe is deeper than 5 levels", res["note"])
		self.assertFalse(self.cost()["truncated"])

	def test_fifty_leaves_means_possibly_truncated(self):
		leaves = [{"item_code": f"L{i}", "item_name": f"L{i}", "qty": 1, "uom": "Kg"} for i in range(50)]
		with mock.patch.object(ask, "tool_get_recipe", return_value={"item_name": "Big", "bom": "B", "leaves": leaves}), mock.patch.object(
			ask, "_db_cost_bins", return_value=[]
		), mock.patch.object(ask, "_db_item_rates", return_value={f"L{i}": {"valuation_rate": 1} for i in range(50)}), mock.patch.object(
			ask, "tool_get_item_price", return_value={"error": "x"}
		):
			res = ask.tool_get_item_cost(access(MANAGER), {"item_code": "BIG"})
		self.assertTrue(res["truncated"])
		self.assertFalse(res["complete"])

	def test_gate_and_bin_scope(self):
		self.assertEqual(ask.run_tool(access(LINE), "get_item_cost", {"item_code": "TIRA-M"}), {"error": "not allowed"})
		self.assertEqual(ask.run_tool(access(PURCHASER), "get_item_cost", {"item_code": "TIRA-M"}), {"error": "not allowed"})
		self.cost()
		self.assertIsNone(self.last_bins.call_args[0][1])  # a manager's bins are not narrowed


def roster_month(day="2026-12-03"):
	def cell(shift, loc, off=None):
		return {"date": day, "shift_type": shift, "shift_location": loc, "hours": 8.0, "day_off": off}

	cover = {"off_type": "Weekly Off", "covered_by": "E1", "covered_by_name": "Belal", "cover_shift_type": "Morning"}
	return {
		"hrms_available": True,
		"employees": [
			{"employee": "E1", "employee_name": "Belal", "shift_locations": ["Dokki"], "is_courier": False, "days": {day: cell("Morning", "Dokki")}},
			{"employee": "E2", "employee_name": "Omar", "shift_locations": ["Dokki"], "is_courier": True, "days": {day: cell("Evening", "Dokki")}},
			{"employee": "E3", "employee_name": "Sara", "shift_locations": ["Dokki"], "is_courier": False, "days": {day: cell(None, None, cover)}},
			{"employee": "E4", "employee_name": "Nour", "shift_locations": ["Nasr"], "is_courier": False, "days": {day: cell("Morning", "Nasr")}},
			{"employee": "E5", "employee_name": "Free", "shift_locations": ["Nasr"], "is_courier": False, "days": {day: cell(None, None)}},
		],
	}


class RosterTests(unittest.TestCase):
	def run_tool(self, a, args, month=None, checkins=None, checkin_error=None):
		fake = mock.Mock(return_value=month or roster_month())
		with mock.patch.object(ask, "_db_roster_month", fake), mock.patch.object(
			ask, "_db_checkins", side_effect=checkin_error, return_value=checkins if checkins is not None else {}
		) as ci, mock.patch.object(ask, "_db_shift_location", return_value=("Dokki", True)) as loc, mock.patch.object(ask, "_log"):
			return ask.tool_get_roster(a, args), fake, ci, loc

	def test_groups_by_branch_with_off_cover_and_checkins(self):
		checkins = {"E1": {"first_in": "2026-12-03 08:55:00", "last_out": None}}
		res, fake, ci, _ = self.run_tool(access(LINE), {"date": "2026-12-03"}, checkins=checkins)
		self.assertEqual(fake.call_args[0], ("2026-12", None))
		self.assertEqual([b["branch"] for b in res["branches"]], ["Dokki", "Nasr"])
		dokki = res["branches"][0]
		self.assertEqual((dokki["working_count"], dokki["off_count"], dokki["checked_in_count"]), (2, 1, 1))
		belal = next(w for w in dokki["working"] if w["name"] == "Belal")
		self.assertTrue(belal["checked_in"])
		self.assertEqual(belal["first_in"], "08:55")
		omar = next(w for w in dokki["working"] if w["name"] == "Omar")
		self.assertFalse(omar["checked_in"])
		self.assertTrue(omar["courier"])
		self.assertEqual(dokki["off"][0]["covered_by"], "Belal")
		self.assertNotIn("_employee", json.dumps(res))
		self.assertEqual(res["branches"][1]["working_count"], 1)  # "Free" has no shift and no day off: not listed
		self.assertEqual(ci.call_args[0][1], "2026-12-03")

	def test_branch_argument_goes_through_the_roster_screens_own_scope(self):
		res, fake, _, loc = self.run_tool(access(LINE, profiles={"Dokki": "D"}), {"date": "2026-12-03", "branch": "Dokki"})
		self.assertEqual(fake.call_args[0], ("2026-12", "Dokki"))
		self.assertEqual(loc.call_args[0][0], "Dokki")

	def test_unknown_branch(self):
		fake = mock.Mock()
		with mock.patch.object(ask, "_db_roster_month", fake), mock.patch.object(ask, "_db_shift_location", return_value=(None, False)):
			res = ask.tool_get_roster(access(LINE), {"branch": "Mars"})
		self.assertIn("unknown branch", res["error"])
		fake.assert_not_called()

	def test_checkins_are_optional(self):
		res, *_ = self.run_tool(access(LINE), {"date": "2026-12-03"}, checkin_error=RuntimeError("no table"))
		self.assertFalse(res["checkins_available"])
		self.assertIsNone(res["branches"][0]["checked_in_count"])
		self.assertNotIn("checked_in", res["branches"][0]["working"][0])

	def test_no_hrms_and_bad_date(self):
		res, *_ = self.run_tool(access(LINE), {}, month={"hrms_available": False, "notice": "HRMS is not installed"})
		self.assertEqual(res["error"], "HRMS is not installed")
		res, fake, *_ = self.run_tool(access(LINE), {"date": "tomorrow-ish"})
		self.assertIn("error", res)
		fake.assert_not_called()

	def test_gate_refuses_before_any_read(self):
		fake = mock.Mock()
		with mock.patch.object(ask, "_db_roster_month", fake):
			self.assertEqual(ask.run_tool(access(PURCHASER), "get_roster", {}), {"error": "not allowed"})
			self.assertEqual(ask.run_tool(access(FLOOR), "get_roster", {}), {"error": "not allowed"})
		fake.assert_not_called()

	def test_a_permission_error_from_the_roster_gate_is_not_allowed(self):
		with mock.patch.object(ask, "_db_roster_month", side_effect=frappe.PermissionError()):
			self.assertEqual(ask.run_tool(access(LINE), "get_roster", {}), {"error": "not allowed"})

	def test_rows_per_branch_are_capped(self):
		day = "2026-12-03"
		cell = {"shift_type": "Morning", "shift_location": "Dokki", "hours": 8, "day_off": None}
		month = {
			"hrms_available": True,
			"employees": [
				{"employee": f"E{i}", "employee_name": f"P{i}", "shift_locations": ["Dokki"], "days": {day: dict(cell)}}
				for i in range(60)
			],
		}
		res, *_ = self.run_tool(access(LINE), {"date": day}, month=month)
		self.assertEqual(res["branches"][0]["working_count"], 60)
		self.assertEqual(len(res["branches"][0]["working"]), 25)
		self.assertTrue(res["branches"][0]["truncated"])
		self.assertFalse(res["truncated"])

	def test_branch_filter_drops_a_colleague_who_works_elsewhere_that_day(self):
		# Belal is rostered at Dokki most days (so the screen's month filter keeps him) but covers Nasr City today.
		month = roster_month()
		month["employees"][0]["shift_locations"] = ["Dokki", "Nasr City"]
		month["employees"][0]["days"]["2026-12-03"]["shift_location"] = "Nasr City"
		with mock.patch.object(ask, "_db_shift_location", return_value=("dokki", True)):
			fake = mock.Mock(return_value=month)
			with mock.patch.object(ask, "_db_roster_month", fake), mock.patch.object(ask, "_db_checkins", return_value={}):
				res = ask.tool_get_roster(access(LINE), {"date": "2026-12-03", "branch": "Dokki"})
		self.assertEqual([b["branch"] for b in res["branches"]], ["Dokki"])
		names = [w["name"] for w in res["branches"][0]["working"]]
		self.assertNotIn("Belal", names)
		self.assertIn("Omar", names)  # matched case-insensitively ("dokki" vs "Dokki")

	def test_checkin_window_starts_at_four_in_the_morning(self):
		calls, patch = sql_capture()
		with patch:
			ask._db_checkins(["E1"], "2026-12-03")
		query, params = calls[0]
		self.assertIn("time >= %(from_time)s and time < %(to_time)s", query)
		self.assertEqual((params["from_time"], params["to_time"]), ("2026-12-03 04:00:00", "2026-12-04 04:00:00"))


class CourierStatsTests(unittest.TestCase):
	def run_tool(self, a, args, rows=None):
		with mock.patch.object(ask, "_db_courier_rows", return_value=rows or []) as q, mock.patch.object(
			ask, "_db_state_column", return_value="custom_sales_invoice_state"
		):
			return ask.tool_get_courier_stats(a, args), q

	def test_totals_and_ordering(self):
		rows = [
			{"party_type": "Employee", "party": "E2", "courier": "Omar", "assigned": 12, "delivered": 10, "failed": 1, "collected": 2500, "unsettled": 500},
			{"party_type": "Supplier", "party": "S1", "courier": "Fast Co", "assigned": 30, "delivered": 28, "failed": 2, "collected": 9000.5, "unsettled": 0},
		]
		res, q = self.run_tool(access(MANAGER), {"date_from": "2026-12-01", "date_to": "2026-12-03"}, rows)
		self.assertEqual([c["courier"] for c in res["couriers"]], ["Fast Co", "Omar"])
		self.assertEqual(res["total_delivered"], 38)
		self.assertEqual(res["total_failed"], 3)
		self.assertEqual(res["total_collected"], 11500.5)
		self.assertEqual(res["couriers"][1]["unsettled_amount"], 500.0)
		self.assertEqual(q.call_args[0][3], "custom_sales_invoice_state")

	def test_branch_scoping(self):
		a = access(LINE, profiles={"Dokki": "D", "Nasr": "N"})
		_, q = self.run_tool(a, {"date_from": "2026-12-01"})
		self.assertEqual(sorted(q.call_args[0][2]), ["Dokki", "Nasr"])
		_, q = self.run_tool(a, {"date_from": "2026-12-01", "branch": "Dokki"})
		self.assertEqual(q.call_args[0][2], ["Dokki"])
		_, q = self.run_tool(access(MANAGER), {"date_from": "2026-12-01"})
		self.assertIsNone(q.call_args[0][2])
		res, q = self.run_tool(a, {"date_from": "2026-12-01", "branch": "Mars"})
		self.assertIn("unknown branch", res["error"])
		q.assert_not_called()

	def test_gate(self):
		with mock.patch.object(ask, "_db_courier_rows", side_effect=AssertionError("ran")):
			for roles in (PURCHASER, FLOOR, NOBODY):
				res = ask.run_tool(access(roles), "get_courier_stats", {"date_from": "2026-12-01"})
				self.assertEqual(res, {"error": "not allowed"})

	def test_rows_are_capped(self):
		rows = [
			{"party": f"E{i}", "courier": f"C{i}", "assigned": 1, "delivered": i, "failed": 0, "collected": 0, "unsettled": 0}
			for i in range(40)
		]
		res, _ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01"}, rows)
		self.assertEqual(len(res["couriers"]), ask.MAX_ROWS)
		self.assertEqual(res["courier_count"], 40)
		self.assertEqual((res["total"], res["truncated"]), (40, True))

	def test_sql_is_parameterised_and_reads_the_courier_party_and_state(self):
		calls, patch = sql_capture()
		with patch:
			ask._db_courier_rows("2026-12-01", "2026-12-03", ["Dokki"], "custom_sales_invoice_state")
			ask._db_courier_rows("2026-12-01", "2026-12-03", None, None)
		query, params = calls[0]
		self.assertIn("si.custom_courier_party", query)
		self.assertIn("`custom_sales_invoice_state`", query)
		self.assertIn("`tabCourier Transaction`", query)
		self.assertIn("si.is_return = 0", query)
		self.assertIn("si.pos_profile in %(profiles)s", query)
		self.assertEqual(params["profiles"], ("Dokki",))
		self.assertNotIn("Dokki", query)
		self.assertIn("si.custom_delivered_at is not null", calls[1][0])  # a site with no state column


class CustomerStatsTests(unittest.TestCase):
	def run_tool(self, a, args, period=None, first=None):
		with mock.patch.object(ask, "_db_customers_in_period", return_value=period or []) as q, mock.patch.object(
			ask, "_db_first_order_dates", return_value=first or {}
		) as f:
			return ask.tool_get_customer_stats(a, args), q, f

	def period(self):
		return [
			{"customer": "C1", "customer_name": "Mona", "orders": 3, "amount": 900},
			{"customer": "C2", "customer_name": "Hany", "orders": 1, "amount": 1500},
			{"customer": "C3", "customer_name": "Dina", "orders": 2, "amount": 300},
			{"customer": "C4", "customer_name": "Only refunded", "orders": 0, "amount": -50},
		]

	def test_new_vs_returning_and_top_spend(self):
		first = {"C1": "2026-01-10", "C2": "2026-12-02", "C3": "2026-12-01"}
		args = {"date_from": "2026-12-01", "date_to": "2026-12-03", "limit": 2}
		res, q, f = self.run_tool(access(MANAGER), args, self.period(), first)
		self.assertEqual((res["customers"], res["new_customers"], res["returning_customers"]), (3, 2, 1))
		self.assertEqual([c["customer"] for c in res["top_customers"]], ["Hany", "Mona"])
		self.assertTrue(res["top_customers"][0]["is_new"])
		self.assertFalse(res["top_customers"][1]["is_new"])
		self.assertEqual(res["orders"], 6)
		self.assertEqual(res["net_amount"], 2700.0)
		self.assertNotIn("C4", f.call_args[0][0])  # a customer with only returns is not a buyer

	def test_a_first_order_outside_the_period_is_not_new(self):
		res, *_ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01"}, self.period()[:1], {"C1": "2026-12-09"})
		self.assertEqual(res["new_customers"], 0)

	def test_branch_scoping_and_gate(self):
		a = access(LINE, profiles={"Dokki": "D"})
		_, q, _ = self.run_tool(a, {"date_from": "2026-12-01"})
		self.assertEqual(q.call_args[0][2], ["Dokki"])
		_, q, _ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01"})
		self.assertIsNone(q.call_args[0][2])
		res, q, _ = self.run_tool(a, {"date_from": "2026-12-01", "branch": "Mars"})
		self.assertIn("unknown branch", res["error"])
		q.assert_not_called()
		res, q, _ = self.run_tool(access(LINE, profiles={}), {"date_from": "2026-12-01"})
		self.assertIn("no branch", res["error"])
		for roles in (PURCHASER, FLOOR):
			res = ask.run_tool(access(roles), "get_customer_stats", {"date_from": "2026-12-01"})
			self.assertEqual(res, {"error": "not allowed"})

	def test_top_rows_are_capped(self):
		period = [{"customer": f"C{i}", "customer_name": f"N{i}", "orders": 1, "amount": i} for i in range(50)]
		res, *_ = self.run_tool(access(MANAGER), {"date_from": "2026-12-01", "limit": 99}, period)
		self.assertEqual(len(res["top_customers"]), ask.MAX_ROWS)
		self.assertEqual(res["customers"], 50)
		self.assertEqual((res["total"], res["truncated"]), (50, True))

	def test_sql_is_parameterised_and_first_order_is_global(self):
		calls, patch = sql_capture([{"customer": "C1", "first_date": "2026-01-02"}])
		with patch:
			ask._db_customers_in_period("2026-12-01", "2026-12-03", ["Dokki"])
			got = ask._db_first_order_dates(["C1"])
		query, params = calls[0]
		self.assertIn("pos_profile in %(profiles)s", query)
		self.assertEqual(params["profiles"], ("Dokki",))
		self.assertIn("docstatus = 1", query)
		first_query, first_params = calls[1]
		self.assertNotIn("pos_profile", first_query)
		self.assertIn("is_return = 0", first_query)
		self.assertEqual(first_params["customers"], ("C1",))
		self.assertEqual(got, {"C1": "2026-01-02"})


class V4SummaryTests(unittest.TestCase):
	def test_summaries_are_one_line_each(self):
		results = {
			"get_top_items": {"items": [{"item_name": "Tiramisu Medium"}], "date_from": "a", "date_to": "b"},
			"get_low_stock": {"flagged": 3},
			"get_item_cost": {"item_name": "Tiramisu", "unit_cost": 6.58, "missing_rates": ["x"]},
			"get_roster": {"date": "2026-12-03", "branches": [{"working_count": 4}]},
			"get_courier_stats": {"date_from": "a", "date_to": "b", "total_delivered": 9},
			"get_customer_stats": {"date_from": "a", "date_to": "b", "customers": 5, "new_customers": 2},
		}
		for name, res in results.items():
			text = ask.summarize_call(name, {}, res)
			self.assertTrue(text and text != name and "\n" not in text, name)
		self.assertIn("ناقص أسعار", ask.summarize_call("get_item_cost", {}, results["get_item_cost"]))
		self.assertEqual(ask.summarize_call("get_low_stock", {}, {"error": "not allowed"}), "get_low_stock: not allowed")

	def test_new_tools_are_offered_to_the_model_with_tool_choice_auto(self):
		client = FakeClient([response([text_block(FINAL)])])
		with fake_anthropic(client):
			ask._run_loop("k", "m", access(MANAGER), list(ask.TOOL_NAMES), "ايه اللي بيخلص", "ar", None)
		tools_sent = [t["name"] for t in client.calls[0]["tools"]]
		for name in NEW_TOOLS:
			self.assertIn(name, tools_sent)
		self.assertEqual(client.calls[0]["tool_choice"], {"type": "auto"})


# ── version 5 tools ─────────────────────────────────────────────────────────────────────────────

V5_TOOLS = ("get_where_used", "convert_units")

# Biscuit: a 13.674 Kg batch recipe (qty is per ONE run); Jar: 0.0646 Kg of biscuit per jar.
V5_ITEMS = {
	"BISC-MIX": {"name": "BISC-MIX", "item_name": "Butter Biscuit", "stock_uom": "Kg"},
	"BUTTER": {"name": "BUTTER", "item_name": "Butter", "stock_uom": "Kg"},
	"JAR-A": {"name": "JAR-A", "item_name": "Jar A", "stock_uom": "Nos"},
	"JAR-B": {"name": "JAR-B", "item_name": "Jar B", "stock_uom": "Nos"},
}
V5_BOMS = {
	"BISC-MIX": {"name": "BOM-BM", "quantity": 13.674, "uom": "Kg", "is_phantom": False},
	"JAR-A": {"name": "BOM-JA", "quantity": 1.0, "uom": "Nos", "is_phantom": False},
	"JAR-B": {"name": "BOM-JB", "quantity": 1.0, "uom": "Nos", "is_phantom": False},
}


def v5_line(parent, code, qty, idx=1):
	return {
		"parent": parent, "item_code": code, "item_name": V5_ITEMS[code]["item_name"], "qty": qty, "uom": "Kg",
		"stock_qty": qty, "stock_uom": "Kg", "conversion_factor": 1, "idx": idx,
	}


V5_LINES = [
	v5_line("BOM-BM", "BUTTER", 4.5),
	v5_line("BOM-JA", "BISC-MIX", 0.05),
	v5_line("BOM-JB", "BISC-MIX", 0.1),
]


def fake_units(factors=None, whole=(), bom=None):
	"""A stand-in for assistant_units: ``factors`` = {(item, spoken lower): (uom, factor)}."""
	factors = factors or {}
	units = mock.Mock()

	def resolve(code, spoken):
		if not spoken:
			return {"uom": ITEM_STOCK.get(code, "Kg"), "factor": 1.0, "how": "exact"}
		hit = factors.get((code, str(spoken).lower()))
		return {"uom": hit[0], "factor": hit[1], "how": hit[2] if len(hit) > 2 else "item"} if hit else None

	units.resolve_uom.side_effect = resolve
	units.is_whole.side_effect = lambda u: str(u).lower() in {w.lower() for w in whole}
	units.bom_batch.side_effect = lambda code: bom(code) if bom else None
	return units


ITEM_STOCK = {"BUTTER": "Kg", "BISC-MIX": "Kg", "JAR-A": "Nos"}


def patch_v5(units=None):
	def default_boms(codes):
		return {c: V5_BOMS[c] for c in codes if c in V5_BOMS}

	def items(codes):
		return {c: V5_ITEMS[c] for c in codes if c in V5_ITEMS}

	def parents_using(code):
		out = []
		for ln in V5_LINES:
			if ln["item_code"] == code:
				bom = next(b for b in V5_BOMS.values() if b["name"] == ln["parent"])
				item = next(k for k, b in V5_BOMS.items() if b is bom)
				out.append({**ln, "bom": bom["name"], "parent_item": item, "bom_quantity": bom["quantity"], "bom_uom": bom["uom"]})
		return out

	patches = [
		mock.patch.object(ask, "_db_default_boms", side_effect=default_boms),
		mock.patch.object(ask, "_db_bom_lines", side_effect=lambda names: [x for x in V5_LINES if x["parent"] in names]),
		mock.patch.object(ask, "_db_items_by_codes", side_effect=items),
		mock.patch.object(ask, "_db_parents_using", side_effect=parents_using),
		mock.patch.object(ask, "_units", return_value=units or fake_units()),
	]
	return patches


class V5Base(unittest.TestCase):
	units = None

	def setUp(self):
		self.patches = patch_v5(self.units)
		for p in self.patches:
			p.start()
		self.addCleanup(lambda: [p.stop() for p in self.patches])
		self.a = access(MANAGER)


class V5RecipeBatchTests(V5Base):
	def test_batches_multiply_the_yield(self):
		res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 2, "explode": False})
		self.assertAlmostEqual(res["for_qty"], 27.348, places=6)
		self.assertEqual(res["batches"], 2.0)
		self.assertEqual(res["bom_yield"], 13.674)
		self.assertEqual(res["bom_uom"], "Kg")
		self.assertTrue(res["is_batch"])
		self.assertAlmostEqual(res["lines"][0]["qty"], 9.0, places=6)

	def test_one_batch_default_matches_bom_lines(self):
		res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 1})
		self.assertAlmostEqual(res["lines"][0]["qty"], 4.5, places=6)
		self.assertAlmostEqual(res["leaves"][0]["qty"], 4.5, places=6)

	def test_qty_derives_batches(self):
		res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "qty": 6.837})
		self.assertAlmostEqual(res["batches"], 0.5, places=6)
		self.assertAlmostEqual(res["lines"][0]["qty"], 2.25, places=6)

	def test_batches_wins_over_qty(self):
		res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 1, "qty": 99, "explode": False})
		self.assertAlmostEqual(res["for_qty"], 13.674, places=6)

	def test_jar_is_not_a_batch(self):
		res = ask.tool_get_recipe(self.a, {"item_code": "JAR-A", "qty": 10, "explode": False})
		self.assertFalse(res["is_batch"])
		self.assertEqual(res["batches"], 10.0)
		self.assertAlmostEqual(res["lines"][0]["qty"], 0.5, places=6)

	def test_bad_batches(self):
		self.assertIn("error", ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": -2}))
		# 0 / null mean "not given": the recipe of one unit, not an error
		self.assertNotIn("error", ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 0, "qty": 1}))
		self.assertNotIn("error", ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": None, "qty": 1}))
		self.assertIn("error", ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 10**9}))

	def test_bom_uom_differs_from_stock_uom_uses_converted_yield(self):
		units = fake_units(bom=lambda c: {"bom_uom": "Gram", "stock_uom": "Kg", "batch_stock_qty": 2.0, "batch_qty": 2000})
		with mock.patch.object(ask, "_units", return_value=units):
			res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 3, "explode": False})
		self.assertAlmostEqual(res["for_qty"], 6.0, places=6)
		self.assertEqual(res["yield_in_stock_uom"], 2.0)

	def test_units_service_failure_falls_back_to_raw_yield(self):
		units = fake_units()
		units.bom_batch.side_effect = RuntimeError("down")
		with mock.patch.object(ask, "_units", return_value=units), mock.patch.object(ask, "_log"):
			res = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 2, "explode": False})
		self.assertAlmostEqual(res["for_qty"], 27.348, places=6)

	def test_butter_for_two_batches_and_how_many_batches_butter_covers(self):
		two = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 2})
		butter = next(x["qty"] for x in two["leaves"] if x["item_code"] == "BUTTER")
		self.assertAlmostEqual(butter, 9.0, places=6)
		one = ask.tool_get_recipe(self.a, {"item_code": "BISC-MIX", "batches": 1})
		per_batch = next(x["qty"] for x in one["leaves"] if x["item_code"] == "BUTTER")
		self.assertEqual(ask.calculate(f"floor(20 / {per_batch})")["result"], 4)

	def test_schema_offers_batches(self):
		self.assertIn("batches", ask.TOOL_DEFS["get_recipe"]["input_schema"]["properties"])

	def test_find_items_shows_the_yield(self):
		with mock.patch.object(ask, "_db_aliases", return_value=[]), mock.patch.object(
			ask, "_db_items_like", return_value=[V5_ITEMS["BISC-MIX"], V5_ITEMS["BUTTER"]]
		):
			res = ask.tool_find_items(self.a, {"query": "biscuit"})
		by = {i["code"]: i for i in res["items"]}
		self.assertEqual(by["BISC-MIX"]["bom_yield"], 13.674)
		self.assertEqual(by["BISC-MIX"]["bom_uom"], "Kg")
		self.assertNotIn("bom_yield", by["BUTTER"])


class V5WhereUsedTests(V5Base):
	def test_mix_per_jar_and_jars_per_batch(self):
		res = ask.tool_get_where_used(self.a, {"item_code": "BISC-MIX"})
		by = {r["parent_code"]: r for r in res["used_in"]}
		self.assertEqual(res["total"], 2)
		self.assertFalse(res["truncated"])
		self.assertEqual(res["batch_yield"], 13.674)
		self.assertAlmostEqual(by["JAR-A"]["qty_per_unit"], 0.05, places=6)
		self.assertAlmostEqual(by["JAR-A"]["parents_per_batch"], 273.48, places=4)
		self.assertAlmostEqual(by["JAR-B"]["parents_per_batch"], 136.74, places=4)
		self.assertEqual(by["JAR-A"]["parent_uom"], "Nos")

	def test_ingredient_without_own_recipe_has_no_batch_figures(self):
		res = ask.tool_get_where_used(self.a, {"item_code": "BUTTER"})
		self.assertEqual(res["used_in"][0]["parent_code"], "BISC-MIX")
		self.assertNotIn("parents_per_batch", res["used_in"][0])
		self.assertNotIn("batch_yield", res)

	def test_parent_run_qty_is_divided_by_parent_yield(self):
		# the biscuit BOM makes 13.674 Kg from 4.5 Kg butter: 0.329 Kg butter per Kg of biscuit
		res = ask.tool_get_where_used(self.a, {"item_code": "BUTTER"})
		self.assertAlmostEqual(res["used_in"][0]["qty_per_unit"], 4.5 / 13.674, places=5)
		self.assertEqual(res["used_in"][0]["qty_per_run"], 4.5)

	def test_rows_are_capped_with_total(self):
		many = [
			{"parent": "BOM-X", "parent_item": f"J{i}", "qty": 1, "uom": "Kg", "stock_qty": 1, "stock_uom": "Kg",
			 "conversion_factor": 1, "bom": "BOM-X", "bom_quantity": 1, "bom_uom": "Nos"}
			for i in range(ask.MAX_ROWS + 6)
		]
		items = {f"J{i}": {"name": f"J{i}", "item_name": f"Jar {i}", "stock_uom": "Nos"} for i in range(len(many))}
		items["BUTTER"] = V5_ITEMS["BUTTER"]
		with mock.patch.object(ask, "_db_parents_using", return_value=many), mock.patch.object(
			ask, "_db_items_by_codes", side_effect=lambda codes: {c: items[c] for c in codes if c in items}
		):
			res = ask.tool_get_where_used(self.a, {"item_code": "BUTTER"})
		self.assertEqual(len(res["used_in"]), ask.MAX_ROWS)
		self.assertEqual(res["total"], ask.MAX_ROWS + 6)
		self.assertTrue(res["truncated"])
		self.assertLess(len(ask.cap_result(res)), ask.TOOL_RESULT_CHARS + 1)

	def test_errors(self):
		self.assertIn("error", ask.tool_get_where_used(self.a, {}))
		self.assertEqual(ask.tool_get_where_used(self.a, {"item_code": "NOPE"})["error"], "item not found")

	def test_nothing_uses_it(self):
		with mock.patch.object(ask, "_db_parents_using", return_value=[]):
			res = ask.tool_get_where_used(self.a, {"item_code": "JAR-A"})
		self.assertEqual(res["used_in"], [])
		self.assertEqual(res["total"], 0)

	def test_gate_is_the_recipe_gate(self):
		for roles, ok in ((MANAGER, True), (FLOOR, True), (PURCHASER, True), (LINE, False), (POS_USER, False), (NOBODY, False)):
			self.assertEqual(access(roles, profiles={"D": "D"}).allows("get_where_used"), ok, roles)
		with mock.patch.dict(ask.TOOL_FUNCS, {"get_where_used": mock.Mock(side_effect=AssertionError("ran"))}):
			self.assertEqual(ask.run_tool(access(NOBODY), "get_where_used", {"item_code": "X"}), {"error": "not allowed"})


class V5ConvertTests(V5Base):
	units = fake_units(
		{
			("BUTTER", "carton"): ("Carton 10 Kg", 10.0, "item"),
			("BUTTER", "gram"): ("Gram", 0.001, "global"),
			("BUTTER", "kg"): ("Kg", 1.0, "exact"),
			("JAR-A", "box"): ("Box", 12.0, "item"),
			("JAR-A", "nos"): ("Nos", 1.0, "exact"),
		},
		whole=("Nos", "Box"),
	)

	def conv(self, code, qty, f, t):
		return ask.tool_convert_units(self.a, {"item_code": code, "qty": qty, "from_uom": f, "to_uom": t})

	def test_carton_to_kg(self):
		res = self.conv("BUTTER", 3, "carton", "kg")
		self.assertEqual(res["result"], 30.0)
		self.assertEqual(res["stock_qty"], 30.0)
		self.assertEqual(res["from_uom"], "Carton 10 Kg")
		self.assertEqual(res["stock_uom"], "Kg")

	def test_kg_to_carton_both_directions(self):
		self.assertEqual(self.conv("BUTTER", 25, "kg", "carton")["result"], 2.5)

	def test_gram_to_kg_flags_a_global_match(self):
		res = self.conv("BUTTER", 500, "gram", "kg")
		self.assertEqual(res["result"], 0.5)
		self.assertIn("note", res)

	def test_whole_unit_gets_rounding_hints(self):
		res = self.conv("JAR-A", 30, "nos", "box")
		self.assertEqual(res["result"], 2.5)
		self.assertEqual((res["rounded_up"], res["rounded_down"]), (3, 2))

	def test_unknown_unit_is_an_error_with_a_hint(self):
		res = self.conv("BUTTER", 3, "شيكارة", "kg")
		self.assertIn("not set up", res["error"])
		self.assertIn("hint", res)
		self.assertNotIn("result", res)
		self.assertIn("not set up", self.conv("BUTTER", 3, "kg", "bag")["error"])

	def test_validation(self):
		self.assertIn("error", ask.tool_convert_units(self.a, {"qty": 1, "from_uom": "kg", "to_uom": "gram"}))
		self.assertIn("error", ask.tool_convert_units(self.a, {"item_code": "BUTTER", "from_uom": "kg", "to_uom": "gram"}))
		self.assertEqual(self.conv("NOPE", 1, "kg", "gram")["error"], "item not found")
		self.assertIn("error", self.conv("BUTTER", -1, "kg", "gram"))

	def test_gate_follows_stock_and_never_runs_blocked(self):
		self.assertTrue(access(POS_USER).allows("convert_units"))
		self.assertTrue(access(FLOOR).allows("convert_units"))
		self.assertFalse(access(NOBODY).allows("convert_units"))
		with mock.patch.dict(ask.TOOL_FUNCS, {"convert_units": mock.Mock(side_effect=AssertionError("ran"))}):
			self.assertEqual(ask.run_tool(access(NOBODY), "convert_units", {"item_code": "X"}), {"error": "not allowed"})


class V5StockUomTests(V5Base):
	units = V5ConvertTests.units

	def stock(self, **args):
		rows = [{"warehouse": "A", "actual_qty": 25.0}, {"warehouse": "B", "actual_qty": 5.0}]
		with mock.patch.object(ask, "_db_bins", return_value=rows):
			return ask.tool_get_stock(self.a, {"item_code": "BUTTER", **args})

	def test_qty_in_uom(self):
		res = self.stock(uom="carton")
		self.assertEqual(res["total"], 30.0)
		self.assertEqual(res["qty_in_uom"], 3.0)
		self.assertEqual(res["in_uom"], {"uom": "Carton 10 Kg", "factor": 10.0})
		self.assertEqual(res["rows"][0]["qty_in_uom"], 2.5)

	def test_unknown_uom_keeps_stock_answer(self):
		res = self.stock(uom="bag")
		self.assertIn("uom_error", res)
		self.assertEqual(res["total"], 30.0)
		self.assertNotIn("qty_in_uom", res)

	def test_without_uom_nothing_changes(self):
		res = self.stock()
		self.assertNotIn("in_uom", res)
		self.assertNotIn("uom_error", res)


class V5WiringTests(unittest.TestCase):
	def test_every_new_tool_is_wired(self):
		for name in V5_TOOLS:
			self.assertIn(name, ask.TOOL_NAMES)
			self.assertEqual(ask.TOOL_DEFS[name]["input_schema"]["type"], "object")
		self.assertEqual(set(ask.TOOL_FUNCS), set(ask.TOOL_NAMES))
		self.assertEqual(set(ask.TOOL_DEFS), set(ask.TOOL_NAMES))
		self.assertEqual(ask.TOOL_NAMES[-1], "calculate")

	def test_manager_gets_them(self):
		for name in V5_TOOLS:
			self.assertTrue(access(MANAGER).allows(name))

	def test_prompt_teaches_batches_and_lists_tools(self):
		text = ask._system_prompt(access(MANAGER), list(ask.TOOL_NAMES), "ar")
		for name in V5_TOOLS:
			self.assertIn(name, text)
		self.assertIn("ONE batch", text)
		self.assertIn("batches", text)
		self.assertIn("تكفي كام ضربة بسكويت", text)
		self.assertIn("الضربة بتطلع كام برطمان", text)
		self.assertNotIn("A recipe quantity is per ONE finished unit", text)

	def test_summaries(self):
		self.assertTrue(ask.summarize_call("get_where_used", {}, {"item_name": "Mix", "total": 2}))
		text = ask.summarize_call("convert_units", {}, {"qty": 3, "from_uom": "carton", "result": 30, "to_uom": "Kg"})
		self.assertIn("30", text)
		self.assertNotIn("\n", text)
		self.assertEqual(ask.summarize_call("convert_units", {}, {"error": "x"}), "convert_units: x")
		self.assertIn("ضربة", ask.summarize_call("get_recipe", {}, {"item_name": "B", "for_qty": 27.348, "batches": 2, "lines": []}))

	def test_new_tools_offered_to_the_model(self):
		client = FakeClient([response([text_block(FINAL)])])
		with fake_anthropic(client):
			ask._run_loop("k", "m", access(MANAGER), list(ask.TOOL_NAMES), "الضربة بتطلع كام", "ar", None)
		sent = [t["name"] for t in client.calls[0]["tools"]]
		for name in V5_TOOLS:
			self.assertIn(name, sent)


# ── version 7: task board tools ─────────────────────────────────────────────────────────────────

V7_TOOLS = ("get_tasks", "get_task_detail")


def card(name, title, status="To Do", who="ahmed@x.com", whoname="Ahmed", due=None, overdue=False, done=0, total=0):
	return {
		"name": name, "title": title, "status": status, "priority": "Normal", "assigned_to": who,
		"assigned_to_name": whoname, "due_date": due, "is_overdue": overdue,
		"subtasks_done": done, "subtasks_total": total,
	}


BOARD = {
	"columns": {
		"To Do": [card("T-1", "Fix freezer", due="2026-12-10"), card("T-2", "Order cups", who="mona@x.com", whoname="Mona")],
		"In Progress": [card("T-3", "Clean oven", "In Progress", due="2026-12-01", overdue=True, done=1, total=3)],
		"In Review": [],
		"Done": [card("T-4", "Old thing", "Done")],
	},
	"counts": {},
}


def task_payload():
	return {
		"task": {**card("T-1", "Fix freezer", "In Progress", due="2026-12-02", overdue=True), "description": "  the   freezer\nis warm ", "branch": "Dokki", "started_on": "2026-12-01", "created_by": "boss", "created_by_name": "Boss"},
		"subtasks": [
			{"id": "s1", "title": "Call tech", "assigned_to_name": "Ahmed", "is_done": True, "due_date": None, "is_overdue": False},
			{"id": "s2", "title": "Buy part", "assigned_to_name": None, "is_done": False, "due_date": "2026-12-01", "is_overdue": True},
		],
		"entries": [{"kind": "Log", "author": "a", "author_name": f"U{i}", "content": f"note {i}", "creation": f"2026-12-0{i + 1}", "event": None} for i in range(7)],
	}


class V7TaskTests(unittest.TestCase):
	def setUp(self):
		self.api = mock.Mock()
		self.api.get_board.return_value = BOARD
		self.api.get_task.return_value = task_payload()
		p = mock.patch.object(ask, "_tasks_api", return_value=self.api)
		p.start()
		self.addCleanup(p.stop)
		self.a = access(LINE, profiles={"D": "D"})

	def test_overdue_first_and_counts(self):
		res = ask.tool_get_tasks(self.a, {})
		self.assertEqual([t["name"] for t in res["tasks"]], ["T-3", "T-1", "T-4", "T-2"])
		self.assertEqual(res["total"], 4)
		self.assertEqual(res["overdue"], 1)
		self.assertEqual(res["by_status"], {"In Progress": 1, "To Do": 2, "Done": 1})
		self.assertEqual(res["tasks"][0]["subtasks_total"], 3)
		self.assertFalse(res["truncated"])

	def test_overdue_only_and_search_go_to_the_board(self):
		ask.tool_get_tasks(self.a, {"overdue_only": True, "search": "freezer"})
		kw = self.api.get_board.call_args.kwargs
		self.assertEqual((kw["overdue_only"], kw["search"], kw["view"]), (1, "freezer", "all"))
		self.assertNotIn("assigned_to", kw)

	def test_assignee_by_name_is_matched_here_by_email_goes_to_the_board(self):
		res = ask.tool_get_tasks(self.a, {"assigned_to": "mon"})
		self.assertEqual([t["name"] for t in res["tasks"]], ["T-2"])
		ask.tool_get_tasks(self.a, {"assigned_to": "ahmed@x.com"})
		self.assertEqual(self.api.get_board.call_args.kwargs["assigned_to"], "ahmed@x.com")

	def test_status_filter(self):
		res = ask.tool_get_tasks(self.a, {"status": "in progress"})
		self.assertEqual([t["name"] for t in res["tasks"]], ["T-3"])
		self.assertIn("error", ask.tool_get_tasks(self.a, {"status": "Nope"}))

	def test_limit_caps_rows(self):
		self.api.get_board.return_value = {"columns": {"To Do": [card(f"T{i}", f"t{i}") for i in range(30)]}}
		res = ask.tool_get_tasks(self.a, {"limit": 100})
		self.assertEqual(len(res["tasks"]), 20)
		self.assertEqual(res["total"], 30)
		self.assertTrue(res["truncated"])
		self.assertLessEqual(len(ask.cap_result(res)), ask.TOOL_RESULT_CHARS)

	def test_detail_last_five_entries_and_subtasks(self):
		res = ask.tool_get_task_detail(self.a, {"name": "T-1"})
		self.assertEqual(res["status"], "In Progress")
		self.assertEqual(res["description"], "the freezer is warm")
		self.assertEqual(res["entries_total"], 7)
		self.assertEqual([e["text"] for e in res["last_entries"]], [f"note {i}" for i in range(2, 7)])
		self.assertEqual((res["subtasks_done"], res["subtasks_total"]), (1, 2))
		self.assertTrue(res["subtasks"][1]["overdue"])
		self.assertEqual(res["assignee"], "Ahmed")

	def test_detail_errors(self):
		self.assertIn("error", ask.tool_get_task_detail(self.a, {}))
		class DoesNotExistError(Exception):
			pass
		self.api.get_task.side_effect = DoesNotExistError()
		self.assertEqual(ask.tool_get_task_detail(self.a, {"name": "X"})["error"], "task not found")

	def test_board_permission_error_becomes_not_allowed(self):
		self.api.get_board.side_effect = frappe.PermissionError()
		self.api.get_task.side_effect = frappe.PermissionError()
		self.assertEqual(ask.run_tool(access(MANAGER), "get_tasks", {}), {"error": "not allowed"})
		self.assertEqual(ask.run_tool(access(MANAGER), "get_task_detail", {"name": "T-1"}), {"error": "not allowed"})

	def test_gate_and_refusal_never_calls_the_board(self):
		for roles, ok in ((MANAGER, True), (LINE, True), (PURCHASER, False), (FLOOR, False), (POS_USER, False), (NOBODY, False)):
			a = access(roles, profiles={"D": "D"})
			for name in V7_TOOLS:
				self.assertEqual(a.allows(name), ok, (roles, name))
		with mock.patch.object(ask.Access, "board", new_callable=mock.PropertyMock, return_value=False):
			self.assertEqual(ask.run_tool(access(MANAGER), "get_tasks", {}), {"error": "not allowed"})
		self.api.get_board.assert_not_called()

	def test_full_access_user_outside_the_roles_is_allowed(self):
		with mock.patch("jarz_pos.services.task_board.get_full_access_users", return_value=["someone@example.com"]):
			self.assertTrue(access(NOBODY).allows("get_tasks"))

	def test_wiring_prompt_and_summaries(self):
		for name in V7_TOOLS:
			self.assertIn(name, ask.TOOL_NAMES)
		self.assertEqual(set(ask.TOOL_FUNCS), set(ask.TOOL_NAMES))
		self.assertEqual(set(ask.TOOL_DEFS), set(ask.TOOL_NAMES))
		text = ask._system_prompt(access(MANAGER), list(ask.TOOL_NAMES), "ar")
		self.assertIn("التاسكات المتأخرة", text)
		self.assertIn("get_task_detail", text)
		self.assertIn("4", ask.summarize_call("get_tasks", {}, {"total": 4, "overdue": 1}))
		self.assertNotIn("\n", ask.summarize_call("get_task_detail", {}, {"title": "x", "status": "Done"}))


# ── owner loans (feature owner-loans) ──────────────────────────────────────


class OwnerLoansToolTests(unittest.TestCase):
	"""``get_owner_loans`` is for the listed recorders only: no role opens it."""

	def test_a_manager_who_is_not_a_recorder_is_not_offered_it(self):
		with mock.patch.object(ask.owner_loans, "is_recorder", return_value=False):
			a = access(MANAGER)
			self.assertFalse(a.allows("get_owner_loans"))
			self.assertEqual(ask.run_tool(a, "get_owner_loans", {}), {"error": "not allowed"})

	def test_a_recorder_is_offered_it_and_the_gate_asks_about_that_user(self):
		with mock.patch.object(ask.owner_loans, "is_recorder", return_value=True) as gate:
			a = access(NOBODY)
			self.assertTrue(a.allows("get_owner_loans"))
		gate.assert_called_with("someone@example.com")

	def test_the_gate_fails_closed(self):
		with (
			mock.patch.object(ask.owner_loans, "is_recorder", side_effect=RuntimeError("db down")),
			mock.patch.object(ask, "_log"),
		):
			self.assertFalse(access(MANAGER).allows("get_owner_loans"))

	def test_a_blocked_call_never_runs_the_tool(self):
		with (
			mock.patch.object(ask.owner_loans, "is_recorder", return_value=False),
			mock.patch.dict(ask.TOOL_FUNCS, {"get_owner_loans": mock.Mock(side_effect=AssertionError("ran"))}),
		):
			self.assertEqual(ask.run_tool(access(MANAGER), "get_owner_loans", {}), {"error": "not allowed"})

	def test_the_tool_returns_balances_and_the_latest_rows(self):
		rows = [
			{"posting_date": "2026-12-05", "term": "short", "kind": "repayment", "borrowed": 0.0, "repaid": 400.0, "remarks": "back"},
			{"posting_date": "2026-12-04", "term": "long", "kind": "purchase", "borrowed": 114.0, "repaid": 0.0, "remarks": "milk"},
		]
		options = [
			{"term": "short", "balance": 600.0},
			{"term": "long", "balance": 114.0},
		]
		with (
			mock.patch.object(ask.owner_loans, "is_recorder", return_value=True),
			mock.patch.object(ask.owner_loans, "require_recorder"),
			mock.patch.object(ask.owner_loans, "lender_names", return_value=("Abdelrahman", "عبدالرحمن")),
			mock.patch.object(ask.owner_loans, "payment_options", return_value=options),
			mock.patch("jarz_pos.api.owner_loans.statement_rows", return_value=(rows, 12)),
		):
			out = ask.run_tool(access(NOBODY), "get_owner_loans", {})
		self.assertEqual(
			(out["lender"], out["short_term_owed"], out["long_term_owed"], out["total_owed"]),
			("Abdelrahman", 600.0, 114.0, 714.0),
		)
		self.assertEqual(out["movements_total"], 12)
		self.assertEqual(out["recent"][0], {"date": "2026-12-05", "term": "short", "kind": "repayment", "borrowed": 0.0, "repaid": 400.0, "note": "back"})

	def test_the_tool_itself_refuses_a_non_recorder_even_if_called_directly(self):
		with (
			mock.patch.object(ask.owner_loans, "require_recorder", side_effect=frappe.PermissionError),
			mock.patch("jarz_pos.api.owner_loans.statement_rows") as rows,
		):
			with self.assertRaises(frappe.PermissionError):
				ask.tool_get_owner_loans(access(MANAGER), {})
		rows.assert_not_called()

	def test_it_is_defined_and_summarised_in_both_languages(self):
		self.assertIn("get_owner_loans", ask.TOOL_DEFS)
		self.assertIn("get_owner_loans", ask.TOOL_FUNCS)
		self.assertEqual(ask.TOOL_NAMES[-1], "calculate")
		result = {"lender": "Abdelrahman", "total_owed": 714.0}
		self.assertIn("714", ask.summarize_call("get_owner_loans", {}, result))
		self.assertIn("714", ask._summarize_call_en("get_owner_loans", {}, result))
