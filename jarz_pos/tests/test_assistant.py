"""Jarz Staff Assistant -- mocked, no site, no network.

Pins: the schema is valid for Anthropic structured outputs, the model output is
never trusted (unknown item / supplier / reason become null with a warning),
alias normalisation, the bootstrap gates, the confirm dispatch per kind (right
arguments, idempotent purchase, a Confirmed request never posts twice, an
endpoint error marks Failed) and the Arabic stock answer.

Plain ``unittest.TestCase``; a stub ``frappe`` is registered when frappe is not
installed.
"""

import datetime
import sys
import types
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

try:  # pragma: no cover - depends on the environment
	import frappe
except ImportError:  # pragma: no cover
	frappe = types.ModuleType("frappe")
	frappe.whitelist = lambda *a, **k: (a[0] if a and callable(a[0]) else (lambda fn: fn))
	frappe._ = lambda m: m
	frappe.local = SimpleNamespace()
	frappe.session = SimpleNamespace(user="Guest")
	frappe.db = SimpleNamespace()
	frappe.log_error = lambda *a, **k: None
	frappe.get_traceback = lambda *a, **k: ""
	sys.modules["frappe"] = frappe
	_utils = types.ModuleType("frappe.utils")
	_utils.get_datetime = lambda d=None: d
	_utils.now_datetime = lambda: datetime.datetime(2026, 10, 29, 12, 0)
	_utils.nowdate = lambda: "2026-10-29"
	sys.modules["frappe.utils"] = _utils
	frappe.utils = _utils


class Thrown(Exception):
	"""What ``frappe.throw`` raises in these tests."""


def _throw(message, exc=None):
	raise Thrown(str(message))


for _name in ("throw",):
	setattr(frappe, _name, _throw)
for _name in ("DoesNotExistError", "PermissionError", "ValidationError"):
	if not hasattr(frappe, _name):
		setattr(frappe, _name, type(_name, (Exception,), {}))

from jarz_pos.services import assistant as a

TODAY = "2026-12-03"
INVOICES = [
	{"name": "PINV-1", "bill_no": "551", "posting_date": "2026-11-20", "outstanding": 4000.0},
	{"name": "PINV-2", "bill_no": "560", "posting_date": "2026-11-28", "outstanding": 3200.0},
]


def ctx(**over):
	base = {
		"kinds": {
			"purchase_invoice": True,
			"expense": True,
			"production": True,
			"inventory_count": True,
			"purchase_request": True,
			"supplier_payment": True,
			"stock_transfer": True,
			"stock_question": True,
		},
		"today": TODAY,
		"is_manager": False,
		"request_profile": None,
		"profiles": {"Nasr City": "Nasr City - J"},
		"suppliers": {"SUP-1": "Misr Dairy"},
		"purchase_items": {
			"MILK": {"item_name": "Milk", "stock_uom": "Litre", "uoms": ["Carton"], "rate": 30},
			"SUGAR": {"item_name": "Sugar", "stock_uom": "Kg", "uoms": []},
		},
		"stock_items": {"MILK": {"item_name": "Milk", "stock_uom": "Litre", "uoms": ["Carton"]}},
		"bom_items": {"TIRA": {"bom": "BOM-TIRA-001", "item_name": "Tiramisu", "stock_uom": "Nos"}},
		"reasons": {"Rent - J": {"label_en": "Rent", "label_ar": "ايجار"}},
		"payment_sources": [
			{"account": "Cash - J", "label": "Cash", "category": "cash"},
			{"account": "Custody Reem - J", "label": "Reem custody", "category": "custody"},
			{"account": "Nasr Cash - J", "label": "Nasr City", "category": "pos_profile"},
		],
		"payables": {"SUP-1": 7200.0},
		"outstanding_invoices": lambda supplier: INVOICES if supplier == "SUP-1" else [],
		"on_hand": lambda codes: {c: 2.5 for c in codes},
		"transfer": {
			"from": [{"warehouse": "Factory - J", "label": "Factory"}],
			"to": [
				{"warehouse": "Factory - J", "label": "Factory"},
				{"warehouse": "Dokki - J", "label": "Dokki"},
			],
		},
		"transfer_items": {"MILK": {"item_name": "Milk", "stock_uom": "Litre", "uoms": ["Carton"]}},
		"aliases": [],
		"qty_of": lambda item, wh: 7.0,
		"stock_rows": lambda codes, whs: [
			{"item_code": c, "item_name": "Milk", "warehouse": whs[0], "qty": 12.0, "uom": "Litre"}
			for c in codes
		],
		"bill_exists": lambda supplier, bill_no: None,
		"made_today": lambda codes: set(),
	}
	base.update(over)
	return base


def purchase_raw(**over):
	sec = {
		"supplier": "SUP-1",
		"supplier_text": "مصر للألبان",
		"bill_no": "١٢٣",
		"bill_date": "2026-12-01",
		"posting_date": "",
		"is_paid": True,
		"payment_option": "cash",
		"remarks": "",
		"total_on_document": 300,
		"lines": [
			{
				"source_text": "لبن",
				"item_code": "MILK",
				"qty": 10,
				"uom": "Carton",
				"rate": 30,
				"amount": 300,
				"confidence": "high",
			}
		],
	}
	sec.update(over)
	return {"kind": "purchase_invoice", "transcript_note": None, "purchase_invoice": sec, "answer": None}


class SchemaTest(unittest.TestCase):
	def _walk(self, node, path="root"):
		if isinstance(node, dict):
			if node.get("type") == "object":
				self.assertIs(node.get("additionalProperties"), False, path)
				self.assertEqual(sorted(node["required"]), sorted(node["properties"]), path)
			for key, value in node.items():
				self._walk(value, f"{path}.{key}")
		elif isinstance(node, list):
			for i, value in enumerate(node):
				self._walk(value, f"{path}[{i}]")

	def test_every_object_is_closed_and_fully_required(self):
		self._walk(a.ASSISTANT_SCHEMA)

	def test_top_level_shape(self):
		props = a.ASSISTANT_SCHEMA["properties"]
		self.assertEqual(set(props), {"kind", "note", "answer", "header", "lines"})
		self.assertEqual(set(props["kind"]["enum"]), set(a.ALL_KINDS))

	def test_no_unions(self):
		# Nine nullable sections made the real API refuse the schema
		# ("The compiled grammar is too large", 2026-12-03); the flat shape has none.
		self.assertNotIn("anyOf", str(a.ASSISTANT_SCHEMA))

	def test_unflatten_rebuilds_each_kind(self):
		base = {"note": "n", "answer": "", "lines": [
			{"source_text": "لبن", "item_code": "MILK", "qty": 4, "uom": "Carton", "rate": 30, "amount": 120,
			 "confidence": "high"}]}
		header = {"supplier": "S", "supplier_text": "س", "bill_no": "7", "bill_date": "", "date": "2026-12-02",
			"datetime": "", "is_paid": True, "payment_option": "cash", "amount": 500, "total_on_document": 120,
			"reason_account": "Rent - J", "paying_account": "", "period_from": "", "period_to": "",
			"warehouse": "Factory - J", "from_warehouse": "Factory - J", "to_warehouse": "Dokki - J",
			"remarks": "r", "item_codes": ["MILK"]}
		pi = a.unflatten({**base, "kind": "purchase_invoice", "header": header})
		self.assertEqual(pi["purchase_invoice"]["posting_date"], "2026-12-02")
		self.assertEqual(pi["purchase_invoice"]["lines"][0]["rate"], 30)
		self.assertEqual(pi["transcript_note"], "n")
		cnt = a.unflatten({**base, "kind": "inventory_count", "header": header})
		self.assertEqual(cnt["inventory_count"]["lines"][0]["counted_qty"], 4)
		req = a.unflatten({**base, "kind": "purchase_request", "header": header})
		self.assertEqual((req["purchase_request"]["schedule_date"], req["purchase_request"]["note"]), ("2026-12-02", "r"))
		pay = a.unflatten({**base, "kind": "supplier_payment", "header": header})
		self.assertEqual((pay["supplier_payment"]["amount"], pay["supplier_payment"]["payment_option"]), (500, "cash"))
		tr = a.unflatten({**base, "kind": "stock_transfer", "header": header})
		self.assertEqual(tr["stock_transfer"]["to_warehouse"], "Dokki - J")
		sq = a.unflatten({**base, "kind": "stock_question", "header": header})
		self.assertEqual(sq["stock_question"], {"item_codes": ["MILK"], "warehouse": "Factory - J"})
		un = a.unflatten({**base, "kind": "unsupported", "header": header, "answer": "x"})
		self.assertEqual((un["answer"], set(un)), ("x", {"kind", "transcript_note", "answer"}))
		legacy = {"kind": "expense", "expense": {"amount": 1}}
		self.assertIs(a.unflatten(legacy), legacy)


class AliasTest(unittest.TestCase):
	def test_normalise(self):
		self.assertEqual(a.normalize_alias("  لَبن   ٢ كرتونة  "), "لبن 2 كرتونة")
		self.assertEqual(a.normalize_alias("Heavy  CREAM"), "heavy cream")
		self.assertEqual(a.normalize_alias(None), "")
		self.assertEqual(len(a.normalize_alias("x" * 400)), 140)

	def test_learn_new_alias_inserts_with_hits_one(self):
		inserted = []
		doc = SimpleNamespace(insert=lambda **k: inserted.append(1))
		with (
			mock.patch.object(frappe, "get_all", return_value=[], create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True) as gd,
			mock.patch.object(frappe.utils, "now_datetime", return_value=1, create=True),
		):
			a.learn_aliases(
				"purchase_invoice",
				{"supplier": "SUP-1", "lines": [{"source_text": " لبن ", "item_code": "MILK"}]},
			)
		self.assertEqual(inserted, [1])
		made = gd.call_args[0][0]
		self.assertEqual((made["source_text"], made["item_code"], made["hits"]), ("لبن", "MILK", 1))

	def test_learn_existing_alias_bumps_hits(self):
		with (
			mock.patch.object(
				frappe, "get_all", return_value=[{"name": "X", "item_code": "MILK", "hits": 4}], create=True
			),
			mock.patch.object(frappe, "db", SimpleNamespace(set_value=mock.Mock()), create=True) as _,
			mock.patch.object(frappe.utils, "now_datetime", return_value=1, create=True),
		):
			a.learn_aliases("production", {"lines": [{"source_text": "تيراميسو", "item_code": "MILK"}]})
			values = frappe.db.set_value.call_args[0][2]
		self.assertEqual(values["hits"], 5)

	def test_lines_without_source_or_item_are_skipped(self):
		with mock.patch.object(frappe, "get_all", side_effect=AssertionError, create=True):
			a.learn_aliases(
				"purchase_invoice",
				{
					"lines": [
						{"source_text": "", "item_code": "MILK"},
						{"source_text": "x", "item_code": None},
					]
				},
			)
			a.learn_aliases("expense", {"lines": [{"source_text": "x", "item_code": "MILK"}]})


class PostprocessTest(unittest.TestCase):
	def test_valid_purchase_passes(self):
		out = a.postprocess(purchase_raw(), ctx())
		d = out["draft"]
		self.assertEqual(out["kind"], "purchase_invoice")
		self.assertEqual(d["supplier"], "SUP-1")
		self.assertEqual(d["supplier_name"], "Misr Dairy")
		self.assertEqual(d["bill_no"], "123")
		self.assertEqual(d["posting_date"], TODAY)
		self.assertEqual(d["bill_date"], "2026-12-01")
		self.assertEqual(d["payment_option"], "cash")
		self.assertEqual(d["lines"][0]["confidence"], "high")
		self.assertEqual(d["lines"][0]["item_name"], "Milk")
		self.assertEqual(out["warnings"], [])

	def test_unknown_item_and_supplier_become_null_with_low_confidence(self):
		raw = purchase_raw(supplier="NOPE")
		raw["purchase_invoice"]["lines"][0]["item_code"] = "GHOST"
		out = a.postprocess(raw, ctx())
		d = out["draft"]
		self.assertIsNone(d["supplier"])
		self.assertEqual(d["supplier_text"], "مصر للألبان")
		line = d["lines"][0]
		self.assertIsNone(line["item_code"])
		self.assertEqual(line["confidence"], "low")
		self.assertTrue(any("GHOST" in w for w in out["warnings"]))
		self.assertTrue(any("NOPE" in w for w in out["warnings"]))

	def test_invalid_uom_falls_back_to_stock_uom(self):
		raw = purchase_raw()
		raw["purchase_invoice"]["lines"][0]["uom"] = "Pallet"
		out = a.postprocess(raw, ctx())
		line = out["draft"]["lines"][0]
		self.assertEqual(line["uom"], "Litre")
		self.assertEqual(line["confidence"], "low")

	def test_rate_and_amount_are_derived_and_checked(self):
		raw = purchase_raw()
		raw["purchase_invoice"]["lines"][0].update({"rate": 0, "amount": 300})
		line = a.postprocess(raw, ctx())["draft"]["lines"][0]
		self.assertEqual(line["rate"], 30)
		raw = purchase_raw(total_on_document=999)
		out = a.postprocess(raw, ctx())
		self.assertTrue(any("bill total" in w for w in out["warnings"]))

	def test_duplicate_supplier_bill_warns(self):
		out = a.postprocess(purchase_raw(), ctx(bill_exists=lambda s, b: "PINV-9"))
		self.assertTrue(any("PINV-9" in w for w in out["warnings"]))

	def test_unpaid_has_no_payment_option(self):
		d = a.postprocess(purchase_raw(is_paid=False, payment_option=""), ctx())["draft"]
		self.assertEqual((d["is_paid"], d["payment_option"]), (0, None))

	def test_expense_unknown_reason_is_nulled(self):
		raw = {
			"kind": "expense",
			"expense": {
				"amount": 250,
				"reason_account": "Made Up - J",
				"expense_date": "",
				"remarks": "x",
				"period_from": "",
				"period_to": "",
			},
		}
		out = a.postprocess(raw, ctx())
		d = out["draft"]
		self.assertIsNone(d["reason_account"])
		self.assertEqual(d["pos_profile"], "Nasr City")
		self.assertIsNone(d["paying_account"])
		self.assertEqual(d["expense_date"], TODAY)
		self.assertTrue(any("Made Up" in w for w in out["warnings"]))
		raw["expense"]["reason_account"] = "Rent - J"
		self.assertEqual(a.postprocess(raw, ctx())["draft"]["reason_label"], "ايجار")

	def test_manager_expense_has_no_default_profile(self):
		raw = {
			"kind": "expense",
			"expense": {
				"amount": 5,
				"reason_account": "Rent - J",
				"expense_date": "",
				"remarks": "",
				"period_from": "",
				"period_to": "",
			},
		}
		self.assertIsNone(a.postprocess(raw, ctx(is_manager=True))["draft"]["pos_profile"])

	def test_production_midnight_means_now(self):
		# Staging 2026-12-03: "عملنا 40 برطمان مانجو" came back as today 00:00:00.
		self.assertIsNone(a.production_when("2026-12-03 00:00:00", "2026-12-03"))
		self.assertIsNone(a.production_when("", "2026-12-03"))
		# Staging, same day: a bare date came back too.
		self.assertIsNone(a.production_when("2026-12-03", "2026-12-03"))
		self.assertEqual(a.production_when("2026-12-01", "2026-12-03"), "2026-12-01 12:00:00")
		self.assertEqual(a.production_when("2026-12-02T00:00", "2026-12-03"), "2026-12-02 12:00:00")
		self.assertEqual(a.production_when("2026-12-03 09:30", "2026-12-03"), "2026-12-03 09:30:00")

	def test_production_bom_and_duplicate_warning(self):
		raw = {
			"kind": "production",
			"production": {
				"posting_datetime": "2026-12-03T09:30",
				"lines": [
					{"source_text": "تيراميسو", "item_code": "TIRA", "qty": 20, "confidence": "high"},
					{"source_text": "حاجة", "item_code": "UNKNOWN", "qty": 3, "confidence": "high"},
				],
			},
		}
		out = a.postprocess(raw, ctx(made_today=lambda codes: {"TIRA"}))
		d = out["draft"]
		self.assertEqual(d["posting_datetime"], "2026-12-03 09:30:00")
		self.assertEqual(d["lines"][0]["bom_name"], "BOM-TIRA-001")
		self.assertIsNone(d["lines"][1]["item_code"])
		self.assertEqual(d["lines"][1]["confidence"], "low")
		self.assertTrue(any("already manufactured" in w for w in out["warnings"]))

	def test_inventory_count_current_qty_and_warehouse(self):
		raw = {
			"kind": "inventory_count",
			"inventory_count": {
				"warehouse": "Elsewhere",
				"posting_date": "",
				"lines": [
					{
						"source_text": "لبن",
						"item_code": "MILK",
						"counted_qty": 4,
						"uom": "Litre",
						"confidence": "high",
					}
				],
			},
		}
		out = a.postprocess(raw, ctx())
		d = out["draft"]
		self.assertEqual(d["warehouse"], "Nasr City - J")
		self.assertEqual(d["lines"][0]["current_qty"], 7.0)
		self.assertTrue(any("Elsewhere" in w for w in out["warnings"]))

	def test_stock_question_rows_and_answer(self):
		raw = {"kind": "stock_question", "stock_question": {"item_codes": ["MILK", "GHOST"], "warehouse": ""}}
		out = a.postprocess(raw, ctx())
		self.assertEqual(out["rows"][0]["qty"], 12.0)
		self.assertIsNone(out["draft"])
		self.assertIn("Milk", out["answer"])

	def test_stock_question_can_name_the_factory(self):
		seen = []

		def rows(codes, warehouses):
			seen.append(list(warehouses))
			return []

		c = ctx(transfer={"from": [{"warehouse": "Finished Goods - J", "label": "Factory"}], "to": []})
		c["stock_rows"] = rows
		a.postprocess({"kind": "stock_question", "stock_question": {"item_codes": ["MILK"], "warehouse": "factory"}}, c)
		a.postprocess({"kind": "stock_question", "stock_question": {"item_codes": ["MILK"], "warehouse": ""}}, c)
		self.assertEqual(seen[0], ["Finished Goods - J"])
		self.assertIn("Finished Goods - J", seen[1])

	def test_disallowed_kind_becomes_unsupported(self):
		kinds = {
			"purchase_invoice": False,
			"expense": True,
			"production": False,
			"inventory_count": False,
			"stock_question": True,
		}
		out = a.postprocess(purchase_raw(), ctx(kinds=kinds))
		self.assertEqual(out["kind"], "unsupported")
		self.assertIsNone(out["draft"])
		self.assertTrue(out["answer"])

	def test_missing_section_is_unsupported(self):
		out = a.postprocess({"kind": "expense", "expense": None, "answer": None}, ctx())
		self.assertEqual(out["kind"], "unsupported")

	def test_garbage_kind(self):
		self.assertEqual(a.postprocess({"kind": "hack"}, ctx())["kind"], "unsupported")

	def test_parse_model_json(self):
		self.assertEqual(a.parse_model_json('```json\n{"a": 1}\n```'), {"a": 1})
		with self.assertRaises(ValueError):
			a.parse_model_json("[1]")


class StockAnswerTest(unittest.TestCase):
	def test_rows(self):
		rows = [
			{"item_code": "MILK", "item_name": "لبن", "warehouse": "W1", "qty": 12.0, "uom": "Litre"},
			{"item_code": "MILK", "item_name": "لبن", "warehouse": "W2", "qty": 2.5, "uom": "Litre"},
		]
		text = a.stock_answer_text(rows)
		self.assertIn("لبن: 12 Litre في W1", text)
		self.assertIn("2.5 Litre في W2", text)

	def test_empty_and_missing(self):
		self.assertIn("مفيش رصيد", a.stock_answer_text([]))
		self.assertIn("GHOST", a.stock_answer_text([], ["GHOST"]) + "GHOST")

	def test_capabilities(self):
		text = a.capabilities_answer({"purchase_invoice": True, "stock_question": True})
		self.assertIn("فاتورة شراء", text)
		self.assertNotIn("جرد", text)


class BootstrapGatesTest(unittest.TestCase):
	def kinds(self, roles, profiles=()):
		return a.compute_kinds(set(roles), list(profiles))

	def test_plain_branch_user_can_spend_and_ask(self):
		k = self.kinds({"Sales User"}, ["Nasr City"])
		self.assertEqual(
			k,
			{
				"purchase_invoice": False,
				"expense": True,
				"production": False,
				"inventory_count": False,
				"purchase_request": False,
				"supplier_payment": False,
				"stock_transfer": False,
				"stock_question": True,
			},
		)

	def test_no_roles_no_profiles(self):
		self.assertFalse(any(self.kinds({"Guest"}).values()))

	def test_manager_gets_everything(self):
		self.assertTrue(all(a.compute_kinds({"JARZ Manager"}, [], True).values()))
		# the stock-transfer gate is the handover screen's, not a role
		self.assertFalse(self.kinds({"JARZ Manager"})["stock_transfer"])

	def test_purchase_manager(self):
		k = self.kinds({"Purchase Manager"})
		self.assertTrue(k["purchase_invoice"] and k["stock_question"])
		self.assertFalse(k["expense"])

	def test_stock_question_follows_any_other(self):
		self.assertTrue(self.kinds({"Stock Manager"})["stock_question"])

	def test_bootstrap_shape(self):
		profiles = {"Nasr City": "Nasr City - J"}
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: ["Nasr City"]
		with (
			mock.patch.dict(sys.modules, {"jarz_pos.api.expenses": fake}),
			mock.patch.object(frappe, "get_roles", return_value=["Sales User"], create=True),
			mock.patch.object(a, "user_profiles", return_value=profiles),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch("jarz_pos.api.expenses", fake, create=True),
		):
			out = a.bootstrap("u@x")
		self.assertEqual(out["pos_profiles"], [{"name": "Nasr City", "warehouse": "Nasr City - J"}])
		self.assertEqual((out["today"], out["max_audio_seconds"]), (TODAY, 120))
		self.assertTrue(out["kinds"]["expense"])


class FakeDoc:
	def __init__(self, kind, status="Draft", user="u@x"):
		self.name = "AST-2026-00001"
		self.kind = kind
		self.status = status
		self.user = user
		self.error = None
		self.result_doctype = None
		self.result_name = None
		self.final_json = None
		self.saved = 0

	def save(self, **kw):
		self.saved += 1


class ConfirmTest(unittest.TestCase):
	def run_confirm(self, doc, draft, fn_by_name, user="u@x"):
		targets = {}

		def target(module, func):
			targets[(module, func)] = fn_by_name[(module, func)]
			return fn_by_name[(module, func)]

		db = SimpleNamespace(
			exists=lambda *a, **k: True, commit=mock.Mock(), savepoint=mock.Mock(), rollback=mock.Mock()
		)
		self.db = db
		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "learn_aliases") as learn,
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			try:
				return a.confirm(user, doc.name, draft), learn
			finally:
				self.learn = learn

	def test_purchase_dispatch_and_idempotency_key(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock(return_value={"success": True, "purchase_invoice": "PINV-1"})
		draft = {
			"supplier": "SUP-1",
			"posting_date": TODAY,
			"is_paid": 1,
			"payment_option": "cash",
			"bill_no": "123",
			"bill_date": "2026-12-01",
			"remarks": "r",
			"lines": [{"source_text": "لبن", "item_code": "MILK", "qty": 10, "uom": "Carton", "rate": 30}],
		}
		out, learn = self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(kw["idempotency_key"], doc.name)
		self.assertEqual(kw["supplier"], "SUP-1")
		self.assertEqual(kw["items"], [{"item_code": "MILK", "qty": 10.0, "uom": "Carton", "rate": 30.0}])
		self.assertEqual((kw["is_paid"], kw["payment_option"], kw["bill_no"]), (1, "cash", "123"))
		self.assertEqual(doc.status, "Confirmed")
		self.assertEqual((doc.result_doctype, doc.result_name), ("Purchase Invoice", "PINV-1"))
		self.assertEqual(out["result_name"], "PINV-1")
		self.assertTrue(out["ok"])
		learn.assert_called_once()

	def test_expense_dispatch(self):
		import json

		doc = FakeDoc("expense")
		fn = mock.Mock(return_value={"success": True, "expense": {"name": "EXP-1"}})
		draft = {
			"amount": 250,
			"reason_account": "Rent - J",
			"expense_date": TODAY,
			"remarks": "",
			"pos_profile": "Nasr City",
			"paying_account": None,
		}
		out, _l = self.run_confirm(doc, json.dumps(draft), {("expenses", "create_expense"): fn})
		payload = json.loads(fn.call_args.kwargs["payload"])
		self.assertEqual(
			payload,
			{"amount": 250, "reason_account": "Rent - J", "expense_date": TODAY, "pos_profile": "Nasr City"},
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Expense Request", "EXP-1"))

	def test_production_dispatch(self):
		doc = FakeDoc("production")
		fn = mock.Mock(
			side_effect=[{"results": [{"ok": True, "work_order": "WO-1"}]}, {"results": [{"ok": True, "work_order": "WO-2"}]}]
		)
		draft = {
			"posting_datetime": "2026-12-03 09:30:00",
			"lines": [
				{"item_code": "TIRA", "bom_name": "BOM-TIRA-001", "qty": 20},
				{"item_code": "CAKE", "bom_name": "BOM-CAKE-001", "qty": 5},
			],
		}
		out, _l = self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_count, 2)
		kw = fn.call_args_list[0].kwargs
		self.assertEqual(kw["strict_basket"], 1)
		self.assertEqual(len(kw["lines"]), 1)
		self.assertEqual(
			kw["lines"][0],
			{
				"item_code": "TIRA",
				"bom_name": "BOM-TIRA-001",
				"item_qty": 20.0,
				"scheduled_at": "2026-12-03 09:30:00",
			},
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Work Order", "WO-1"))

	def test_production_with_failed_line_is_failed(self):
		doc = FakeDoc("production")
		fn = mock.Mock(
			side_effect=[
				{"results": [{"ok": True, "work_order": "WO-1"}]},
				{"results": [{"ok": False, "error": "short on cream"}]},
			]
		)
		draft = {
			"lines": [
				{"item_code": "A", "bom_name": "B1", "qty": 1},
				{"item_code": "C", "bom_name": "B2", "qty": 1},
			]
		}
		with self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertIn("short on cream", str(cm.exception))
		self.assertEqual(doc.status, "Failed")
		self.assertIn("short on cream", doc.error)

	def test_count_dispatch(self):
		doc = FakeDoc("inventory_count")
		fn = mock.Mock(return_value={"ok": True, "stock_reconciliation": "MAT-RECO-1"})
		draft = {
			"warehouse": "Nasr City - J",
			"posting_date": TODAY,
			"lines": [{"item_code": "MILK", "counted_qty": 0, "uom": "Litre", "current_qty": 3}],
		}
		out, _l = self.run_confirm(doc, draft, {("inventory_count", "submit_reconciliation"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(kw["warehouse"], "Nasr City - J")
		self.assertEqual(kw["enforce_all"], 0)
		self.assertEqual(kw["lines"], [{"item_code": "MILK", "counted_qty": 0.0, "uom": "Litre"}])
		self.assertEqual(out["result_name"], "MAT-RECO-1")

	def test_already_confirmed_returns_stored_result_without_calling(self):
		doc = FakeDoc("purchase_invoice", status="Confirmed")
		doc.result_doctype, doc.result_name = "Purchase Invoice", "PINV-1"
		fn = mock.Mock()
		out, _l = self.run_confirm(doc, {}, {("purchase", "create_purchase_invoice"): fn})
		fn.assert_not_called()
		self.assertEqual(out["result_name"], "PINV-1")
		self.assertTrue(out["ok"])
		self.assertEqual(doc.saved, 0)

	def test_endpoint_error_marks_failed_and_reraises(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock(side_effect=RuntimeError("Supplier bill already exists"))
		draft = {"supplier": "SUP-1", "lines": [{"item_code": "MILK", "qty": 1}]}
		with self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		self.assertIn("already exists", str(cm.exception))
		self.assertEqual(doc.status, "Failed")
		self.assertIn("already exists", doc.error)

	def test_incomplete_draft_does_not_post_or_fail(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock()
		draft = {"supplier": None, "lines": [{"item_code": "MILK", "qty": 1}]}
		with self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		fn.assert_not_called()
		self.assertEqual(doc.status, "Draft")

	def test_unmatched_line_blocks_confirm(self):
		doc = FakeDoc("production")
		fn = mock.Mock()
		with self.assertRaises(Thrown):
			self.run_confirm(
				doc,
				{"lines": [{"item_code": None, "bom_name": None, "qty": 1}]},
				{("manufacturing", "produce_now"): fn},
			)
		fn.assert_not_called()

	def test_other_users_request_is_refused(self):
		doc = FakeDoc("expense", user="someone@else")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {}, {("expenses", "create_expense"): mock.Mock()})

	def test_failed_production_can_be_confirmed_again(self):
		doc = FakeDoc("production", status="Failed")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-9"}]})
		draft = {"lines": [{"item_code": "TIRA", "bom_name": "BOM-TIRA-001", "qty": 2}]}
		out, _l = self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(doc.status, "Confirmed")
		self.assertEqual(out["result_name"], "WO-9")

	def test_failed_purchase_can_retry_idempotently(self):
		doc = FakeDoc("purchase_invoice", status="Failed")
		fn = mock.Mock(return_value={"purchase_invoice": "PINV-1"})
		draft = {"supplier": "S", "lines": [{"item_code": "MILK", "qty": 1}]}
		out, _l = self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		self.assertEqual(doc.status, "Confirmed")
		self.assertEqual(fn.call_args.kwargs["idempotency_key"], doc.name)

	def test_discard(self):
		doc = FakeDoc("expense")
		db = SimpleNamespace(exists=lambda *a, **k: True, commit=mock.Mock())
		with (
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			self.assertEqual(a.discard("u@x", doc.name), {"ok": True})
			self.assertEqual(doc.status, "Discarded")
			doc.status = "Confirmed"
			with self.assertRaises(Thrown):
				a.discard("u@x", doc.name)


class InputTest(unittest.TestCase):
	def test_prompt_text_fences_user_input(self):
		text = a.user_prompt_text("اشتريت لبن", "purchase_invoice", "نص", True)
		self.assertIn("<user_input>اشتريت لبن</user_input>", text)
		self.assertIn("Forced kind: purchase_invoice", text)

	def test_context_text_lists_only_allowed_sections(self):
		c = ctx(
			kinds={
				"purchase_invoice": False,
				"expense": True,
				"production": False,
				"inventory_count": False,
				"stock_question": False,
			}
		)
		text = a.build_context_text(c)
		self.assertIn("EXPENSE REASONS", text)
		self.assertNotIn("SUPPLIERS", text)
		self.assertNotIn("Misr Dairy", text)

	def test_decode_limits(self):
		import base64

		ok = base64.b64encode(b"abc").decode()
		self.assertEqual(a._decode(ok, 10, "x"), b"abc")
		with self.assertRaises(Thrown):
			a._decode(ok, 2, "x")
		with self.assertRaises(Thrown):
			a._decode("", 10, "x")

	def test_audio_ext(self):
		self.assertEqual(a._audio_ext("audio/wav"), "wav")
		self.assertEqual(a._audio_ext("audio/mp4"), "m4a")


@contextmanager
def fake_module(path, fake):
	"""Register ``fake`` as module ``path`` for both ``import`` and ``from pkg import name``."""
	with mock.patch.dict(sys.modules, {path: fake}), mock.patch(path, fake, create=True):
		yield


# ── v1.1: purchase_request / supplier_payment / stock_transfer, gap fixes ──────────────


def request_raw(**over):
	sec = {
		"schedule_date": "2026-12-06",
		"note": "urgent",
		"lines": [
			{"source_text": "لبن", "item_code": "MILK", "qty": 10, "uom": "Carton", "confidence": "high"},
			{"source_text": "سكر", "item_code": "GHOST", "qty": 5, "uom": "Kg", "confidence": "high"},
		],
	}
	sec.update(over)
	return {"kind": "purchase_request", "purchase_request": sec, "answer": None}


def payment_raw(**over):
	sec = {
		"supplier": "SUP-1",
		"supplier_text": "ميلكانا",
		"amount": 5000,
		"payment_option": "instapay",
		"posting_date": "",
		"remarks": "",
	}
	sec.update(over)
	return {"kind": "supplier_payment", "supplier_payment": sec, "answer": None}


def transfer_raw(**over):
	sec = {
		"from_warehouse": "Factory - J",
		"to_warehouse": "Dokki",
		"lines": [{"source_text": "لبن", "item_code": "MILK", "qty": 20, "uom": "Litre", "confidence": "high"}],
	}
	sec.update(over)
	return {"kind": "stock_transfer", "stock_transfer": sec, "answer": None}


class PurchaseRequestPostprocessTest(unittest.TestCase):
	def test_valid_and_unknown_item(self):
		out = a.postprocess(request_raw(), ctx())
		d = out["draft"]
		self.assertEqual(out["kind"], "purchase_request")
		self.assertEqual(d["schedule_date"], "2026-12-06")
		self.assertEqual(d["pos_profile"], "Nasr City")
		first, second = d["lines"]
		self.assertEqual((first["item_code"], first["uom"], first["current_qty"]), ("MILK", "Carton", 2.5))
		self.assertEqual(first["confidence"], "high")
		self.assertIsNone(second["item_code"])
		self.assertIsNone(second["current_qty"])
		self.assertEqual(second["confidence"], "low")
		self.assertTrue(any("GHOST" in w for w in out["warnings"]))

	def test_past_date_is_cleared_with_warning(self):
		out = a.postprocess(request_raw(schedule_date="2026-12-01"), ctx())
		self.assertIsNone(out["draft"]["schedule_date"])
		self.assertTrue(any("past" in w for w in out["warnings"]))
		self.assertIsNone(a.postprocess(request_raw(schedule_date=""), ctx())["draft"]["schedule_date"])

	def test_item_that_is_not_a_purchase_item_is_nulled(self):
		# BOM-only / stock-only items are not in purchase_items
		raw = request_raw(lines=[{"source_text": "x", "item_code": "TIRA", "qty": 1, "uom": "", "confidence": "high"}])
		self.assertIsNone(a.postprocess(raw, ctx())["draft"]["lines"][0]["item_code"])

	def test_not_allowed_kind(self):
		out = a.postprocess(request_raw(), ctx(kinds={"purchase_request": False, "stock_question": True}))
		self.assertEqual(out["kind"], "unsupported")


class SupplierPaymentPostprocessTest(unittest.TestCase):
	def test_allocates_oldest_first(self):
		d = a.postprocess(payment_raw(amount=5000), ctx())["draft"]
		self.assertEqual(d["supplier"], "SUP-1")
		self.assertEqual(d["outstanding_total"], 7200.0)
		self.assertEqual([i["allocated"] for i in d["invoices"]], [4000.0, 1000.0])
		self.assertEqual(d["invoices"][0]["name"], "PINV-1")
		self.assertEqual(d["invoices"][0]["bill_no"], "551")
		self.assertEqual((d["payment_option"], d["posting_date"]), ("instapay", TODAY))

	def test_small_amount_stays_inside_first_invoice(self):
		d = a.postprocess(payment_raw(amount=1500), ctx())["draft"]
		self.assertEqual([i["allocated"] for i in d["invoices"]], [1500.0, 0.0])

	def test_over_amount_warns_and_caps_allocation(self):
		out = a.postprocess(payment_raw(amount=9000), ctx())
		self.assertTrue(any("more than the outstanding" in w for w in out["warnings"]))
		self.assertEqual([i["allocated"] for i in out["draft"]["invoices"]], [4000.0, 3200.0])

	def test_unknown_supplier_is_nulled(self):
		out = a.postprocess(payment_raw(supplier="NOPE"), ctx())
		d = out["draft"]
		self.assertIsNone(d["supplier"])
		self.assertEqual(d["supplier_text"], "ميلكانا")
		self.assertEqual(d["invoices"], [])
		self.assertTrue(any("NOPE" in w for w in out["warnings"]))

	def test_supplier_with_nothing_outstanding_warns(self):
		out = a.postprocess(payment_raw(), ctx(suppliers={"SUP-1": "Misr Dairy", "SUP-2": "Other"}))
		self.assertEqual(out["draft"]["outstanding_total"], 7200.0)
		out = a.postprocess(payment_raw(supplier="SUP-2"), ctx(suppliers={"SUP-1": "A", "SUP-2": "B"}))
		self.assertTrue(any("nothing outstanding" in w for w in out["warnings"]))

	def test_unknown_payment_option_defaults_to_cash(self):
		self.assertEqual(a.postprocess(payment_raw(payment_option=""), ctx())["draft"]["payment_option"], "cash")

	def test_allocate_pure(self):
		self.assertEqual(a.allocate_oldest_first(INVOICES, 4000.5), [4000.0, 0.5])
		self.assertEqual(a.allocate_oldest_first([], 10), [])
		self.assertEqual(a.allocate_oldest_first(INVOICES, 0), [0.0, 0.0])


class StockTransferPostprocessTest(unittest.TestCase):
	def test_valid(self):
		out = a.postprocess(transfer_raw(), ctx(qty_of=lambda i, w: 31.0))
		d = out["draft"]
		self.assertEqual((d["from_warehouse"], d["to_warehouse"], d["to_label"]), ("Factory - J", "Dokki - J", "Dokki"))
		line = d["lines"][0]
		self.assertEqual((line["item_code"], line["uom"], line["available_qty"]), ("MILK", "Litre", 31.0))
		self.assertEqual(out["warnings"], [])

	def test_unknown_destination_and_source(self):
		out = a.postprocess(transfer_raw(to_warehouse="Mars", from_warehouse="Nowhere"), ctx())
		d = out["draft"]
		self.assertIsNone(d["to_warehouse"])
		# only one allowed source, so it is the default
		self.assertEqual(d["from_warehouse"], "Factory - J")
		self.assertTrue(any("Mars" in w for w in out["warnings"]))
		self.assertTrue(any("Nowhere" in w for w in out["warnings"]))

	def test_destination_cannot_be_the_source(self):
		d = a.postprocess(transfer_raw(to_warehouse="Factory"), ctx())["draft"]
		self.assertIsNone(d["to_warehouse"])

	def test_qty_above_available_warns_but_keeps_line(self):
		out = a.postprocess(transfer_raw(), ctx(qty_of=lambda i, w: 5.0))
		self.assertEqual(out["draft"]["lines"][0]["qty"], 20.0)
		self.assertTrue(any("only 5" in w for w in out["warnings"]))

	def test_unsendable_item_is_nulled(self):
		raw = transfer_raw(lines=[{"source_text": "x", "item_code": "SUGAR", "qty": 2, "uom": "", "confidence": "high"}])
		line = a.postprocess(raw, ctx())["draft"]["lines"][0]
		self.assertIsNone(line["item_code"])
		self.assertEqual(line["confidence"], "low")

	def test_lines_are_in_stock_uom(self):
		raw = transfer_raw(lines=[{"source_text": "x", "item_code": "MILK", "qty": 2, "uom": "Carton", "confidence": "high"}])
		line = a.postprocess(raw, ctx())["draft"]["lines"][0]
		self.assertEqual((line["uom"], line["confidence"]), ("Litre", "low"))


class ExpensePayingAccountTest(unittest.TestCase):
	def raw(self, account):
		return {
			"kind": "expense",
			"expense": {
				"amount": 50,
				"reason_account": "Rent - J",
				"paying_account": account,
				"expense_date": "",
				"remarks": "",
				"period_from": "",
				"period_to": "",
			},
		}

	def test_staff_keeps_own_custody_only(self):
		d = a.postprocess(self.raw("Custody Reem - J"), ctx())["draft"]
		self.assertEqual(d["paying_account"], "Custody Reem - J")
		# a profile account is derived from pos_profile by create_expense, never chosen
		self.assertIsNone(a.postprocess(self.raw("Nasr Cash - J"), ctx())["draft"]["paying_account"])

	def test_unknown_account_is_nulled_with_warning(self):
		out = a.postprocess(self.raw("Secret - J"), ctx())
		self.assertIsNone(out["draft"]["paying_account"])
		self.assertTrue(any("Secret" in w for w in out["warnings"]))

	def test_manager_may_pick_any_listed_source(self):
		d = a.postprocess(self.raw("Cash - J"), ctx(is_manager=True))["draft"]
		self.assertEqual(d["paying_account"], "Cash - J")

	def test_empty_means_none(self):
		self.assertIsNone(a.postprocess(self.raw(""), ctx())["draft"]["paying_account"])


class NewGatesTest(unittest.TestCase):
	def test_request_gate_is_wider_than_purchase(self):
		k = a.compute_kinds({"POS User"}, [])
		self.assertTrue(k["purchase_request"])
		self.assertFalse(k["purchase_invoice"] or k["supplier_payment"])

	def test_payment_gate_is_the_purchase_gate(self):
		k = a.compute_kinds({"Purchase Manager"}, [])
		self.assertTrue(k["supplier_payment"] and k["purchase_invoice"] and k["purchase_request"])
		self.assertFalse(a.compute_kinds({"Sales User"}, ["Nasr City"])["supplier_payment"])

	def test_transfer_gate_follows_the_handover_sides(self):
		self.assertFalse(a.compute_kinds({"JARZ Manager"}, [])["stock_transfer"])
		self.assertTrue(a.compute_kinds({"JARZ Manager"}, [], can_transfer=True)["stock_transfer"])
		# only a transfer right: stock_question follows
		self.assertTrue(a.compute_kinds({"Guest"}, [], can_transfer=True)["stock_question"])

	def test_transfer_sides_fail_closed(self):
		fake = types.ModuleType("jarz_pos.services.stock_handover")
		fake.get_context = mock.Mock(side_effect=RuntimeError("no site"))
		with fake_module("jarz_pos.services.stock_handover", fake):
			self.assertEqual(a.transfer_sides(), {"from": [], "to": []})

	def test_transfer_sides_come_from_handover_context(self):
		fake = types.ModuleType("jarz_pos.services.stock_handover")
		fake.get_context = lambda: {
			"my_sides": [{"warehouse": "Factory - J", "label": "Factory", "kind": "factory"}],
			"counterparts": [
				{"warehouse": "Factory - J", "label": "Factory", "kind": "factory"},
				{"warehouse": "Dokki - J", "label": "Dokki", "kind": "branch"},
			],
		}
		with fake_module("jarz_pos.services.stock_handover", fake):
			sides = a.transfer_sides()
		self.assertEqual(sides["from"], [{"warehouse": "Factory - J", "label": "Factory"}])
		self.assertEqual([o["warehouse"] for o in sides["to"]], ["Factory - J", "Dokki - J"])

	def test_bootstrap_adds_transfer_and_payment_sources(self):
		sources = [{"account": "Custody Reem - J", "label": "Reem custody", "category": "custody"}]
		sides = {"from": [{"warehouse": "Factory - J", "label": "Factory"}], "to": [{"warehouse": "Dokki - J", "label": "Dokki"}]}
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: ["Nasr City"]
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=["Sales User"], create=True),
			mock.patch.object(a, "user_profiles", return_value={}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "transfer_sides", return_value=sides),
			mock.patch.object(a, "expense_payment_sources", return_value=sources) as eps,
		):
			out = a.bootstrap("u@x")
		self.assertTrue(out["kinds"]["stock_transfer"])
		self.assertEqual(out["transfer"], sides)
		self.assertEqual(out["expense_payment_sources"], sources)
		eps.assert_called_once_with(False)

	def test_bootstrap_hides_lists_the_user_may_not_use(self):
		sides = {"from": [], "to": [{"warehouse": "Dokki - J", "label": "Dokki"}]}
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: []
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=["Guest"], create=True),
			mock.patch.object(a, "user_profiles", return_value={}),
			mock.patch.object(a, "transfer_sides", return_value=sides),
		):
			out = a.bootstrap("u@x")
		self.assertFalse(out["kinds"]["stock_transfer"])
		self.assertEqual(out["transfer"], {"from": [], "to": []})
		self.assertEqual(out["expense_payment_sources"], [])


class NewPromptTest(unittest.TestCase):
	def test_staff_instruction_mentions_new_work_and_digits(self):
		text = a.STAFF_INSTRUCTION
		self.assertIn("purchase requests", text)
		self.assertIn("payments to suppliers", text)
		self.assertIn("sending stock to branches", text)
		self.assertIn("Western digits", text)

	def test_capabilities_list_new_kinds(self):
		text = a.capabilities_answer({"purchase_request": True, "supplier_payment": True, "stock_transfer": True})
		for word in ("طلب شراء", "دفعة لمورد", "تحويل مخزون"):
			self.assertIn(word, text)

	def test_context_has_new_sections_only_when_allowed(self):
		text = a.build_context_text(ctx())
		for section in ("SUPPLIERS WITH OUTSTANDING", "TRANSFER FROM", "TRANSFER TO", "TRANSFER ITEMS", "PAYMENT SOURCES"):
			self.assertIn(section, text)
		self.assertIn("SUP-1 | Misr Dairy | 7200", text)
		bare = a.build_context_text(
			ctx(kinds={"purchase_request": True, "stock_question": True, "expense": False})
		)
		self.assertNotIn("SUPPLIERS", bare)
		self.assertNotIn("TRANSFER", bare)
		self.assertNotIn("PAYMENT SOURCES", bare)
		self.assertIn("PURCHASE ITEMS", bare)

	def test_alias_kinds_include_new_ones(self):
		self.assertIn("purchase_request", a.ALIAS_KINDS)
		self.assertIn("stock_transfer", a.ALIAS_KINDS)
		self.assertNotIn("supplier_payment", a.ALIAS_KINDS)
		for key in ("purchase_request", "supplier_payment", "stock_transfer"):
			self.assertIn(key, a.ACTION_KINDS)


class NewConfirmTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def test_request_dispatch(self):
		doc = FakeDoc("purchase_request")
		fn = mock.Mock(return_value={"success": True, "request": {"name": "MAT-MR-1"}})
		draft = {
			"pos_profile": "Nasr City",
			"schedule_date": "2026-12-06",
			"note": " urgent ",
			"lines": [{"source_text": "لبن", "item_code": "MILK", "qty": 10, "uom": "Carton", "current_qty": 2.5}],
		}
		with mock.patch.object(a, "today", return_value=TODAY):
			out, learn = self.run_confirm(doc, draft, {("purchase_request", "create_request"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(kw["items"], [{"item_code": "MILK", "qty": 10.0, "uom": "Carton"}])
		self.assertEqual((kw["schedule_date"], kw["note"], kw["pos_profile"]), ("2026-12-06", "urgent", "Nasr City"))
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Material Request", "MAT-MR-1"))
		self.assertEqual(doc.status, "Confirmed")
		learn.assert_called_once()

	def test_request_without_date_and_past_date(self):
		doc = FakeDoc("purchase_request")
		fn = mock.Mock(return_value={"request": {"name": "MAT-MR-2"}})
		line = {"item_code": "MILK", "qty": 1, "uom": "Litre"}
		with mock.patch.object(a, "today", return_value=TODAY):
			self.run_confirm(doc, {"schedule_date": None, "lines": [line]}, {("purchase_request", "create_request"): fn})
			self.assertIsNone(fn.call_args.kwargs["schedule_date"])
			bad = FakeDoc("purchase_request")
			with self.assertRaises(Thrown):
				self.run_confirm(bad, {"schedule_date": "2026-12-01", "lines": [line]}, {("purchase_request", "create_request"): fn})
		self.assertEqual(bad.status, "Draft")

	def test_request_needs_matched_lines(self):
		doc = FakeDoc("purchase_request")
		fn = mock.Mock()
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {"lines": [{"item_code": None, "qty": 1}]}, {("purchase_request", "create_request"): fn})
		fn.assert_not_called()

	def pay(self, doc, draft, fn, invoices=INVOICES):
		with mock.patch.object(a, "outstanding_invoices", return_value=invoices):
			return self.run_confirm(doc, draft, {("purchase", "pay_purchase_invoice"): fn})

	def test_payment_pays_oldest_first_and_names_every_entry(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(side_effect=[{"payment_entry": "ACC-PAY-1"}, {"payment_entry": "ACC-PAY-2"}])
		draft = {"supplier": "SUP-1", "amount": 5000, "payment_option": "instapay", "posting_date": TODAY}
		out, _l = self.pay(doc, draft, fn)
		calls = [c.kwargs for c in fn.call_args_list]
		self.assertEqual(
			calls,
			[
				{"purchase_invoice": "PINV-1", "payment_option": "instapay", "amount": 4000.0, "posting_date": TODAY},
				{"purchase_invoice": "PINV-2", "payment_option": "instapay", "amount": 1000.0, "posting_date": TODAY},
			],
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Payment Entry", "ACC-PAY-1"))
		self.assertIn("ACC-PAY-1", out["message"])
		self.assertIn("ACC-PAY-2", out["message"])
		self.assertEqual([p["payment_entry"] for p in out["result"]["payments"]], ["ACC-PAY-1", "ACC-PAY-2"])
		self.assertEqual(doc.status, "Confirmed")

	def test_payment_skips_untouched_invoices(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(return_value={"payment_entry": "ACC-PAY-1"})
		self.pay(doc, {"supplier": "SUP-1", "amount": 1500, "payment_option": "cash"}, fn)
		self.assertEqual(fn.call_count, 1)
		self.assertEqual(fn.call_args.kwargs["amount"], 1500.0)

	def test_payment_over_amount_is_rejected_without_posting(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock()
		with self.assertRaises(Thrown) as cm:
			self.pay(doc, {"supplier": "SUP-1", "amount": 7300, "payment_option": "cash"}, fn)
		self.assertIn("more than the outstanding", str(cm.exception))
		fn.assert_not_called()
		self.assertEqual(doc.status, "Draft")

	def test_payment_ignores_the_clients_invoices(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(return_value={"payment_entry": "ACC-PAY-1"})
		forged = [{"name": "PINV-FAKE", "outstanding": 999999, "allocated": 999999}]
		draft = {"supplier": "SUP-1", "amount": 100, "payment_option": "cash", "invoices": forged, "outstanding_total": 999999}
		self.pay(doc, draft, fn)
		self.assertEqual(fn.call_args.kwargs["purchase_invoice"], "PINV-1")
		# and a forged huge total does not let a large amount through
		with self.assertRaises(Thrown):
			self.pay(FakeDoc("supplier_payment"), {**draft, "amount": 99999}, mock.Mock())

	def test_payment_validation(self):
		fn = mock.Mock()
		for draft in (
			{"supplier": None, "amount": 5, "payment_option": "cash"},
			{"supplier": "SUP-1", "amount": 0, "payment_option": "cash"},
			{"supplier": "SUP-1", "amount": -3, "payment_option": "cash"},
			{"supplier": "SUP-1", "amount": 5, "payment_option": "bitcoin"},
		):
			with self.assertRaises(Thrown):
				self.pay(FakeDoc("supplier_payment"), draft, fn)
		with self.assertRaises(Thrown):
			self.pay(FakeDoc("supplier_payment"), {"supplier": "SUP-1", "amount": 5, "payment_option": "cash"}, fn, invoices=[])
		fn.assert_not_called()

	def test_payment_is_all_or_nothing(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(side_effect=[{"payment_entry": "ACC-PAY-1"}, RuntimeError("period closed")])
		draft = {"supplier": "SUP-1", "amount": 5000, "payment_option": "cash"}
		with self.assertRaises(Thrown):
			self.pay(doc, draft, fn)
		self.assertEqual(doc.status, "Failed")
		self.assertIn("period closed", doc.error)
		self.db.rollback.assert_called_once_with(save_point=a.CONFIRM_SAVEPOINT)
		self.assertIsNone(doc.result_name)

	def test_transfer_dispatch_passes_request_as_client_request_id(self):
		doc = FakeDoc("stock_transfer")
		fn = mock.Mock(return_value={"ok": True, "handover": {"name": "HND-2026-00031"}})
		draft = {
			"from_warehouse": "Factory - J",
			"to_warehouse": "Dokki - J",
			"to_label": "Dokki",
			"lines": [
				{"source_text": "لبن", "item_code": "MILK", "qty": 20, "uom": "Litre", "available_qty": 31},
				{"source_text": "x", "item_code": "SUGAR", "qty": 2.5, "uom": "Kg"},
			],
		}
		out, learn = self.run_confirm(doc, draft, {("stock_handover", "declare"): fn})
		self.assertEqual(
			fn.call_args.kwargs,
			{
				"my_warehouse": "Factory - J",
				"counterpart_warehouse": "Dokki - J",
				"direction": "out",
				"lines": [{"item_code": "MILK", "qty": 20.0}, {"item_code": "SUGAR", "qty": 2.5}],
				"client_request_id": doc.name,
			},
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Stock Handover", "HND-2026-00031"))
		learn.assert_called_once()

	def test_transfer_validation(self):
		fn = mock.Mock()
		line = {"item_code": "MILK", "qty": 1}
		for draft in (
			{"from_warehouse": None, "to_warehouse": "D", "lines": [line]},
			{"from_warehouse": "F", "to_warehouse": None, "lines": [line]},
			{"from_warehouse": "F", "to_warehouse": "F", "lines": [line]},
			{"from_warehouse": "F", "to_warehouse": "D", "lines": []},
			{"from_warehouse": "F", "to_warehouse": "D", "lines": [{"item_code": None, "qty": 1}]},
		):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("stock_transfer"), draft, {("stock_handover", "declare"): fn})
		fn.assert_not_called()

	# G4
	def test_failure_rolls_back_to_the_savepoint_before_failed_is_written(self):
		doc = FakeDoc("expense")
		events = []
		doc.save = lambda **k: events.append(("save", doc.status))
		fn = mock.Mock(side_effect=RuntimeError("boom after a partial write"))

		def run():
			with self.assertRaises(Thrown):
				self.run_confirm(doc, {"amount": 5, "reason_account": "Rent - J"}, {("expenses", "create_expense"): fn})

		real = mock.Mock(side_effect=lambda **k: events.append(("rollback", doc.status)))
		with mock.patch.object(a, "_undo_target", real):
			run()
		# the rollback ran while the status was still Draft; the save of Failed came after it
		self.assertEqual(events[0], ("rollback", "Draft"))
		self.assertEqual(events[1], ("save", "Failed"))
		self.db.savepoint.assert_called_once_with(a.CONFIRM_SAVEPOINT)
		self.db.commit.assert_called()

	def test_undo_target_uses_the_savepoint_and_survives_a_released_one(self):
		db = SimpleNamespace(rollback=mock.Mock())
		with mock.patch.object(frappe, "db", db, create=True):
			a._undo_target()
			db.rollback.assert_called_once_with(save_point=a.CONFIRM_SAVEPOINT)
			db.rollback.side_effect = RuntimeError("SAVEPOINT does not exist")
			with mock.patch.object(frappe, "log_error", mock.Mock(), create=True) as log:
				a._undo_target()
			log.assert_called_once()

	def test_failed_expense_can_be_confirmed_again_with_an_edited_draft(self):
		doc = FakeDoc("expense", status="Failed")
		doc.error = "old error"
		fn = mock.Mock(return_value={"expense": {"name": "EXP-7"}})
		out, _l = self.run_confirm(
			doc, {"amount": 75, "reason_account": "Rent - J", "pos_profile": "Nasr City"}, {("expenses", "create_expense"): fn}
		)
		self.assertEqual(doc.status, "Confirmed")
		self.assertIsNone(doc.error)
		self.assertEqual(out["result_name"], "EXP-7")

	def test_failed_request_of_every_action_kind_can_be_retried(self):
		bodies = {
			"purchase_request": ({"lines": [{"item_code": "MILK", "qty": 1}]}, ("purchase_request", "create_request"), {"request": {"name": "R"}}),
			"stock_transfer": (
				{"from_warehouse": "F", "to_warehouse": "D", "lines": [{"item_code": "MILK", "qty": 1}]},
				("stock_handover", "declare"),
				{"handover": {"name": "H"}},
			),
			"inventory_count": (
				{"warehouse": "W", "lines": [{"item_code": "MILK", "counted_qty": 1}]},
				("inventory_count", "submit_reconciliation"),
				{"stock_reconciliation": "SR"},
			),
		}
		for kind, (draft, key, result) in bodies.items():
			doc = FakeDoc(kind, status="Failed")
			with mock.patch.object(a, "today", return_value=TODAY):
				self.run_confirm(doc, draft, {key: mock.Mock(return_value=result)})
			self.assertEqual(doc.status, "Confirmed", kind)

	def test_invalid_draft_rolls_back_and_does_not_fail_the_request(self):
		doc = FakeDoc("expense")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {"amount": 0, "reason_account": "Rent - J"}, {("expenses", "create_expense"): mock.Mock()})
		self.assertEqual(doc.status, "Draft")

	def test_answered_request_has_nothing_to_confirm(self):
		doc = FakeDoc("stock_question", status="Answered")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {}, {("expenses", "create_expense"): mock.Mock()})

	def test_production_partial_failure_names_the_lines_already_made(self):
		doc = FakeDoc("production")
		fn = mock.Mock(
			side_effect=[{"results": [{"ok": True, "work_order": "WO-1"}]}, {"results": [{"ok": False, "error": "short on cream"}]}]
		)
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 1}, {"item_code": "C", "bom_name": "B2", "qty": 1}]}
		with self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertIn("WO-1", str(cm.exception))

	def test_production_retry_skips_the_lines_already_made(self):
		import json

		doc = FakeDoc("production")
		first = mock.Mock(
			side_effect=[{"results": [{"ok": True, "work_order": "WO-1"}]}, {"results": [{"ok": False, "error": "short on cream"}]}]
		)
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 3}, {"item_code": "C", "bom_name": "B2", "qty": 1}]}
		with self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): first})
		self.assertEqual(doc.status, "Failed")
		self.assertEqual(
			json.loads(doc.final_json)["_produced"], [{"item_code": "A", "qty": 3.0, "work_order": "WO-1"}]
		)
		again = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-2"}]})
		out, _l = self.run_confirm(doc, draft, {("manufacturing", "produce_now"): again})
		self.assertEqual([ln["item_code"] for ln in again.call_args.kwargs["lines"]], ["C"])
		self.assertEqual(doc.status, "Confirmed")
		self.assertEqual(out["result_name"], "WO-1")

	# Review of 493a727: a second confirm while the first is still producing.
	def test_production_being_posted_refuses_a_second_confirm(self):
		import datetime

		doc = FakeDoc("production", status="Posting")
		doc.modified = datetime.datetime.now()
		fn = mock.Mock()
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 1}]}
		with mock.patch("frappe.utils.now_datetime", return_value=doc.modified), self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertIn("being posted", str(cm.exception))
		fn.assert_not_called()

	def test_stale_posting_resumes_from_the_checkpoint(self):
		import datetime
		import json

		doc = FakeDoc("production", status="Posting")
		doc.modified = datetime.datetime.now() - datetime.timedelta(minutes=30)
		doc.final_json = json.dumps({"_produced": [{"item_code": "A", "qty": 3, "work_order": "WO-1"}]})
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-2"}]})
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 3}, {"item_code": "C", "bom_name": "B2", "qty": 1}]}
		with mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime.now()):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_count, 1)
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_code"], "C")
		self.assertEqual(doc.status, "Confirmed")

	def test_production_is_marked_posting_and_checkpointed_before_finishing(self):
		import json

		doc = FakeDoc("production")
		seen = []

		def produce(**kw):
			seen.append((doc.status, json.loads(doc.final_json)["_produced"]))
			return {"results": [{"ok": True, "work_order": f"WO-{len(seen)}"}]}

		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 1}, {"item_code": "C", "bom_name": "B2", "qty": 2}]}
		self.run_confirm(doc, draft, {("manufacturing", "produce_now"): mock.Mock(side_effect=produce)})
		self.assertEqual(seen[0], ("Posting", []))
		self.assertEqual(seen[1][0], "Posting")
		self.assertEqual([p["item_code"] for p in seen[1][1]], ["A"])

	def test_client_cannot_claim_lines_were_produced(self):
		doc = FakeDoc("production", status="Failed")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		draft = {
			"_produced": [{"item_code": "A", "qty": 5}],
			"lines": [{"item_code": "A", "bom_name": "B1", "qty": 5}],
		}
		self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_qty"], 5.0)

	def test_raised_qty_after_a_partial_run_produces_only_the_difference(self):
		import json

		doc = FakeDoc("production", status="Failed")
		doc.final_json = json.dumps({"_produced": [{"item_code": "A", "qty": 10, "work_order": "WO-1"}]})
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-2"}]})
		self.run_confirm(
			doc, {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 12}]}, {("manufacturing", "produce_now"): fn}
		)
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_qty"], 2.0)

	def test_a_crash_after_a_line_keeps_the_record_of_it(self):
		import json

		doc = FakeDoc("production")
		fn = mock.Mock(side_effect=[{"results": [{"ok": True, "work_order": "WO-1"}]}, RuntimeError("deadlock")])
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 1}, {"item_code": "C", "bom_name": "B2", "qty": 1}]}
		with self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(doc.status, "Failed")
		self.assertEqual([p["work_order"] for p in json.loads(doc.final_json)["_produced"]], ["WO-1"])

	def test_invalid_production_draft_returns_to_its_status(self):
		doc = FakeDoc("production", status="Failed")
		fn = mock.Mock()
		with self.assertRaises(Thrown):
			self.run_confirm(
				doc, {"lines": [{"item_code": "A", "bom_name": None, "qty": 1}]}, {("manufacturing", "produce_now"): fn}
			)
		fn.assert_not_called()
		self.assertEqual(doc.status, "Failed")


# ── G3: an answer is not a draft ───────────────────────────────────────────────────────


class FakeRequestDoc:
	def __init__(self, data):
		self.__dict__.update(data)
		self.name = "AST-2026-00009"
		self.status = data.get("status", "Draft")
		self.transcript = None
		self.saved = []

	def insert(self, **k):
		pass

	def save(self, **k):
		self.saved.append(self.status)


class AnsweredStatusTest(unittest.TestCase):
	def interpret(self, model_data, kinds=None):
		holder = {}

		def get_doc(data):
			holder["doc"] = FakeRequestDoc(data)
			return holder["doc"]

		context = ctx()
		if kinds:
			context["kinds"] = kinds
		settings = types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = types.ModuleType("jarz_pos.services.chat_media")
		with (
			mock.patch.dict(
				sys.modules,
				{"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media},
			),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch.object(a, "load_context", return_value=context),
			mock.patch.object(
				a, "call_claude", return_value={"data": model_data, "latency_ms": 5, "input_tokens": 1, "output_tokens": 1}
			),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(commit=mock.Mock()), create=True),
		):
			out = a.interpret("u@x", text="كام لبن في المخزن")
		return out, holder["doc"]

	def test_stock_question_is_answered(self):
		out, doc = self.interpret({"kind": "stock_question", "stock_question": {"item_codes": ["MILK"], "warehouse": ""}})
		self.assertEqual(out["kind"], "stock_question")
		self.assertEqual(doc.status, "Answered")
		self.assertEqual(out["draft"], None)
		self.assertTrue(out["rows"])

	def test_unsupported_and_capabilities_answer_are_answered(self):
		out, doc = self.interpret({"kind": "unsupported", "answer": None})
		self.assertEqual(doc.status, "Answered")
		self.assertIn("أقدر أساعدك", out["answer"])
		self.assertIn("طلب شراء", out["answer"])

	def test_a_disallowed_kind_ends_as_answered_not_draft(self):
		out, doc = self.interpret(purchase_raw(), kinds={"expense": True, "stock_question": True})
		self.assertEqual(out["kind"], "unsupported")
		self.assertEqual(doc.status, "Answered")

	def test_a_real_draft_stays_draft(self):
		out, doc = self.interpret(payment_raw())
		self.assertEqual(out["kind"], "supplier_payment")
		self.assertEqual(doc.status, "Draft")
		self.assertEqual(out["draft"]["outstanding_total"], 7200.0)


# ── G2: item pickers by kind ───────────────────────────────────────────────────────────


class SearchItemsTest(unittest.TestCase):
	def run_search(self, roles, kind, query="", limit=20, profiles=(), transfer_from=False):
		calls = []
		sql_calls = []

		def get_all(doctype, **kw):
			calls.append((doctype, kw))
			if doctype == "Item":
				return [{"name": "MILK", "item_name": "Milk", "stock_uom": "Litre"}]
			wanted = kw["filters"]["parent"][1]
			return [{"parent": p, "uom": u} for p in wanted for u in ("Carton", "Litre") if p == "MILK"]

		def sql(query_text, params=None, as_dict=False):
			sql_calls.append((query_text, params))
			return [{"name": "TIRA", "bom_name": "BOM-TIRA-001", "item_name": "Tiramisu", "stock_uom": "Nos"}]

		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: list(profiles)
		sides = {"from": [{"warehouse": "F", "label": "F"}] if transfer_from else [], "to": []}
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=list(roles), create=True),
			mock.patch.object(frappe, "get_all", side_effect=get_all, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(sql=sql), create=True),
			mock.patch.object(a, "transfer_sides", return_value=sides),
		):
			out = a.search_items("u@x", query=query, kind=kind, limit=limit)
		return out, calls, sql_calls

	def item_call(self, calls):
		return next(kw for dt, kw in calls if dt == "Item")

	def test_flags_per_kind(self):
		expect = {
			"inventory_count": ("Stock Manager", "is_stock_item"),
			"purchase_invoice": ("Purchase Manager", "is_purchase_item"),
			"purchase_request": ("POS User", "is_purchase_item"),
		}
		for kind, (role, flag) in expect.items():
			out, calls, _s = self.run_search({role}, kind)
			filters = self.item_call(calls)["filters"]
			self.assertEqual(filters, {"disabled": 0, flag: 1}, kind)
			self.assertEqual(out["items"][0]["item_code"], "MILK")
			self.assertEqual(out["items"][0]["uoms"], ["Litre", "Carton"])
			self.assertIsNone(out["items"][0]["bom_name"])

	def test_transfer_uses_stock_items_and_its_own_gate(self):
		out, calls, _s = self.run_search({"Guest"}, "stock_transfer", transfer_from=True)
		self.assertEqual(self.item_call(calls)["filters"], {"disabled": 0, "is_stock_item": 1})
		with self.assertRaises(Thrown):
			self.run_search({"JARZ Manager"}, "stock_transfer", transfer_from=False)

	def test_production_returns_bom_items_only(self):
		out, calls, sql_calls = self.run_search({"Manufacturing Manager"}, "production", query="tira")
		self.assertEqual(out["items"][0]["bom_name"], "BOM-TIRA-001")
		self.assertEqual(out["items"][0]["item_code"], "TIRA")
		sql_text, params = sql_calls[0]
		self.assertIn("b.is_default = 1", sql_text)
		self.assertIn("b.is_active = 1", sql_text)
		self.assertIn("i.disabled = 0", sql_text)
		self.assertEqual(params["like"], "%tira%")
		self.assertFalse([c for c in calls if c[0] == "Item"])

	def test_query_matches_code_or_name(self):
		_o, calls, _s = self.run_search({"Stock Manager"}, "inventory_count", query="  mil  ")
		or_filters = self.item_call(calls)["or_filters"]
		self.assertEqual(or_filters, [["Item", "name", "like", "%mil%"], ["Item", "item_name", "like", "%mil%"]])
		_o, calls, _s = self.run_search({"Stock Manager"}, "inventory_count", query="")
		self.assertIsNone(self.item_call(calls)["or_filters"])

	def test_like_wildcards_in_the_query_are_escaped(self):
		self.assertEqual(a._like("50%_off"), "%50\\%\\_off%")

	def test_limit_is_clamped(self):
		_o, calls, _s = self.run_search({"Stock Manager"}, "inventory_count", limit=5000)
		self.assertEqual(self.item_call(calls)["limit_page_length"], 100)
		_o, calls, _s = self.run_search({"Stock Manager"}, "inventory_count", limit="abc")
		self.assertEqual(self.item_call(calls)["limit_page_length"], 20)

	def test_gate_is_the_kinds_gate(self):
		with self.assertRaises(Thrown):
			self.run_search({"Sales User"}, "purchase_invoice", profiles=["Nasr City"])
		with self.assertRaises(Thrown):
			self.run_search({"POS User"}, "production")
		with self.assertRaises(Thrown):
			self.run_search({"Guest"}, "inventory_count")

	def test_unknown_or_blank_kind(self):
		for kind in ("", "expense", "stock_question", "hack"):
			with self.assertRaises(Thrown):
				self.run_search({"JARZ Manager"}, kind)


if __name__ == "__main__":
	unittest.main()
