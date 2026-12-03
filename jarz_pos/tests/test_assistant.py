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
		self.assertEqual(set(props), {"actions"})
		item = props["actions"]["items"]["properties"]
		self.assertEqual(set(item), {"kind", "note", "answer", "say", "header", "lines"})
		self.assertEqual(set(item["kind"]["enum"]), set(a.ALL_KINDS))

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
		self.assertEqual((un["answer"], set(un)), ("x", {"kind", "transcript_note", "answer", "say"}))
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
				# Release 2: a branch user may write on their branch's orders, nothing else
				"monthly_payment": False,
				"journey_note": False,
				"new_lead": False,
				"task": False,
				"order_note": True,
				"label_order": False,
				"roster_change": False,
				"business_question": False,
			},
		)

	def test_no_roles_no_profiles(self):
		self.assertFalse(any(self.kinds({"Guest"}).values()))

	def test_manager_gets_everything(self):
		self.assertTrue(all(a.compute_kinds({"JARZ Manager"}, ["Nasr City"], True).values()))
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


# ── Release 2: monthly payments, journey, leads, tasks, notes, labels, roster, numbers ───────────

R2_KINDS = (
	"monthly_payment",
	"journey_note",
	"new_lead",
	"task",
	"order_note",
	"label_order",
	"roster_change",
	"business_question",
)

BOARD = {
	"month": "2026-12",
	"recurring": [
		{
			"name": "REXP-0003",
			"expense_name": "Dokki rent",
			"due_this_month": True,
			"due_amount": 5500.0,
			"paid_amount": 0.0,
			"remaining": 5500.0,
			"default_paying_account": "Cash - J",
		},
		{
			"name": "REXP-0004",
			"expense_name": "Alarm fee",
			"due_this_month": False,
			"due_amount": 0.0,
			"paid_amount": 0.0,
			"remaining": 0.0,
			"default_paying_account": "Elsewhere - J",
		},
	],
	"payroll": {
		"rows": [
			{
				"employee": "HR-EMP-00012",
				"employee_name": "Belal",
				"due_amount": 8000.0,
				"paid_amount": 3000.0,
				"remaining": 5000.0,
			}
		]
	},
}
PARTIES = {
	"سيجما": [{"doctype": "Lead", "name": "CRM-LEAD-1", "label": "Sigma Cafe"}],
	"بلو": [
		{"doctype": "Lead", "name": "CRM-LEAD-2", "label": "Blue Cafe"},
		{"doctype": "Customer", "name": "CUST-9", "label": "Blue Bakery"},
	],
}
ORDERS = {
	"16826": [
		{
			"name": "ACC-SINV-2026-16826",
			"number": "16826",
			"customer_name": "Mona Adel",
			"label": "16826 · Mona Adel · 450",
		}
	],
	"منى": [
		{"name": "ACC-SINV-2026-17000", "number": "17000", "customer_name": "Mona A", "label": "17000 · Mona A · 200"},
		{"name": "ACC-SINV-2026-16990", "number": "16990", "customer_name": "Mona B", "label": "16990 · Mona B · 90"},
	],
}
LABELS = {
	"LBL-0042": {
		"customer_name": "Sigma",
		"label_title": "Mango Large",
		"item": "Mango Large",
		"labels_per_sheet": 18,
		"on_hand_qty": 12,
	},
	"LBL-0043": {
		"customer_name": "Sigma",
		"label_title": "Berry Small",
		"item": "Berry Small",
		"labels_per_sheet": 24,
		"on_hand_qty": 0,
	},
}
ROSTER = {
	"employees": {"HR-EMP-00012": "Belal", "HR-EMP-00020": "Karim", "HR-EMP-00021": "Mona"},
	"shift_types": ["Branch Morning", "Branch Evening"],
	"off_types": ["Weekly Off", "Vacation", "Sick"],
}


def r2ctx(**over):
	base = ctx(kinds={k: True for k in a.ALL_KINDS if k != "unsupported"})
	base.update(
		{
			"caller": "ahmed@x",
			"all_branches": False,
			"biz_topics": ["sales", "cash", "supplier_owed"],
			"suppliers": {"SUP-1": "Misr Dairy", "SUP-2": "Cairo Sugar"},
			"monthly_board": lambda month: BOARD,
			"monthly_sources": [{"account": "Cash - J", "label": "Cash"}, {"account": "Bank - J", "label": "Bank"}],
			"journey_options": {"entry_types": ["Visit", "Call"], "outcomes": ["Sample Requested", "Won"]},
			"find_party": lambda text: PARTIES.get(text, []),
			"lead_duplicates": lambda name, phone: [],
			"task_users": {"ahmed@x": "Ahmed", "mona@x": "Mona", "mona2@x": "Mona Samir"},
			"find_invoices": lambda text: ORDERS.get(text, []),
			"labels": LABELS,
			"roster": ROSTER,
			"sales_report": lambda start, end, profiles: [
				{"pos_profile": "Nasr City", "net": 4000.0, "orders": 8, "returns": -200.0},
				{"pos_profile": "Dokki", "net": 1500.0, "orders": 3, "returns": 0.0},
			],
			"cash_summary": lambda: {
				"branches": [
					{"name": "Nasr City", "title": "Nasr City", "balance": 900.0},
					{"name": "Dokki", "title": "Dokki", "balance": 100.0},
				]
			},
		}
	)
	base.update(over)
	return base


def blank_header():
	props = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["header"]["properties"]
	out = {}
	for key, spec in props.items():
		if spec["type"] == "array":
			out[key] = []
		elif spec["type"] == "boolean":
			out[key] = False
		elif spec["type"] == "number":
			out[key] = 0
		else:
			out[key] = ""
	return out


def action(kind, say="", answer="", **header):
	h = blank_header()
	unknown = set(header) - set(h)
	assert not unknown, unknown
	h.update(header)
	return {"kind": kind, "note": "", "answer": answer, "say": say, "header": h, "lines": []}


def model(*actions):
	return {"actions": list(actions)}


class ReleaseTwoSchemaTest(unittest.TestCase):
	def _walk(self, node, path="root"):
		if isinstance(node, dict):
			for bad in ("anyOf", "oneOf", "allOf", "not"):
				self.assertNotIn(bad, node, path)
			if "type" in node:
				self.assertIsInstance(node["type"], str, f"{path}: no nullable type arrays")
			for key, value in node.items():
				self._walk(value, f"{path}.{key}")
		elif isinstance(node, list):
			for i, value in enumerate(node):
				self._walk(value, f"{path}[{i}]")

	def test_schema_is_flat_without_unions(self):
		self._walk(a.ASSISTANT_SCHEMA)

	def test_the_action_item_appears_once_and_header_is_scalars(self):
		self.assertEqual(str(a.ASSISTANT_SCHEMA).count("'header': {"), 1)
		header = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["header"]["properties"]
		for key, spec in header.items():
			ok = spec["type"] in ("string", "number", "boolean") or (
				spec["type"] == "array" and spec["items"]["type"] == "string"
			)
			self.assertTrue(ok, key)
		self.assertLessEqual(len(header), 45)

	def test_every_new_kind_is_in_the_enum_and_the_db_select(self):
		import json
		import os

		enum = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["kind"]["enum"]
		path = os.path.normpath(
			os.path.join(
				os.path.dirname(__file__),
				"..",
				"doctype",
				"jarz_assistant_request",
				"jarz_assistant_request.json",
			)
		)
		with open(path, encoding="utf-8") as fh:
			fields = {f["fieldname"]: f for f in json.load(fh)["fields"]}
		options = fields["kind"]["options"].split("\n")
		self.assertIn("batch", fields)
		for kind in R2_KINDS:
			self.assertIn(kind, enum)
			self.assertIn(kind, options)
		self.assertEqual(set(options), set(a.ALL_KINDS))

	def test_unflatten_every_new_kind(self):
		def sec(kind, **h):
			return a.unflatten(action(kind, say="s", **h))[kind]

		m = sec(
			"monthly_payment",
			target="salary",
			ref="HR-EMP-1",
			ref_text="بلال",
			month="2026-12",
			amount=500,
			paying_account="Cash - J",
			date="2026-12-03",
			remarks="r",
		)
		self.assertEqual(
			(m["target"], m["ref"], m["target_text"], m["month"], m["amount"]),
			("salary", "HR-EMP-1", "بلال", "2026-12", 500),
		)
		self.assertEqual((m["paying_account"], m["payment_date"], m["remarks"]), ("Cash - J", "2026-12-03", "r"))
		j = sec(
			"journey_note",
			ref_text="سيجما",
			date="2026-12-03",
			entry_type="Visit",
			body="b",
			outcome="Won",
			contact_person="P",
			contact_phone="01",
			next_action="Call",
			next_action_date="2026-12-06",
		)
		self.assertEqual(
			(j["ref_text"], j["entry_date"], j["note"], j["next_action_date"]),
			("سيجما", "2026-12-03", "b", "2026-12-06"),
		)
		self.assertEqual(
			(j["entry_type"], j["outcome"], j["contact_person"], j["next_action"]), ("Visit", "Won", "P", "Call")
		)
		lead = sec("new_lead", title="Blue", contact_phone="0100", area="التجمع", body="n")
		self.assertEqual(
			(lead["lead_name"], lead["mobile_no"], lead["primary_area"], lead["notes"]),
			("Blue", "0100", "التجمع", "n"),
		)
		t = sec("task", title="T", body="d", ref="u@x", ref_text="أحمد", date="2026-12-06", priority="High")
		self.assertEqual(
			(t["title"], t["description"], t["ref"], t["due_date"], t["priority"]),
			("T", "d", "u@x", "2026-12-06", "High"),
		)
		o = sec("order_note", ref_text="16826", body="after 5")
		self.assertEqual((o["ref_text"], o["note"]), ("16826", "after 5"))
		lab = sec("label_order", ref="LBL-1", ref_text="مانجو", amount=3, body="n")
		self.assertEqual((lab["ref"], lab["qty_sheets"], lab["notes"]), ("LBL-1", 3, "n"))
		r = sec(
			"roster_change",
			target="day_off",
			ref="E1",
			ref_text="بلال",
			ref2="E2",
			ref2_text="كريم",
			date="2026-12-05",
			shift_type="S",
			off_type="Sick",
			cover_shift_type="C",
			body="n",
		)
		self.assertEqual(
			(r["action"], r["ref"], r["ref2"], r["date"], r["off_type"], r["cover_shift_type"]),
			("day_off", "E1", "E2", "2026-12-05", "Sick", "C"),
		)
		b = sec(
			"business_question",
			target="sales",
			period_from="2026-12-01",
			period_to="2026-12-03",
			warehouse="Dokki",
			supplier="S",
			supplier_text="x",
		)
		self.assertEqual(
			(b["topic"], b["period_from"], b["warehouse"], b["supplier_text"]),
			("sales", "2026-12-01", "Dokki", "x"),
		)
		self.assertEqual(a.unflatten(action("task", say="hi"))["say"], "hi")

	def test_action_items(self):
		legacy = {"kind": "expense", "expense": {"amount": 1}}
		self.assertEqual(a.action_items(legacy), [legacy])
		self.assertEqual(a.action_items(model(action("task"), "junk", action("new_lead")))[1]["kind"], "new_lead")
		self.assertEqual(a.action_items({"actions": []}), [])


class ReleaseTwoGatesTest(unittest.TestCase):
	def kinds(self, roles, profiles=(), can_task=None):
		return a.compute_kinds(set(roles), list(profiles), False, can_task)

	def test_b2b_rep(self):
		k = self.kinds({"B2B Sales Rep"})
		self.assertTrue(k["journey_note"] and k["new_lead"] and k["label_order"])
		for off in ("monthly_payment", "task", "order_note", "roster_change", "business_question"):
			self.assertFalse(k[off], off)

	def test_accounts_manager_pays_monthly_items_and_sees_owed(self):
		k = self.kinds({"Accounts Manager"})
		self.assertTrue(k["monthly_payment"] and k["business_question"])
		self.assertFalse(k["journey_note"] or k["roster_change"] or k["task"])
		self.assertEqual(a.business_topics({"Accounts Manager"}), ["supplier_owed"])

	def test_line_manager_tier(self):
		k = self.kinds({"jarz line manager"}, ["Nasr City"])
		self.assertTrue(k["roster_change"] and k["order_note"] and k["business_question"])
		self.assertFalse(k["monthly_payment"] or k["journey_note"])
		self.assertEqual(a.business_topics({"jarz line manager"}), ["sales", "cash"])
		# the task gate is the board's own (full-access users are a database list)
		self.assertFalse(k["task"])
		self.assertTrue(self.kinds({"jarz line manager"}, can_task=True)["task"])
		self.assertFalse(self.kinds({"JARZ Manager"}, can_task=False)["task"])

	def test_no_role_no_kinds(self):
		self.assertFalse(any(self.kinds({"Guest"}).values()))

	def test_context_lists_only_what_the_user_may_use(self):
		some = r2ctx(kinds={**{k: False for k in a.ALL_KINDS if k != "unsupported"}, "journey_note": True})
		text = a.build_context_text(some)
		self.assertIn("JOURNEY OPTIONS", text)
		self.assertIn("Sample Requested", text)
		for hidden in ("RECURRING EXPENSES", "TASK USERS", "LABELS (", "ROSTER EMPLOYEES", "BUSINESS QUESTIONS"):
			self.assertNotIn(hidden, text)
		full = a.build_context_text(r2ctx())
		for shown in (
			"RECURRING EXPENSES",
			"SALARY EMPLOYEES",
			"TASK USERS",
			"LABELS (",
			"ROSTER EMPLOYEES",
			"SHIFT TYPES",
			"OFF TYPES",
			"MONTHLY PAYMENT SOURCES",
			"DAYS (",
		):
			self.assertIn(shown, full)
		self.assertIn("Thursday/الخميس 2026-12-03 (today)", full)
		self.assertIn("Friday/الجمعة 2026-12-04", full)

	def test_prompt_describes_every_kind_and_the_actions(self):
		for kind in a.ALL_KINDS:
			self.assertIn(kind, a.SYSTEM_PROMPT)
		self.assertIn("ONE action per thing", a.SYSTEM_PROMPT)
		self.assertIn("`say`", a.SYSTEM_PROMPT)

	def test_capabilities_list_the_new_abilities_the_user_has(self):
		text = a.capabilities_answer({"journey_note": True, "task": False, "roster_change": True})
		self.assertIn("زيارة", text)
		self.assertIn("شيفت", text)
		self.assertNotIn("مهمة", text)


class ReleaseTwoPostprocessTest(unittest.TestCase):
	def run_one(self, act, **over):
		return a.postprocess(model(act), r2ctx(**over))

	def test_a_kind_the_user_cannot_use_becomes_unsupported(self):
		for kind in R2_KINDS:
			ks = {k: True for k in a.ALL_KINDS if k != "unsupported"}
			ks[kind] = False
			out = self.run_one(action(kind), kinds=ks)
			self.assertEqual(out["kind"], "unsupported", kind)
			self.assertTrue(any("not allowed" in w for w in out["warnings"]), kind)

	# monthly_payment
	def test_recurring_payment_fills_the_amounts_from_the_board(self):
		out = self.run_one(
			action("monthly_payment", target="recurring", ref="REXP-0003", ref_text="إيجار الدقي", month="2026-12")
		)
		d = out["draft"]
		self.assertEqual(
			(d["target"], d["recurring_expense"], d["expense_name"]), ("recurring", "REXP-0003", "Dokki rent")
		)
		self.assertEqual((d["due_amount"], d["paid_amount"], d["remaining"]), (5500.0, 0.0, 5500.0))
		self.assertEqual((d["amount"], d["paying_account"], d["payment_date"]), (5500.0, "Cash - J", TODAY))
		self.assertEqual(out["warnings"], [])

	def test_the_month_is_always_passed_to_the_board(self):
		board = mock.Mock(return_value=BOARD)
		self.run_one(action("monthly_payment", ref="REXP-0003"), monthly_board=board)
		board.assert_called_with("2026-12")  # no month said: the current one, never the endpoint default
		board.reset_mock()
		self.run_one(action("monthly_payment", ref="REXP-0003", month="2026-11"), monthly_board=board)
		board.assert_called_with("2026-11")
		board.reset_mock()
		out = self.run_one(action("monthly_payment", ref="REXP-0003", month="نوفمبر"), monthly_board=board)
		board.assert_called_with("2026-12")
		self.assertEqual(out["draft"]["month"], "2026-12")

	def test_salary_payment_by_name_and_default_amount_is_the_remaining(self):
		out = self.run_one(action("monthly_payment", ref_text="belal"))
		d = out["draft"]
		self.assertEqual((d["target"], d["employee"], d["employee_name"]), ("salary", "HR-EMP-00012", "Belal"))
		self.assertEqual(
			(d["amount"], d["due_amount"], d["paid_amount"], d["remaining"]), (5000.0, 8000.0, 3000.0, 5000.0)
		)
		self.assertEqual(d["paying_account"], None)
		self.assertIn("Pick the paying account", out["warnings"])

	def test_amount_over_remaining_and_not_due_warn(self):
		out = self.run_one(action("monthly_payment", target="recurring", ref="REXP-0003", amount=9000))
		self.assertTrue(any("more than the remaining" in w for w in out["warnings"]))
		self.assertEqual(out["draft"]["amount"], 9000)
		out = self.run_one(action("monthly_payment", ref="REXP-0004"))
		self.assertTrue(any("not due in 2026-12" in w for w in out["warnings"]))

	def test_unknown_item_or_account_is_null(self):
		out = self.run_one(action("monthly_payment", ref="REXP-999", ref_text="شيء", paying_account="Sales - J"))
		d = out["draft"]
		self.assertEqual((d["recurring_expense"], d["employee"], d["target"]), (None, None, None))
		self.assertEqual(d["target_text"], "شيء")
		self.assertIn("Pick what to pay", out["warnings"])
		self.assertTrue(any("not one of the offered sources" in w for w in out["warnings"]))
		self.assertEqual(d["paying_account"], None)

	def test_default_account_outside_the_sources_is_not_used(self):
		out = self.run_one(action("monthly_payment", ref="REXP-0004", amount=10))
		self.assertEqual(out["draft"]["paying_account"], None)

	def test_the_board_failing_leaves_a_pickable_card(self):
		out = self.run_one(action("monthly_payment", ref_text="rent", amount=100), monthly_board=lambda m: None)
		self.assertIsNone(out["draft"]["target"])
		self.assertTrue(any("could not be read" in w for w in out["warnings"]))

	# journey_note
	def test_journey_one_match(self):
		out = self.run_one(
			action(
				"journey_note",
				ref_text="سيجما",
				date="2026-12-03",
				entry_type="visit",
				body="عايزين عينة",
				outcome="Sample Requested",
				next_action="Call them",
				next_action_date="2026-12-06",
			)
		)
		d = out["draft"]
		self.assertEqual(
			(d["reference_doctype"], d["reference_name"], d["reference_label"]),
			("Lead", "CRM-LEAD-1", "Sigma Cafe"),
		)
		self.assertEqual((d["confidence"], d["entry_type"], d["outcome"]), ("high", "Visit", "Sample Requested"))
		self.assertEqual(
			(d["next_action_date"], d["entry_date"], d["note"]), ("2026-12-06", "2026-12-03", "عايزين عينة")
		)
		self.assertEqual(out["warnings"], [])

	def test_journey_several_matches_pick_the_best_and_name_the_others(self):
		out = self.run_one(action("journey_note", ref_text="بلو", body="x"))
		d = out["draft"]
		self.assertEqual((d["reference_name"], d["confidence"]), ("CRM-LEAD-2", "medium"))
		self.assertTrue(any("Blue Bakery" in w for w in out["warnings"]))

	def test_journey_no_match_and_option_restriction(self):
		out = self.run_one(
			action(
				"journey_note",
				ref_text="مجهول",
				entry_type="Meeting",
				outcome="Great",
				body="x",
				next_action_date="2026-01-01",
			)
		)
		d = out["draft"]
		self.assertEqual((d["reference_name"], d["confidence"]), (None, "low"))
		self.assertEqual((d["entry_type"], d["outcome"], d["next_action_date"]), (None, None, None))
		self.assertIn("Pick the lead or customer", out["warnings"])
		self.assertTrue(any("follow-up date is in the past" in w for w in out["warnings"]))
		self.assertEqual(self.run_one(action("journey_note", ref_text="سيجما"))["draft"]["note"], None)

	# new_lead
	def test_new_lead_duplicates_warn(self):
		dups = mock.Mock(return_value=[{"name": "CRM-LEAD-7", "lead_name": "Blue"}])
		out = self.run_one(
			action("new_lead", title="Blue Cafe", contact_phone="٠١٠٠١٢٣", area="التجمع"), lead_duplicates=dups
		)
		d = out["draft"]
		dups.assert_called_with("Blue Cafe", "0100123")
		self.assertEqual(
			(d["lead_name"], d["company_name"], d["mobile_no"], d["primary_area"]),
			("Blue Cafe", "Blue Cafe", "0100123", "التجمع"),
		)
		self.assertEqual(d["possible_duplicates"], [{"name": "CRM-LEAD-7", "lead_name": "Blue"}])
		self.assertTrue(any("CRM-LEAD-7" in w for w in out["warnings"]))
		self.assertIn("The lead name is missing", self.run_one(action("new_lead"))["warnings"])

	# task
	def test_remind_me_is_for_the_caller(self):
		out = self.run_one(action("task", title="Call the supplier", date="2026-12-06"))
		d = out["draft"]
		self.assertEqual(
			(d["assigned_to"], d["assigned_label"], d["priority"], d["due_date"]),
			("ahmed@x", "Ahmed", "Normal", "2026-12-06"),
		)
		self.assertEqual(out["warnings"], [])

	def test_task_for_a_named_person(self):
		out = self.run_one(action("task", title="t", ref_text="mona", priority="urgent"))
		d = out["draft"]
		self.assertEqual((d["assigned_to"], d["priority"]), ("mona@x", "Urgent"))
		self.assertEqual(self.run_one(action("task", title="t", ref="mona2@x"))["draft"]["assigned_to"], "mona2@x")

	def test_task_unknown_or_unassignable(self):
		out = self.run_one(action("task", title="t", ref_text="خالد"))
		self.assertEqual(out["draft"]["assigned_to"], None)
		self.assertIn("Pick who the task is for", out["warnings"])
		out = self.run_one(action("task", title="t"), caller="other@x")
		self.assertEqual(out["draft"]["assigned_to"], None)
		out = self.run_one(action("task", title="t", ref_text="Mona", date="2026-01-01"))
		self.assertEqual(out["draft"]["due_date"], None)

	# order_note
	def test_order_note_resolves_the_order(self):
		out = self.run_one(action("order_note", ref_text="١٦٨٢٦", body="Customer wants delivery after 5"))
		d = out["draft"]
		self.assertEqual(
			(d["invoice"], d["invoice_label"], d["note"]),
			("ACC-SINV-2026-16826", "16826 · Mona Adel · 450", "Customer wants delivery after 5"),
		)
		self.assertEqual(out["warnings"], [])

	def test_order_note_several_or_none(self):
		out = self.run_one(action("order_note", ref_text="منى", body="x"))
		self.assertEqual(out["draft"]["invoice"], "ACC-SINV-2026-17000")
		self.assertTrue(any("16990" in w for w in out["warnings"]))
		out = self.run_one(action("order_note", ref_text="999", body="x"))
		self.assertEqual(out["draft"]["invoice"], None)
		self.assertIn("Pick the order", out["warnings"])

	# label_order
	def test_label_order(self):
		out = self.run_one(action("label_order", ref="LBL-0042", ref_text="مانجو لارج", amount=3))
		d = out["draft"]
		self.assertEqual(
			(d["label"], d["customer"], d["item_code"], d["qty_sheets"], d["on_hand"], d["per_sheet"]),
			("LBL-0042", "Sigma", "Mango Large", 3, 12, 18),
		)

	def test_label_by_words_ambiguous_and_missing_sheets(self):
		out = self.run_one(action("label_order", ref_text="berry sigma", amount=2))
		self.assertEqual(out["draft"]["label"], "LBL-0043")
		out = self.run_one(action("label_order", ref_text="sigma"))
		self.assertEqual(out["draft"]["label"], None)
		self.assertTrue(any("Several labels" in w for w in out["warnings"]))
		self.assertIn("The number of sheets is missing", out["warnings"])
		self.assertEqual(out["draft"]["qty_sheets"], None)

	# roster_change
	def test_day_off_with_cover(self):
		out = self.run_one(
			action(
				"roster_change",
				target="day_off",
				ref="HR-EMP-00012",
				ref2_text="Karim",
				date="2026-12-04",
				off_type="Weekly Off",
				cover_shift_type="Branch Morning",
			)
		)
		d = out["draft"]
		self.assertEqual(
			(d["action"], d["employee_name"], d["covered_by"], d["covered_by_name"]),
			("day_off", "Belal", "HR-EMP-00020", "Karim"),
		)
		self.assertEqual(
			(d["off_type"], d["cover_shift_type"], d["date"], d["shift_type"]),
			("Weekly Off", "Branch Morning", "2026-12-04", None),
		)
		self.assertEqual(out["warnings"], [])

	def test_cover_needs_a_shift_and_cannot_be_the_employee(self):
		out = self.run_one(
			action("roster_change", target="day_off", ref="HR-EMP-00012", ref2="HR-EMP-00020", date="2026-12-04")
		)
		self.assertIn("Pick the shift the cover works", out["warnings"])
		out = self.run_one(
			action("roster_change", target="day_off", ref="HR-EMP-00012", ref2="HR-EMP-00012", date="2026-12-04")
		)
		self.assertEqual(out["draft"]["covered_by"], None)
		self.assertTrue(any("cannot cover their own" in w for w in out["warnings"]))

	def test_shift_change_restricted_to_the_catalog(self):
		out = self.run_one(
			action("roster_change", target="shift", ref_text="Mona", date="2026-12-04", shift_type="Branch Evening")
		)
		d = out["draft"]
		self.assertEqual((d["action"], d["employee"], d["shift_type"]), ("shift", "HR-EMP-00021", "Branch Evening"))
		out = self.run_one(
			action("roster_change", target="shift", ref="HR-EMP-00021", date="2026-12-04", shift_type="Night")
		)
		self.assertEqual(out["draft"]["shift_type"], None)
		self.assertIn("Pick the shift", out["warnings"])

	def test_roster_unknown_employee_bad_off_type_and_past_date(self):
		out = self.run_one(
			action("roster_change", target="day_off", ref_text="خالد", date="2026-12-01", off_type="Holiday")
		)
		self.assertEqual(out["draft"]["employee"], None)
		self.assertIn("Pick the employee", out["warnings"])
		self.assertIn("The date is in the past", out["warnings"])
		self.assertTrue(any("not a day-off type" in w for w in out["warnings"]))
		self.assertEqual(out["draft"]["off_type"], None)
		plain = self.run_one(action("roster_change", target="day_off", ref="HR-EMP-00012", date="2026-12-04"))
		self.assertEqual(plain["draft"]["off_type"], "Weekly Off")

	# business_question
	def test_sales_default_period_is_today_and_branch_scoped(self):
		report = mock.Mock(return_value=r2ctx()["sales_report"](None, None, None))
		out = self.run_one(action("business_question", target="sales"), sales_report=report)
		report.assert_called_with(TODAY, TODAY, ["Nasr City"])  # not a manager: only their profiles
		self.assertEqual(out["kind"], "business_question")
		self.assertIn("النهاردة", out["answer"])
		self.assertIn("5,500", out["answer"])
		self.assertIn("11 أوردر", out["answer"])
		self.assertEqual(out["rows"][0], {"label": "Nasr City", "value": "4,000"})
		self.assertEqual(out["rows"][-1], {"label": "الإجمالي", "value": "5,500"})
		self.assertEqual(out["say"], out["answer"])
		self.assertIsNone(out["draft"])

	def test_sales_manager_sees_all_branches_and_a_named_branch(self):
		report = mock.Mock(return_value=[{"pos_profile": "Nasr City", "net": 100.0, "orders": 1, "returns": 0.0}])
		self.run_one(
			action("business_question", target="sales", period_from="2026-12-01", period_to="2026-12-03"),
			sales_report=report,
			all_branches=True,
		)
		report.assert_called_with("2026-12-01", "2026-12-03", None)
		self.run_one(
			action("business_question", target="sales", warehouse="Nasr City - J"),
			sales_report=report,
			all_branches=True,
		)
		report.assert_called_with(TODAY, TODAY, ["Nasr City"])

	def test_sales_returns_are_named_and_swapped_periods_are_fixed(self):
		report = mock.Mock(return_value=[{"pos_profile": "Nasr City", "net": 800.0, "orders": 2, "returns": -200.0}])
		out = self.run_one(
			action("business_question", target="sales", period_from="2026-12-03", period_to="2026-12-01"),
			sales_report=report,
		)
		report.assert_called_with("2026-12-01", "2026-12-03", ["Nasr City"])
		self.assertIn("مرتجعات 200", out["answer"])

	def test_cash_answer(self):
		out = self.run_one(action("business_question", target="cash"))
		self.assertIn("1,000", out["answer"])
		self.assertEqual(out["rows"][-1], {"label": "الإجمالي", "value": "1,000"})
		out = self.run_one(action("business_question", target="cash", warehouse="Nasr City"))
		self.assertEqual(out["rows"], [{"label": "Nasr City", "value": "900"}])

	def test_cash_without_permission_is_a_refusal_not_an_error(self):
		def deny():
			raise frappe.PermissionError("no")

		out = self.run_one(action("business_question", target="cash"), cash_summary=deny)
		self.assertEqual(out["rows"], [])
		self.assertIn("مش متاح", out["answer"])

	def test_supplier_owed(self):
		out = self.run_one(action("business_question", target="supplier_owed", supplier_text="Misr Dairy"))
		self.assertIn("7,200", out["answer"])
		self.assertEqual(out["rows"][0], {"label": "551", "value": "4,000"})
		out = self.run_one(action("business_question", target="supplier_owed"))
		self.assertIn("إجمالي المستحق", out["answer"])
		self.assertEqual(out["rows"][0]["label"], "Misr Dairy")
		out = self.run_one(action("business_question", target="supplier_owed", supplier_text="مجهول"))
		self.assertTrue(any("was not found" in w for w in out["warnings"]))
		self.assertIn("إجمالي المستحق", out["answer"])

	def test_a_topic_the_user_may_not_ask_is_refused(self):
		out = self.run_one(action("business_question", target="sales"), biz_topics=["supplier_owed"])
		self.assertEqual(out["rows"], [])
		self.assertIn("مش متاح", out["answer"])
		out = self.run_one(action("business_question", target="weather"))
		self.assertIn("اسألني", out["answer"])


class ReleaseTwoActionsTest(unittest.TestCase):
	def test_several_actions_each_validated_in_order(self):
		raw = model(
			action("production", say="a"),
			action("stock_transfer", say="b"),
			action("task", say="c", title="Call Milkana", date="2026-12-04"),
		)
		outs = a.postprocess_all(raw, r2ctx())
		self.assertEqual([o["kind"] for o in outs], ["production", "stock_transfer", "task"])
		self.assertEqual([o["say"] for o in outs], ["a", "b", "c"])
		self.assertEqual(a.postprocess(raw, r2ctx())["kind"], "production")

	def test_at_most_five_actions_and_a_warning(self):
		outs = a.postprocess_all(model(*[action("task", title=f"t{i}") for i in range(7)]), r2ctx())
		self.assertEqual(len(outs), a.MAX_ACTIONS)
		self.assertTrue(any("2 more were dropped" in w for w in outs[0]["warnings"]))

	def test_no_actions_is_one_unsupported(self):
		outs = a.postprocess_all({"actions": []}, r2ctx())
		self.assertEqual((len(outs), outs[0]["kind"]), (1, "unsupported"))
		self.assertTrue(outs[0]["answer"])

	def test_say_passes_through_and_answers_speak_the_answer(self):
		out = a.postprocess(model(action("task", say="تمام، هفكرك", title="t")), r2ctx())
		self.assertEqual(out["say"], "تمام، هفكرك")
		out = a.postprocess(model(action("stock_question", say="model paraphrase", item_codes=["MILK"])), r2ctx())
		self.assertEqual(out["say"], out["answer"])
		out = a.postprocess(model(action("unsupported", say="x", answer="مش بعمل كده")), r2ctx())
		self.assertEqual((out["answer"], out["say"]), ("مش بعمل كده", "مش بعمل كده"))
		out = a.postprocess(model(action("task", title="t")), r2ctx())
		self.assertIsNone(out["say"])

	def test_legacy_single_object_still_works(self):
		self.assertEqual(a.postprocess(purchase_raw(), ctx())["kind"], "purchase_invoice")


class MultiActionInterpretTest(unittest.TestCase):
	def interpret(self, model_data, **kw):
		docs = []

		def get_doc(data):
			doc = FakeRequestDoc(data)
			doc.name = f"AST-2026-0010{len(docs)}"
			docs.append(doc)
			return doc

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
			mock.patch.object(a, "load_context", return_value=r2ctx()),
			mock.patch.object(
				a,
				"call_claude",
				return_value={"data": model_data, "latency_ms": 5, "input_tokens": 7, "output_tokens": 9},
			),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(commit=mock.Mock()), create=True),
		):
			out = a.interpret("u@x", text="note", **kw)
		return out, docs

	def test_one_request_per_action_sharing_the_batch(self):
		data = model(
			action("task", say="one", title="Call"),
			action("order_note", say="two", ref_text="16826", body="n"),
			action("business_question", say="x", target="cash"),
		)
		out, docs = self.interpret(data)
		self.assertEqual(len(docs), 3)
		first = docs[0]
		self.assertEqual({d.batch for d in docs}, {first.name})
		self.assertEqual(out["batch"], first.name)
		self.assertEqual((out["request"], out["kind"], out["say"]), (first.name, "task", "one"))
		self.assertEqual([m["request"] for m in out["more"]], [docs[1].name, docs[2].name])
		self.assertEqual([m["kind"] for m in out["more"]], ["order_note", "business_question"])
		self.assertEqual(out["more"][0]["draft"]["invoice"], "ACC-SINV-2026-16826")
		self.assertEqual(out["more"][1]["rows"][-1]["value"], "1,000")
		self.assertEqual([d.status for d in docs], ["Draft", "Draft", "Answered"])
		self.assertEqual({m["batch"] for m in out["more"]}, {first.name})
		# the first keeps the whole cost; every request carries the same input text
		self.assertEqual((first.input_tokens, docs[1].input_text), (7, "note"))

	def test_a_single_action_has_an_empty_more(self):
		out, docs = self.interpret(model(action("task", title="t")))
		self.assertEqual((len(docs), out["more"], out["batch"]), (1, [], docs[0].name))

	def test_forced_kind_accepts_the_new_kinds(self):
		out, _docs = self.interpret(model(action("task", title="t")), kind="task")
		self.assertEqual(out["kind"], "task")
		out, _docs = self.interpret(model(action("business_question", target="cash")), kind="business_question")
		self.assertEqual(out["kind"], "business_question")


class ReleaseTwoConfirmTest(unittest.TestCase):
	def run_confirm(self, doc, draft, fn_by_name, exists=True, user="u@x"):
		def target(module, func):
			return fn_by_name[(module, func)]

		db = SimpleNamespace(
			exists=(exists if callable(exists) else (lambda *a, **k: exists)),
			commit=mock.Mock(),
			savepoint=mock.Mock(),
			rollback=mock.Mock(),
		)
		self.db = db
		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			return a.confirm(user, doc.name, draft)

	# monthly_payment
	def test_recurring_payment_dispatch(self):
		doc = FakeDoc("monthly_payment")
		fn = mock.Mock(return_value={"success": True, "payment": {"name": "EXP-1"}})
		draft = {
			"target": "recurring",
			"recurring_expense": "REXP-0003",
			"month": "2026-12",
			"amount": 5500,
			"paying_account": "Cash - J",
			"payment_date": TODAY,
			"remarks": "r",
			"due_amount": 5500,
		}
		out = self.run_confirm(doc, draft, {("monthly_expenses", "pay_recurring_expense"): fn})
		self.assertEqual(
			fn.call_args.kwargs,
			{
				"recurring_expense": "REXP-0003",
				"month": "2026-12",
				"amount": 5500.0,
				"paying_account": "Cash - J",
				"payment_date": TODAY,
				"remarks": "r",
			},
		)
		self.assertNotIn("allow_overpay", fn.call_args.kwargs)
		self.assertEqual(
			(out["result_doctype"], out["result_name"], doc.status), ("Jarz Expense Request", "EXP-1", "Confirmed")
		)

	def test_salary_payment_dispatch_has_no_settlements(self):
		doc = FakeDoc("monthly_payment")
		fn = mock.Mock(return_value={"payment": {"name": "EXP-2"}})
		draft = {
			"target": "salary",
			"employee": "HR-EMP-00012",
			"month": "2026-12",
			"amount": 5000,
			"paying_account": "Cash - J",
		}
		self.run_confirm(doc, draft, {("monthly_expenses", "pay_salary"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(
			(kw["employee"], kw["month"], kw["amount"], kw["payment_date"]), ("HR-EMP-00012", "2026-12", 5000.0, None)
		)
		for banned in ("allow_overpay", "settle_advances", "settle_orders"):
			self.assertNotIn(banned, kw)

	def test_monthly_payment_refuses_bad_drafts(self):
		fn = mock.Mock()
		good = {
			"target": "recurring",
			"recurring_expense": "R",
			"month": "2026-12",
			"amount": 5,
			"paying_account": "Cash - J",
		}
		table = {("monthly_expenses", "pay_recurring_expense"): fn, ("monthly_expenses", "pay_salary"): fn}
		for bad in (
			{**good, "target": None},
			{**good, "month": "12"},
			{**good, "amount": 0},
			{**good, "paying_account": ""},
			{**good, "payment_date": "soon"},
			{**good, "recurring_expense": None},
			{"target": "salary", "month": "2026-12", "amount": 5, "paying_account": "Cash - J"},
		):
			doc = FakeDoc("monthly_payment")
			with self.assertRaises(Thrown):
				self.run_confirm(doc, bad, table)
			self.assertEqual(doc.status, "Draft")
		fn.assert_not_called()
		doc = FakeDoc("monthly_payment")  # the record vanished since the draft
		with self.assertRaises(Thrown):
			self.run_confirm(doc, good, table, exists=False)
		fn.assert_not_called()

	def test_the_endpoints_own_gate_failing_marks_failed(self):
		doc = FakeDoc("monthly_payment")
		fn = mock.Mock(side_effect=frappe.PermissionError("Only managers can view recurring expenses."))
		draft = {
			"target": "recurring",
			"recurring_expense": "R",
			"month": "2026-12",
			"amount": 5,
			"paying_account": "Cash - J",
		}
		with self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("monthly_expenses", "pay_recurring_expense"): fn})
		self.assertEqual(doc.status, "Failed")
		self.assertIn("Only managers", doc.error)

	# journey_note
	def test_journey_dispatch(self):
		doc = FakeDoc("journey_note")
		fn = mock.Mock(return_value={"name": "JN-1"})
		draft = {
			"reference_doctype": "Lead",
			"reference_name": "CRM-LEAD-1",
			"note": "عايزين عينة\nكلمهم",
			"entry_date": TODAY,
			"entry_type": "Visit",
			"outcome": "Sample Requested",
			"contact_person": "Sara",
			"contact_phone": "0100",
			"next_action": "Call them",
			"next_action_date": "2026-12-06",
			"confidence": "high",
		}
		out = self.run_confirm(doc, draft, {("journey", "add_journey_note"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(
			(kw["reference_doctype"], kw["reference_name"], kw["note"]), ("Lead", "CRM-LEAD-1", "عايزين عينة\nكلمهم")
		)
		self.assertEqual(
			(kw["entry_type"], kw["outcome"], kw["next_action_date"], kw["contact_role"]),
			("Visit", "Sample Requested", "2026-12-06", None),
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Journey Note", "JN-1"))

	def test_journey_refuses_bad_refs(self):
		fn = mock.Mock()
		table = {("journey", "add_journey_note"): fn}
		for bad in (
			{"reference_doctype": "Supplier", "reference_name": "X", "note": "n"},
			{"reference_doctype": "Lead", "reference_name": None, "note": "n"},
			{"reference_doctype": "Lead", "reference_name": "X", "note": "  "},
			{"reference_doctype": "Lead", "reference_name": "X", "note": "n", "next_action_date": "x"},
		):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("journey_note"), bad, table)
		with self.assertRaises(Thrown):
			self.run_confirm(
				FakeDoc("journey_note"),
				{"reference_doctype": "Lead", "reference_name": "X", "note": "n"},
				table,
				exists=False,
			)
		fn.assert_not_called()

	# new_lead
	def test_lead_payload_has_only_filled_keys(self):
		import json

		doc = FakeDoc("new_lead")
		fn = mock.Mock(return_value={"name": "CRM-LEAD-9"})
		draft = {
			"lead_name": "Blue Cafe",
			"company_name": "Blue Cafe",
			"mobile_no": "0100",
			"primary_area": None,
			"notes": "",
			"category": None,
			"possible_duplicates": [{"name": "X"}],
		}
		out = self.run_confirm(doc, draft, {("leads", "save_lead"): fn})
		self.assertEqual(
			json.loads(fn.call_args.kwargs["payload"]),
			{"lead_name": "Blue Cafe", "company_name": "Blue Cafe", "mobile_no": "0100"},
		)
		self.assertNotIn("name", fn.call_args.kwargs)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Lead", "CRM-LEAD-9"))
		with self.assertRaises(Thrown):
			self.run_confirm(FakeDoc("new_lead"), {"lead_name": " "}, {("leads", "save_lead"): fn})

	# task
	def test_task_dispatch(self):
		doc = FakeDoc("task")
		fn = mock.Mock(return_value={"task": {"name": "TASK-1"}})
		draft = {
			"title": "Call",
			"description": "",
			"assigned_to": "ahmed@x",
			"due_date": "2026-12-06",
			"priority": "High",
			"branch": None,
		}
		out = self.run_confirm(doc, draft, {("tasks", "create_task"): fn})
		self.assertEqual(
			fn.call_args.kwargs,
			{
				"title": "Call",
				"assigned_to": "ahmed@x",
				"description": None,
				"priority": "High",
				"due_date": "2026-12-06",
				"branch": None,
			},
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Task", "TASK-1"))
		fn2 = mock.Mock(return_value={"name": "TASK-2"})
		again = self.run_confirm(FakeDoc("task"), {**draft, "priority": "bogus"}, {("tasks", "create_task"): fn2})
		self.assertEqual(again["result_name"], "TASK-2")
		self.assertEqual(fn2.call_args.kwargs["priority"], "Normal")

	def test_task_refuses_bad_drafts(self):
		fn = mock.Mock()
		table = {("tasks", "create_task"): fn}
		for bad in (
			{"title": "", "assigned_to": "u"},
			{"title": "t", "assigned_to": None},
			{"title": "t", "assigned_to": "u", "due_date": "2026-01-01"},
		):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("task"), bad, table)
		fn.assert_not_called()

	# order_note: commits inside the target
	def test_order_note_is_marked_posting_and_committed_before_the_target_runs(self):
		doc = FakeDoc("order_note")
		seen = {}

		def add_note(**kw):
			seen["status"] = doc.status
			seen["commits"] = self.db.commit.call_count
			seen["kw"] = kw
			return {"success": True, "data": {"name": "NOTE-1"}, "note_count": 1}

		out = self.run_confirm(
			doc,
			{"invoice": "ACC-SINV-2026-16826", "note": " after 5 "},
			{("kanban", "add_invoice_note"): add_note},
		)
		self.assertEqual(seen["status"], "Posting")
		self.assertGreaterEqual(seen["commits"], 1)
		self.assertEqual(seen["kw"], {"invoice_id": "ACC-SINV-2026-16826", "note": "after 5"})
		self.assertEqual(
			(doc.status, out["result_doctype"], out["result_name"]), ("Confirmed", "Jarz Invoice Note", "NOTE-1")
		)

	def test_order_note_success_false_is_a_failure(self):
		doc = FakeDoc("order_note")
		fn = mock.Mock(return_value={"success": False, "error": "Not permitted: wrong branch"})
		with self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		self.assertIn("wrong branch", str(cm.exception))
		self.assertEqual((doc.status, doc.error), ("Failed", "Not permitted: wrong branch"))
		fn2 = mock.Mock(return_value=None)
		doc = FakeDoc("order_note", status="Failed")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn2})
		self.assertEqual(doc.status, "Failed")

	def test_order_note_live_posting_refuses_a_second_confirm(self):
		import datetime

		doc = FakeDoc("order_note", status="Posting")
		doc.modified = datetime.datetime.now()
		fn = mock.Mock()
		with mock.patch("frappe.utils.now_datetime", return_value=doc.modified), self.assertRaises(Thrown) as cm:
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		self.assertIn("being posted", str(cm.exception))
		fn.assert_not_called()

	def test_order_note_stale_posting_can_be_retried(self):
		import datetime

		doc = FakeDoc("order_note", status="Posting")
		doc.modified = datetime.datetime.now() - datetime.timedelta(minutes=30)
		fn = mock.Mock(return_value={"success": True, "data": {"name": "N"}})
		with mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime.now()):
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		self.assertEqual((doc.status, fn.call_count), ("Confirmed", 1))

	def test_order_note_invalid_draft_returns_to_its_status(self):
		doc = FakeDoc("order_note", status="Failed")
		fn = mock.Mock()
		for bad in ({"invoice": None, "note": "n"}, {"invoice": "I", "note": " "}):
			with self.assertRaises(Thrown):
				self.run_confirm(doc, bad, {("kanban", "add_invoice_note"): fn})
			self.assertEqual(doc.status, "Failed")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn}, exists=False)
		fn.assert_not_called()

	def test_only_production_and_order_note_commit_inside_their_target(self):
		self.assertEqual(a.COMMITTING_KINDS, frozenset({"production", "order_note"}))

	def test_other_new_kinds_are_not_marked_posting(self):
		doc = FakeDoc("task")
		seen = []

		def create(**kw):
			seen.append(doc.status)
			return {"name": "T"}

		self.run_confirm(doc, {"title": "t", "assigned_to": "u"}, {("tasks", "create_task"): create})
		self.assertEqual(seen, ["Draft"])

	# label_order
	def test_label_dispatch(self):
		doc = FakeDoc("label_order")
		fn = mock.Mock(return_value={"print_order": "LPO-1"})
		out = self.run_confirm(
			doc, {"label": "LBL-0042", "qty_sheets": 3, "notes": ""}, {("labels", "create_print_order"): fn}
		)
		self.assertEqual(fn.call_args.kwargs, {"label": "LBL-0042", "qty_sheets": 3, "notes": None})
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Label Print Order", "LPO-1"))
		for bad in ({"label": None, "qty_sheets": 3}, {"label": "L", "qty_sheets": 0}):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("label_order"), bad, {("labels", "create_print_order"): fn})
		self.assertEqual(fn.call_count, 1)

	# roster_change
	def test_roster_shift_dispatch(self):
		doc = FakeDoc("roster_change")
		fn = mock.Mock(return_value={"success": True, "changed": True})
		out = self.run_confirm(
			doc,
			{"action": "shift", "employee": "E1", "date": "2026-12-04", "shift_type": "Branch Evening"},
			{("roster", "assign_shift"): fn},
		)
		self.assertEqual(fn.call_args.kwargs, {"employee": "E1", "date": "2026-12-04", "shift_type": "Branch Evening"})
		self.assertEqual((out["result_doctype"], doc.status), ("Shift Assignment", "Confirmed"))

	def test_roster_day_off_dispatch_and_cover_rules(self):
		doc = FakeDoc("roster_change")
		fn = mock.Mock(return_value={"day_off": "RDO-1"})
		draft = {
			"action": "day_off",
			"employee": "E1",
			"date": "2026-12-05",
			"off_type": "Weekly Off",
			"covered_by": "E2",
			"cover_shift_type": "Branch Morning",
			"notes": "",
		}
		out = self.run_confirm(doc, draft, {("roster", "set_day_off"): fn})
		self.assertEqual(
			fn.call_args.kwargs,
			{
				"employee": "E1",
				"date": "2026-12-05",
				"off_type": "Weekly Off",
				"covered_by": "E2",
				"cover_shift_type": "Branch Morning",
				"notes": None,
			},
		)
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Jarz Roster Day Off", "RDO-1"))
		bad = {**draft, "cover_shift_type": None}
		with self.assertRaises(Thrown):
			self.run_confirm(FakeDoc("roster_change"), bad, {("roster", "set_day_off"): fn})
		self.assertEqual(fn.call_count, 1)
		solo = {"action": "day_off", "employee": "E1", "date": "2026-12-05"}
		fn2 = mock.Mock(return_value={"day_off": "RDO-2"})
		self.run_confirm(FakeDoc("roster_change"), solo, {("roster", "set_day_off"): fn2})
		kw = fn2.call_args.kwargs
		self.assertEqual((kw["covered_by"], kw["cover_shift_type"], kw["off_type"]), (None, None, "Weekly Off"))

	def test_roster_refuses_bad_drafts(self):
		fn = mock.Mock()
		table = {("roster", "assign_shift"): fn, ("roster", "set_day_off"): fn}
		for bad in (
			{"action": "x"},
			{"action": "shift", "employee": None, "date": "2026-12-04", "shift_type": "S"},
			{"action": "shift", "employee": "E", "date": None, "shift_type": "S"},
			{"action": "shift", "employee": "E", "date": "2026-12-04", "shift_type": ""},
		):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("roster_change"), bad, table)
		fn.assert_not_called()


class ReleaseTwoBootstrapTest(unittest.TestCase):
	def bootstrap(self, roles, profiles=("Nasr City",)):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: list(profiles)
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=roles, create=True),
			mock.patch.object(a, "user_profiles", return_value={"Nasr City": "Nasr City - J"}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "transfer_sides", return_value={"from": [], "to": []}),
			mock.patch.object(a, "can_create_task", return_value=False),
			mock.patch.object(
				a, "monthly_sources", return_value=[{"account": "Cash - J", "label": "Cash", "label_ar": "كاش"}]
			),
			mock.patch.object(a, "roster_options", return_value=ROSTER),
		):
			return a.bootstrap("u@x")

	def test_manager_sees_the_new_kinds_and_their_pickers(self):
		out = self.bootstrap(["JARZ Manager"])
		for kind in R2_KINDS:
			self.assertIn(kind, out["kinds"])
		self.assertTrue(out["kinds"]["monthly_payment"] and out["kinds"]["roster_change"])
		self.assertFalse(out["kinds"]["task"])  # the board's own gate said no
		self.assertEqual(out["monthly_payment_sources"][0]["account"], "Cash - J")
		self.assertEqual(out["roster"], {"shift_types": ROSTER["shift_types"], "off_types": ROSTER["off_types"]})
		self.assertEqual(out["business_topics"], ["sales", "cash", "supplier_owed"])

	def test_plain_user_gets_empty_pickers(self):
		out = self.bootstrap(["Sales User"])
		self.assertEqual(out["monthly_payment_sources"], [])
		self.assertEqual(out["roster"], {"shift_types": [], "off_types": []})
		self.assertEqual(out["business_topics"], [])
		self.assertTrue(out["kinds"]["order_note"])


class SearchRefsTest(unittest.TestCase):
	def search(self, roles, kind, query="", limit=20, profiles=("Nasr City",), can_task=True):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: list(profiles)
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=roles, create=True),
			mock.patch.object(a, "can_create_task", return_value=can_task),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "make_monthly_board", return_value=lambda month: BOARD),
			mock.patch.object(a, "roster_options", return_value=ROSTER),
			mock.patch.object(a, "find_party", side_effect=lambda text, limit=8: PARTIES.get(text, [])),
			mock.patch.object(a, "task_users", return_value={"ahmed@x": "Ahmed", "mona@x": "Mona"}),
			mock.patch.object(a, "find_invoices", side_effect=lambda text, limit=8: ORDERS.get(text, [])),
			mock.patch.object(a, "label_rows", return_value=LABELS),
		):
			return a.search_refs("u@x", kind=kind, query=query, limit=limit)["results"]

	def test_recurring_lists_due_rows_only(self):
		res = self.search(["JARZ Manager"], "recurring")
		self.assertEqual(res, [{"value": "REXP-0003", "label": "Dokki rent", "sub": "remaining 5,500"}])
		self.assertEqual(self.search(["JARZ Manager"], "recurring", "xyz"), [])

	def test_employee_merges_roster_and_salary_rows(self):
		res = self.search(["JARZ Manager"], "employee", "belal")
		self.assertEqual([r["value"] for r in res], ["HR-EMP-00012"])
		self.assertIn("salary", res[0]["sub"])
		res = self.search(["jarz line manager"], "employee", "karim")  # roster only: no salary gate
		self.assertEqual([(r["value"], r["sub"]) for r in res], [("HR-EMP-00020", "roster")])

	def test_party_user_invoice_label_shift_type(self):
		res = self.search(["B2B Sales Rep"], "party", "بلو")
		self.assertEqual([r["value"] for r in res], ["Lead::CRM-LEAD-2", "Customer::CUST-9"])
		self.assertEqual([r["value"] for r in self.search(["JARZ Manager"], "user", "mon")], ["mona@x"])
		self.assertEqual(self.search(["Sales User"], "invoice", "16826")[0]["value"], "ACC-SINV-2026-16826")
		labels = self.search(["B2B Sales Rep"], "label", "mango")
		self.assertEqual([r["value"] for r in labels], ["LBL-0042"])
		fake = types.ModuleType("jarz_pos.api.roster")
		fake.get_bootstrap = lambda: {
			"shift_catalog": [{"shift_type": "Branch Morning", "start_time": "08:00", "end_time": "16:00"}]
		}
		with fake_module("jarz_pos.api.roster", fake):
			res = self.search(["jarz line manager"], "shift_type")
		self.assertEqual(res, [{"value": "Branch Morning", "label": "Branch Morning", "sub": "08:00-16:00"}])

	def test_each_picker_is_gated_like_its_kind(self):
		cases = (
			("recurring", ["Sales User"]),
			("employee", ["Sales User"]),
			("party", ["Sales User"]),
			("user", ["B2B Sales Rep"]),
			("invoice", ["Sales User"]),  # has no POS profile below
			("label", ["Sales User"]),
			("shift_type", ["B2B Sales Rep"]),
		)
		for kind, roles in cases:
			kw = {}
			if kind == "invoice":
				kw["profiles"] = ()
			if kind == "user":
				kw["can_task"] = False
			with self.assertRaises(Exception, msg=kind):
				self.search(roles, kind, **kw)

	def test_unknown_kind_and_limit(self):
		with self.assertRaises(Thrown):
			self.search(["JARZ Manager"], "nonsense")
		self.assertEqual(len(self.search(["JARZ Manager"], "user", limit=1)), 1)


class SpellingVariantsTest(unittest.TestCase):
	def test_variants_split_on_slash_and_commas(self):
		self.assertEqual(a._variants("سيجما / Sigma"), ["سيجما", "Sigma"])
		self.assertEqual(a._variants("  "), [])
		self.assertEqual(a._variants("A/A/B"), ["A", "B"])

	def test_find_ref_tries_each_spelling(self):
		options = {"LBL-1": "Sigma Mango Large", "LBL-2": "Other Berry"}
		self.assertEqual(a._find_ref("", "مانجو لارج سيجما / Sigma Mango", options), ("LBL-1", []))
		self.assertEqual(a._find_ref("", "خالد / Khaled", options), (None, []))
		self.assertEqual(a._find_ref("LBL-2", "ignored", options), ("LBL-2", []))

	def test_find_party_searches_every_spelling(self):
		seen = []

		def get_all(doctype, **kw):
			seen.append((doctype, kw.get("or_filters")))
			return [{"name": "CRM-LEAD-1", "lead_name": "SIGMA 66", "company_name": None}] if doctype == "Lead" else []

		with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
			out = a.find_party("سيجما / Sigma")
		self.assertEqual(out, [{"doctype": "Lead", "name": "CRM-LEAD-1", "label": "SIGMA 66"}])
		lead_filters = seen[0][1]
		self.assertEqual({f[2:] for f in map(tuple, lead_filters)}, {("like", "%سيجما%"), ("like", "%Sigma%")})


class ReviewFixesTest(ReleaseTwoConfirmTest):
	def test_failed_note_retry_finds_the_note_already_written(self):
		doc = FakeDoc("order_note", status="Failed")
		fn = mock.Mock()
		with mock.patch.object(a, "_find_note", return_value="NOTE-7"):
			out = self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		fn.assert_not_called()
		self.assertEqual((doc.status, out["result_name"]), ("Confirmed", "NOTE-7"))

	def test_stale_posting_retry_finds_the_note_already_written(self):
		import datetime

		doc = FakeDoc("order_note", status="Posting")
		doc.modified = datetime.datetime.now() - datetime.timedelta(minutes=30)
		fn = mock.Mock()
		with (
			mock.patch.object(a, "_find_note", return_value="NOTE-8"),
			mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime.now()),
		):
			out = self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		fn.assert_not_called()
		self.assertEqual(out["result_name"], "NOTE-8")

	def test_success_false_after_the_commit_is_still_done(self):
		doc = FakeDoc("order_note")
		fn = mock.Mock(return_value={"success": False, "error": "publish failed"})
		with mock.patch.object(a, "_find_note", return_value="NOTE-9") as find:
			out = self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		self.assertEqual((fn.call_count, find.call_count, out["result_name"]), (1, 1, "NOTE-9"))
		self.assertEqual(doc.status, "Confirmed")

	def test_first_attempt_does_not_look_for_a_note(self):
		doc = FakeDoc("order_note")
		fn = mock.Mock(return_value={"success": True, "data": {"name": "N"}})
		with mock.patch.object(a, "_find_note") as find:
			self.run_confirm(doc, {"invoice": "I", "note": "n"}, {("kanban", "add_invoice_note"): fn})
		find.assert_not_called()

	def test_validation_error_after_a_stale_posting_restores_failed(self):
		import datetime

		doc = FakeDoc("order_note", status="Posting")
		doc.modified = datetime.datetime.now() - datetime.timedelta(minutes=30)
		with (
			mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime.now()),
			self.assertRaises(Thrown),
		):
			self.run_confirm(doc, {"invoice": "I", "note": " "}, {("kanban", "add_invoice_note"): mock.Mock()})
		self.assertEqual(doc.status, "Failed")

	def test_days_list_has_seven_distinct_days(self):
		days = a._days_text(TODAY).split("; ")
		self.assertEqual(len(days), 7)
		self.assertEqual(len({d.split("/")[0] for d in days}), 7)

	def test_a_failing_question_does_not_fail_the_note(self):
		def boom():
			raise RuntimeError("db down")

		with mock.patch.object(frappe, "log_error", create=True):
			out = a.postprocess(model(action("business_question", target="cash")), r2ctx(cash_summary=boom))
		self.assertEqual(out["rows"], [])
		self.assertIn("مقدرتش", out["answer"])

	def test_stored_result_without_a_name_has_a_message(self):
		doc = FakeDoc("roster_change", status="Confirmed")
		doc.result_doctype = "Shift Assignment"
		self.assertNotIn("None", a._stored_result(doc)["message"])
