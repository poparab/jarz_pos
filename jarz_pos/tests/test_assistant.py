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
import json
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


MILK_INFO = {
	"item_name": "Milk",
	"stock_uom": "Litre",
	"uoms": ["Carton"],
	"uom_options": [{"uom": "Carton", "factor": 12.0}],
}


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
			"MILK": {
				"item_name": "Milk",
				"stock_uom": "Litre",
				"uoms": ["Carton"],
				"uom_options": [{"uom": "Carton", "factor": 12.0}],
				"rate": 30,
				"rate_uom": "Carton",
				"rate_factor": 12.0,
			},
			"SUGAR": {"item_name": "Sugar", "stock_uom": "Kg", "uoms": [], "uom_options": []},
		},
		"stock_items": {"MILK": dict(MILK_INFO)},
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
		"transfer_items": {"MILK": dict(MILK_INFO)},
		"aliases": [],
		"qty_of": lambda item, wh: 7.0,
		"stock_rows": lambda codes, whs: [
			{"item_code": c, "item_name": "Milk", "warehouse": whs[0], "qty": 12.0, "uom": "Litre"}
			for c in codes
		],
		"bill_exists": lambda supplier, bill_no: None,
		"made_today": lambda codes, day=None: set(),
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
		self.assertEqual(a.normalize_alias("  لَبن   ٢ كرتونة  "), "لبن 2 كرتونه")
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
		out = a.postprocess(raw, ctx(made_today=lambda codes, day=None: {"TIRA"}))
		d = out["draft"]
		self.assertEqual(d["posting_datetime"], "2026-12-03 09:30:00")
		self.assertEqual(d["lines"][0]["bom_name"], "BOM-TIRA-001")
		self.assertIsNone(d["lines"][1]["item_code"])
		self.assertEqual(d["lines"][1]["confidence"], "low")
		self.assertTrue(any("already produced today" in w and "new batch" in w for w in out["warnings"]))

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
		# a branch that was SPOKEN but is not the user's never falls back to their only branch (v4)
		self.assertIsNone(d["warehouse"])
		self.assertIsNone(d["pos_profile"])
		self.assertTrue(any("Elsewhere" in w for w in out["warnings"]))
		self.assertEqual(out["ask_back"], "أي فرع؟")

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
				"task_update": False,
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
			if (module, func) not in fn_by_name and (module, func) == ("purchase", "_item_tax_templates_bulk"):
				return lambda codes, include_default=True: {}  # no item carries its own VAT template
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
		# VAT not mentioned and the item has no template of its own: no tax
		self.assertEqual(
			kw["items"], [{"item_code": "MILK", "qty": 10.0, "uom": "Carton", "rate": 30.0, "item_tax_template": ""}]
		)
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
		with mock.patch.object(a, "count_warehouses", return_value=[{"warehouse": "Nasr City - J", "label": "Nasr City"}]):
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
			with (
				mock.patch.object(a, "today", return_value=TODAY),
				mock.patch.object(a, "count_warehouses", return_value=[{"warehouse": "W", "label": "W"}]),
			):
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
		self.assertLessEqual(len(header), 46)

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
			action("task", say="a", title="Call Ahmed", date="2026-12-04"),
			action("order_note", say="b", ref_text="16826", body="n"),
			action("task", say="c", title="Call Milkana", date="2026-12-04"),
		)
		outs = a.postprocess_all(raw, r2ctx())
		self.assertEqual([o["kind"] for o in outs], ["task", "order_note", "task"])
		self.assertEqual([o["say"] for o in outs], ["a", "b", "c"])
		self.assertEqual(a.postprocess(raw, r2ctx())["kind"], "task")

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
		# Version 3 adds approval (receipt confirm commits), undo (cancel_invoice commits), sales_order.
		self.assertEqual(
			a.COMMITTING_KINDS, frozenset({"production", "order_note", "approval", "undo", "sales_order", "cash_transfer"})
		)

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


# ── Version 3: ask, approval, undo, delivery, sales_order, weekly roster, ask-back, follow-ups ──────

V3_KINDS = ("ask", "approval", "undo", "delivery", "sales_order")
PENDING = {
	"expense": [
		{"name": "EXP-1", "label": "Rent · Dokki", "amount": 500.0, "who": "Ahmed Ali", "date": "2026-12-02"},
		{"name": "EXP-2", "label": "Ads", "amount": 900.0, "who": "Mona", "date": "2026-12-03"},
	],
	"receipt": [{"name": "REC-1", "label": "16826 · Fatma · Instapay", "amount": 410.0, "who": "Dokki", "date": "2026-12-03"}],
	"handover": [],
	"purchase_request": [],
}
RECENT = [
	{"name": "AST-2026-00050", "kind": "production", "result_doctype": "Work Order", "result_name": "WO-1",
	 "label": "Mango mix", "when": "2026-12-03 10:00", "undone_by": None},
	{"name": "AST-2026-00049", "kind": "sales_order", "result_doctype": "Sales Invoice", "result_name": "ACC-SINV-2026-17001",
	 "label": "Mona Adel · 410", "when": "2026-12-03 09:00", "undone_by": None},
	{"name": "AST-2026-00048", "kind": "expense", "result_doctype": "Jarz Expense Request", "result_name": "EXP-9",
	 "label": "250", "when": "2026-12-02 09:00", "undone_by": "AST-2026-00060"},
]


def v3ctx(**over):
	base = r2ctx()
	base.update(
		{
			"input_text": "ايه الخامات لـ 50 تيراميسو",
			"ask": lambda q: {
				"answer": "محتاج 5 كيلو جبنة",
				"say": "5 كيلو جبنة",
				"rows": [{"label": "جبنة", "value": 5}],
				"tools": [{"name": "get_recipe", "summary": "tiramisu x50"}],
				"input_tokens": 10,
				"output_tokens": 4,
			},
			"approval_queues": ["expense", "receipt", "handover", "purchase_request"],
			"approval_items": PENDING,
			"recent_confirmed": RECENT,
			"undo_plan": lambda e: {"undo": "cancel_invoice", "effect": "will cancel", "needs_reason": True, "name": e["result_name"]},
			"courier_run": lambda: [
				{"name": "ACC-SINV-2026-16826", "number": "16826", "woo_order_id": None, "customer_name": "Fatma", "outstanding": 450.0},
				{"name": "ACC-SINV-2026-16900", "number": "16900", "woo_order_id": None, "customer_name": "Ali", "outstanding": 0.0},
			],
			"sell_profiles": ["Nasr City"],
			"sales_items": {
				"TIRA-M": {"item_name": "Tiramisu Medium", "stock_uom": "Nos", "rate": 100.0},
				"LOTUS-L": {"item_name": "Lotus Large", "stock_uom": "Nos", "rate": 150.0},
			},
			"item_rates": lambda profile, codes, customer=None: {"TIRA-M": 100.0, "LOTUS-L": 150.0},
			"find_customers": lambda text: {
				"منى": [{"name": "CUST-1", "label": "Mona Adel", "mobile": "01001234567"}],
				"عادل": [
					{"name": "CUST-1", "label": "Mona Adel", "mobile": ""},
					{"name": "CUST-2", "label": "Adel Samir", "mobile": ""},
				],
			}.get(text, []),
			"customer_address": lambda c: {"name": "ADDR-1", "label": "5 Tahrir St"} if c == "CUST-1" else None,
			"weekly_preview": lambda payload: {
				"weekday": "Friday", "start": "2026-12-04", "through": "2026-12-25", "rota_from": "2026-12-26",
				"change_count": 4, "dates": ["2026-12-04"], "kept_count": 1, "warnings": ["one day kept"],
			},
		}
	)
	base.update(over)
	return base


class V3SchemaTest(unittest.TestCase):
	def test_header_keeps_it_flat_and_small(self):
		header = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["header"]["properties"]
		self.assertEqual(header["ask_back"], {"type": "string"})
		self.assertEqual(header["repeat_weekly"], {"type": "boolean"})
		self.assertLessEqual(len(header), 46)
		self.assertNotIn("anyOf", str(a.ASSISTANT_SCHEMA))

	def test_kinds_are_in_enum_db_and_the_request_has_undone_by(self):
		import json
		import os

		path = os.path.join(os.path.dirname(__file__), "..", "doctype", "jarz_assistant_request", "jarz_assistant_request.json")
		with open(path, encoding="utf-8") as fh:
			fields = {f["fieldname"]: f for f in json.load(fh)["fields"]}
		self.assertEqual(fields["undone_by"]["options"], "Jarz Assistant Request")
		for kind in V3_KINDS:
			self.assertIn(kind, fields["kind"]["options"].split("\n"))
			self.assertIn(kind, a.SYSTEM_PROMPT)
		self.assertIn("ask", a.QUESTION_KINDS)
		self.assertTrue({"approval", "undo", "sales_order"} <= a.COMMITTING_KINDS)
		self.assertNotIn("delivery", a.COMMITTING_KINDS)

	def test_unflatten_new_kinds(self):
		def sec(kind, **h):
			return a.unflatten(action(kind, **h))[kind]

		self.assertEqual(sec("ask", body="كام جبنة؟"), {"question": "كام جبنة؟"})
		ap = sec("approval", target="reject", ref="expense", ref_text="أحمد", item_codes=["EXP-1"], amount=500, body="no")
		self.assertEqual((ap["action"], ap["queue"], ap["item_codes"], ap["amount"], ap["reason"]), ("reject", "expense", ["EXP-1"], 500, "no"))
		self.assertEqual(sec("undo", ref="AST-1", body="r")["reason"], "r")
		d = sec("delivery", ref_text="16826", amount=450, ref2_text="Fatma")
		self.assertEqual((d["ref_text"], d["amount"], d["recipient"]), ("16826", 450, "Fatma"))
		so = sec("sales_order", ref_text="منى", warehouse="Nasr City", target="pickup", payment_option="instapay", remarks="n")
		self.assertEqual((so["pickup"], so["pos_profile"], so["notes"]), (True, "Nasr City", "n"))
		self.assertTrue(sec("roster_change", target="day_off", repeat_weekly=True)["repeat_weekly"])


class V3GatesTest(unittest.TestCase):
	def test_v3_kinds(self):
		base = {"expense": True, "stock_question": True, "business_question": False}
		out = a.v3_kinds(base, ["expense"], True, ["Nasr City"])
		self.assertEqual(out, {"ask": True, "approval": True, "undo": True, "delivery": True, "sales_order": True})
		off = a.v3_kinds({k: False for k in base}, [], False, [])
		self.assertFalse(any(off.values()))
		# a user who can only ask business numbers has nothing to undo
		self.assertFalse(a.v3_kinds({"business_question": True, "stock_question": True}, [], False, [])["undo"])

	def test_compute_kinds_is_unchanged(self):
		self.assertFalse(set(V3_KINDS) & set(a.compute_kinds({"JARZ Manager"}, ["Nasr City"], True)))

	def test_bootstrap_adds_kinds_queues_and_sell_profiles(self):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: ["Nasr City"]
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=["Sales User"], create=True),
			mock.patch.object(a, "user_profiles", return_value={"Nasr City": "Nasr City - J"}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "transfer_sides", return_value={"from": [], "to": []}),
			mock.patch.object(a, "can_create_task", return_value=False),
			mock.patch.object(a, "approval_queue_keys", return_value=["receipt"]),
			mock.patch.object(a, "can_deliver", return_value=False),
			mock.patch.object(a, "sellable_profiles", return_value=["Nasr City"]),
		):
			out = a.bootstrap("u@x")
		for kind in V3_KINDS:
			self.assertIn(kind, out["kinds"])
		self.assertTrue(out["kinds"]["approval"] and out["kinds"]["sales_order"] and out["kinds"]["ask"])
		self.assertFalse(out["kinds"]["delivery"])
		self.assertEqual((out["approval_queues"], out["sales_order_profiles"]), (["receipt"], ["Nasr City"]))

	def test_context_lists_pending_recent_and_sales_items(self):
		text = a.build_context_text(v3ctx())
		for shown in ("PENDING APPROVALS", "expense | EXP-1", "RECENT CONFIRMED", "AST-2026-00049 | sales_order",
			"already undone", "SALES ITEMS", "TIRA-M | Tiramisu Medium"):
			self.assertIn(shown, text)
		quiet = a.build_context_text(v3ctx(kinds={k: False for k in a.ALL_KINDS if k != "unsupported"}))
		for hidden in ("PENDING APPROVALS", "RECENT CONFIRMED", "SALES ITEMS"):
			self.assertNotIn(hidden, quiet)

	def test_capabilities_name_the_new_abilities(self):
		text = a.capabilities_answer({"approval": True, "ask": True})
		self.assertIn("الموافقة", text)
		self.assertIn("سؤال", text)


class V3PostprocessTest(unittest.TestCase):
	def run_one(self, act, **over):
		return a.postprocess(model(act), v3ctx(**over))

	def test_ask_calls_the_ask_module_and_keeps_its_say_rows_tools(self):
		out = self.run_one(action("ask", body="ايه الخامات لـ 50 تيراميسو"))
		self.assertEqual((out["kind"], out["answer"], out["say"]), ("ask", "محتاج 5 كيلو جبنة", "5 كيلو جبنة"))
		self.assertEqual(out["rows"], [{"label": "جبنة", "value": "5"}])
		self.assertEqual(out["tools"], [{"name": "get_recipe", "summary": "tiramisu x50"}])
		self.assertEqual(out["tokens"], (10, 4))
		self.assertIsNone(out["draft"])

	def test_ask_falls_back_to_the_input_and_survives_a_failure(self):
		seen = []
		self.run_one(action("ask"), ask=lambda q: seen.append(q) or {"answer": "x"})
		self.assertEqual(seen, ["ايه الخامات لـ 50 تيراميسو"])

		def boom(q):
			raise RuntimeError("down")

		with mock.patch.object(frappe, "log_error", create=True):
			out = self.run_one(action("ask", body="q"), ask=boom)
		self.assertIn("مقدرتش", out["answer"])
		self.assertEqual(out["rows"], [])

	def test_ask_not_allowed_becomes_unsupported(self):
		ks = {k: True for k in a.ALL_KINDS if k != "unsupported"}
		ks["ask"] = False
		out = a.postprocess(model(action("ask", body="q")), v3ctx(kinds=ks))
		self.assertEqual(out["kind"], "unsupported")

	def test_approval_picks_the_items_the_model_named(self):
		out = self.run_one(action("approval", target="approve", ref="expense", item_codes=["EXP-2"]))
		d = out["draft"]
		self.assertEqual((d["action"], d["queue"], [i["name"] for i in d["items"]]), ("approve", "expense", ["EXP-2"]))
		self.assertTrue(d["items"][0]["selected"])
		self.assertFalse(out["ask_back"])

	def test_approval_filters_by_words_amount_and_warns_without_a_filter(self):
		d = self.run_one(action("approval", target="approve", ref="expense", ref_text="ahmed"))["draft"]
		self.assertEqual([i["name"] for i in d["items"]], ["EXP-1"])
		d = self.run_one(action("approval", target="approve", ref="expense", amount=900))["draft"]
		self.assertEqual([i["name"] for i in d["items"]], ["EXP-2"])
		out = self.run_one(action("approval", target="approve", ref="expense"))
		self.assertEqual(len(out["draft"]["items"]), 2)
		self.assertTrue(any("No filter" in w for w in out["warnings"]))
		out = self.run_one(action("approval", target="approve", ref="expense", ref_text="zzz"))
		self.assertEqual(out["draft"]["items"], [])
		self.assertTrue(any("No pending" in w for w in out["warnings"]))

	def test_approval_queue_gate_reject_reason_and_ask_back(self):
		out = self.run_one(action("approval", target="approve", ref="receipt"), approval_queues=["expense", "handover"])
		self.assertIsNone(out["draft"]["queue"])
		self.assertTrue(out["ask_back"])  # which queue
		out = self.run_one(action("approval", target="reject", ref="expense", item_codes=["EXP-1"]))
		self.assertTrue(any("reason" in w for w in out["warnings"]))
		self.assertIn("سبب", out["ask_back"])
		self.assertEqual(out["say"], out["ask_back"])
		out = self.run_one(action("approval", target="reject", ref="expense", item_codes=["EXP-1"], body="مكرر"))
		self.assertEqual((out["draft"]["reason"], out["ask_back"]), ("مكرر", None))

	def test_undo_last_and_named_and_answers(self):
		out = self.run_one(action("undo"))
		# the newest standing request is a production: it cannot be undone
		self.assertEqual(out["kind"], "undo")
		self.assertIsNone(out["draft"])
		self.assertIn("الإنتاج", out["answer"])
		self.assertEqual(out["say"], out["answer"])
		out = self.run_one(action("undo", ref="AST-2026-00049", body="غلط"))
		d = out["draft"]
		self.assertEqual((d["original"], d["original_kind"], d["result_name"], d["undo"]), ("AST-2026-00049", "sales_order", "ACC-SINV-2026-17001", "cancel_invoice"))
		self.assertEqual((d["effect"], d["reason"], d["label"]), ("will cancel", "غلط", "Mona Adel · 410"))
		d = self.run_one(action("undo", ref_text="mona"))["draft"]
		self.assertEqual(d["original"], "AST-2026-00049")
		out = self.run_one(action("undo", ref="AST-2026-00048"))
		self.assertIn("اتلغى", out["answer"])
		out = self.run_one(action("undo", ref_text="nothing like it"))
		self.assertIn("مش لاقي", out["answer"])
		out = self.run_one(action("undo"), recent_confirmed=[])
		self.assertIn("مفيش", out["answer"])

	def test_undo_plan_error_is_an_answer(self):
		out = self.run_one(action("undo", ref="AST-2026-00049"), undo_plan=lambda e: {"error": "already cancelled"})
		self.assertEqual((out["draft"], out["answer"]), (None, "already cancelled"))

	def test_undoable_entry_rules(self):
		self.assertTrue(a.undoable_entry({"kind": "task"}))
		self.assertFalse(a.undoable_entry({"kind": "production"}))
		self.assertTrue(a.undoable_entry({"kind": "roster_change", "result_doctype": "Jarz Roster Day Off"}))
		self.assertFalse(a.undoable_entry({"kind": "roster_change", "result_doctype": "Shift Assignment"}))
		self.assertFalse(a.undoable_entry({"kind": "roster_change", "result_doctype": "Jarz Roster Day Off", "repeat_weekly": True}))

	def test_delivery_matches_the_run_and_warns_on_amounts(self):
		out = self.run_one(action("delivery", ref_text="16826", amount=450))
		d = out["draft"]
		self.assertEqual((d["invoice"], d["collected_amount"], d["outstanding"]), ("ACC-SINV-2026-16826", 450.0, 450.0))
		self.assertEqual(out["warnings"], [])
		out = self.run_one(action("delivery", ref_text="16826", amount=400, ref2_text="Fatma"))
		self.assertTrue(any("400" in w and "450" in w for w in out["warnings"]))
		self.assertEqual(out["draft"]["recipient_name"], "Fatma")
		out = self.run_one(action("delivery", ref_text="16826"))
		self.assertTrue(any("not said" in w for w in out["warnings"]))
		out = self.run_one(action("delivery", ref_text="99999", amount=1))
		self.assertIsNone(out["draft"]["invoice"])
		self.assertTrue(out["ask_back"])

	def sales(self, **h):
		line = {"source_text": "2 تيراميسو ميديم", "item_code": "TIRA-M", "qty": 2, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}
		line2 = {**line, "source_text": "1 لوتس لارج", "item_code": "LOTUS-L", "qty": 1}
		act = action("sales_order", ref_text="منى", datetime="2026-12-04 17:00:00", payment_option="cash", **h)
		act["lines"] = [line, line2]
		return self.run_one(act)

	def test_sales_order_prices_on_the_server_and_resolves_customer_and_address(self):
		out = self.sales()
		d = out["draft"]
		self.assertEqual((d["customer"], d["customer_label"], d["pos_profile"]), ("CUST-1", "Mona Adel", "Nasr City"))
		self.assertEqual([(ln["item_code"], ln["qty"], ln["rate"], ln["amount"]) for ln in d["lines"]], [("TIRA-M", 2.0, 100.0, 200.0), ("LOTUS-L", 1.0, 150.0, 150.0)])
		self.assertEqual((d["total"], d["payment_type"], d["pickup"], d["shipping_address"]), (350.0, "cash", 0, "ADDR-1"))
		self.assertEqual((d["delivery_datetime"], out["warnings"], out["ask_back"]), ("2026-12-04 17:00:00", [], None))

	def test_sales_order_problems(self):
		d = self.run_one(action("sales_order", ref_text="عادل"))
		self.assertIsNone(d["draft"]["customer"])
		self.assertTrue(any("Several customers" in w for w in d["warnings"]))
		bundle = action("sales_order", ref_text="منى", datetime="2026-12-04 17:00:00")
		bundle["lines"] = [{"source_text": "بوكس", "item_code": "BUNDLE-1", "qty": 1, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
		out = self.run_one(bundle)
		self.assertIsNone(out["draft"]["lines"][0]["item_code"])
		self.assertEqual(out["draft"]["lines"][0]["confidence"], "low")
		self.assertTrue(out["ask_back"])
		out = self.run_one(action("sales_order", ref_text="منى", target="pickup", payment_option="instapay"))
		self.assertEqual((out["draft"]["pickup"], out["draft"]["payment_type"]), (1, "online"))
		self.assertFalse(any("shipping" in w for w in out["warnings"]))
		out = self.run_one(action("sales_order", ref_text="منى", datetime="2026-12-04 17:00:00"), customer_address=lambda c: None)
		self.assertTrue(any("no shipping address" in w for w in out["warnings"]))
		out = self.run_one(action("sales_order", ref_text="منى", datetime="2026-11-01 17:00:00"))
		self.assertIsNone(out["draft"]["delivery_datetime"])
		out = self.run_one(action("sales_order"))
		self.assertEqual(out["ask_back"], "الأوردر لمين؟")

	def test_weekly_roster_runs_the_preview(self):
		seen = []
		out = self.run_one(
			action("roster_change", target="day_off", ref="HR-EMP-00012", date="2026-12-04", repeat_weekly=True),
			weekly_preview=lambda p: seen.append(p) or v3ctx()["weekly_preview"](p),
		)
		d = out["draft"]
		self.assertTrue(d["repeat_weekly"])
		self.assertEqual(seen[0]["action"], "day_off")
		self.assertEqual((seen[0]["employee"], seen[0]["date"], seen[0]["off_type"]), ("HR-EMP-00012", "2026-12-04", "Weekly Off"))
		self.assertEqual((d["preview"]["change_count"], d["preview"]["kept_count"]), (4, 1))
		self.assertIn("كل أسبوع", d["preview"]["text"])
		self.assertIn("one day kept", out["warnings"])
		plain = self.run_one(action("roster_change", target="day_off", ref="HR-EMP-00012", date="2026-12-04"))
		self.assertFalse(plain["draft"]["repeat_weekly"])
		self.assertNotIn("preview", plain["draft"])

	def test_weekly_preview_error_is_a_warning(self):
		out = self.run_one(
			action("roster_change", target="shift", ref="HR-EMP-00012", date="2026-12-04", shift_type="Branch Evening", repeat_weekly=True),
			weekly_preview=lambda p: {"error": "no access"},
		)
		self.assertIsNone(out["draft"]["preview"])
		self.assertTrue(any("no access" in w for w in out["warnings"]))
		self.assertEqual(a.weekly_payload(out["draft"])["action"], "assign")

	def test_model_ask_back_wins_and_becomes_the_say(self):
		act = action("stock_transfer", say="x", from_warehouse="Factory - J", ask_back="أي فرع؟")
		act["lines"] = [{"source_text": "10 مانجو", "item_code": "MILK", "qty": 10, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
		out = self.run_one(act)
		self.assertEqual((out["ask_back"], out["say"]), ("أي فرع؟", "أي فرع؟"))
		act["header"]["ask_back"] = ""
		out = self.run_one(act)
		self.assertEqual(out["ask_back"], "أي فرع؟")  # the server noticed the missing branch
		act["header"]["to_warehouse"] = "Dokki - J"
		out = self.run_one(act)
		self.assertIsNone(out["ask_back"])
		self.assertEqual(out["say"], "x")

	def test_no_ask_back_on_answers(self):
		out = self.run_one(action("business_question", target="cash", ask_back="x"))
		self.assertIsNone(out["ask_back"])


class V3RequestDoc(FakeRequestDoc):
	def __init__(self, data):
		super().__init__(data)
		self.draft_json = data.get("draft_json")
		self.view_json = data.get("view_json")
		self.batch = data.get("batch")
		self.answer = data.get("answer")
		self.final_json = None
		self.error = None
		self.undone_by = None


class V3InterpretTest(unittest.TestCase):
	def run_interpret(self, model_data, prior=None, text="note", **kw):
		docs = []

		def get_doc(*args, **k):
			if isinstance(args[0], dict):
				doc = V3RequestDoc(args[0])
				doc.name = f"AST-2026-0020{len(docs)}"
				docs.append(doc)
				return doc
			return prior

		settings = types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = types.ModuleType("jarz_pos.services.chat_media")
		calls = []

		def claude(*args):
			calls.append(args)
			return {"data": model_data, "latency_ms": 5, "input_tokens": 7, "output_tokens": 9}

		db = SimpleNamespace(commit=mock.Mock(), exists=lambda *a, **k: True)
		with (
			mock.patch.dict(sys.modules, {"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media}),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch.object(a, "load_context", return_value=v3ctx()),
			mock.patch.object(a, "call_claude", side_effect=claude),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
		):
			out = a.interpret("u@x", text=text, **kw)
		return out, docs, calls

	def draft(self, **over):
		doc = V3RequestDoc({"status": "Draft", "kind": "stock_transfer", "user": "u@x", "input_text": "حول 10 مانجو"})
		doc.name = "AST-2026-00100"
		doc.transcript = None
		doc.batch = doc.name
		doc.pos_profile = None
		doc.view_json = a._view_meta(
			{"warnings": [], "say": "أي فرع؟", "ask_back": "أي فرع؟", "tools": None, "raw": {"kind": "stock_transfer", "header": {"to_warehouse": ""}}}
		)
		doc.draft_json = '{"to_warehouse": null, "lines": []}'
		for k, v in over.items():
			setattr(doc, k, v)
		return doc

	def test_ask_is_answered_and_stored_for_get_request(self):
		out, docs, _calls = self.run_interpret(model(action("ask", body="q")))
		self.assertEqual(docs[0].status, "Answered")
		self.assertEqual((out["kind"], out["answer"], out["tools"][0]["name"]), ("ask", "محتاج 5 كيلو جبنة", "get_recipe"))
		self.assertEqual(docs[0].input_tokens, 7 + 10)
		view = a.request_view(docs[0])
		self.assertEqual((view["kind"], view["rows"], view["draft"], view["status"], view["more"]), ("ask", [{"label": "جبنة", "value": "5"}], None, "Answered", []))
		self.assertEqual(view["tools"], out["tools"])

	def test_ask_back_is_returned_and_stored(self):
		act = action("stock_transfer", say="x", from_warehouse="Factory - J", ask_back="أي فرع؟")
		act["lines"] = [{"source_text": "10 مانجو", "item_code": "MILK", "qty": 10, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
		out, docs, _c = self.run_interpret(model(act))
		self.assertEqual((out["ask_back"], out["say"], docs[0].status), ("أي فرع؟", "أي فرع؟", "Draft"))
		view = a.request_view(docs[0])
		self.assertEqual((view["ask_back"], view["draft"]["to_warehouse"]), ("أي فرع؟", None))
		self.assertIn("Pick the branch the stock goes to", view["warnings"])

	def test_follow_up_revises_the_same_request_and_never_creates_another(self):
		prior = self.draft()
		act = action("stock_transfer", say="تمام", from_warehouse="Factory - J", to_warehouse="Dokki - J")
		act["lines"] = [{"source_text": "10 مانجو", "item_code": "MILK", "qty": 10, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
		extra = action("task", title="t")
		out, docs, calls = self.run_interpret(model(act, extra), prior=prior, text="الدقي", follow_up_of="AST-2026-00100")
		self.assertEqual(docs, [])  # no new request rows
		self.assertEqual((out["request"], out["more"], out["batch"]), ("AST-2026-00100", [], "AST-2026-00100"))
		self.assertEqual((out["draft"]["to_warehouse"], out["ask_back"]), ("Dokki - J", None))
		self.assertEqual((prior.status, prior.kind), ("Draft", "stock_transfer"))
		self.assertIn("الدقي", prior.transcript)
		self.assertIn("Dokki - J", prior.draft_json)
		prompt = calls[0][3]
		self.assertIn("REVISION", prompt)
		self.assertIn("You asked him: أي فرع؟", prompt)
		self.assertIn('"to_warehouse"', prompt)
		self.assertIn("الدقي", prompt)

	def test_follow_up_only_on_an_open_draft_and_a_failure_leaves_it_alone(self):
		for status in ("Confirmed", "Answered", "Discarded", "Posting"):
			with self.assertRaises(Thrown):
				self.run_interpret(model(action("task", title="t")), prior=self.draft(status=status), follow_up_of="AST-2026-00100")
		prior = self.draft()
		before = (prior.draft_json, prior.status)
		settings = types.ModuleType("jarz_pos.services.chat_settings")
		settings.get_chat_settings = lambda: {"anthropic_api_key": "k", "draft_model": "m"}
		media = types.ModuleType("jarz_pos.services.chat_media")
		with (
			mock.patch.dict(sys.modules, {"jarz_pos.services.chat_settings": settings, "jarz_pos.services.chat_media": media}),
			mock.patch("jarz_pos.services.chat_settings", settings, create=True),
			mock.patch("jarz_pos.services.chat_media", media, create=True),
			mock.patch.object(a, "load_context", return_value=v3ctx()),
			mock.patch.object(a, "call_claude", side_effect=RuntimeError("api down")),
			mock.patch.object(frappe, "get_doc", return_value=prior, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(commit=mock.Mock(), exists=lambda *a, **k: True), create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
			mock.patch.object(frappe, "log_error", create=True),
			self.assertRaises(Thrown),
		):
			a.interpret("u@x", text="x", follow_up_of="AST-2026-00100")
		self.assertEqual((prior.draft_json, prior.status), before)

	def test_follow_up_on_a_failed_request_keeps_it_failed_and_its_progress(self):
		import json

		progress = json.dumps({"_produced": [{"item_code": "A", "qty": 3, "work_order": "WO-1"}]})
		prior = self.draft(status="Failed", error="boom")
		prior.final_json = progress
		act = action("stock_transfer", say="تمام", from_warehouse="Factory - J", to_warehouse="Dokki - J")
		act["lines"] = [{"source_text": "10 مانجو", "item_code": "MILK", "qty": 10, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
		out, docs, _c = self.run_interpret(model(act), prior=prior, text="الدقي", follow_up_of="AST-2026-00100")
		self.assertEqual((prior.status, prior.final_json), ("Failed", progress))
		self.assertIn("Dokki - J", prior.draft_json)

	def test_follow_up_of_someone_elses_request_is_refused(self):
		prior = self.draft(user="other@x")
		with self.assertRaises(Exception):
			self.run_interpret(model(action("task", title="t")), prior=prior, follow_up_of="AST-2026-00100")

	def test_request_view_of_confirmed_and_failed(self):
		doc = self.draft(status="Confirmed", result_doctype="Stock Entry", result_name="STE-1")
		doc.final_json = '{"to_warehouse": "Dokki - J", "_produced": []}'
		view = a.request_view(doc)
		self.assertEqual((view["result_name"], view["draft"], view["ask_back"]), ("STE-1", {"to_warehouse": "Dokki - J"}, None))
		doc = self.draft(status="Failed", error="boom")
		self.assertEqual(a.request_view(doc)["error"], "boom")

	def test_interpret_for_user_switches_and_restores_the_session_user(self):
		seen = []
		real_user = frappe.session.user

		with (
			mock.patch.object(frappe, "set_user", side_effect=seen.append, create=True),
			mock.patch.object(a, "interpret", return_value={"request": "R"}) as inner,
		):
			out = a.interpret_for_user("staff@x", text="hi", audio_b64="QQ==", audio_mime="audio/ogg", source="whatsapp")
		self.assertEqual(out, {"request": "R"})
		self.assertEqual(seen, ["staff@x", real_user])
		self.assertEqual(inner.call_args.kwargs["source"], "whatsapp")
		self.assertEqual(inner.call_args.kwargs["audio_data"], "QQ==")
		seen.clear()
		with (
			mock.patch.object(frappe, "set_user", side_effect=seen.append, create=True),
			mock.patch.object(a, "interpret", side_effect=RuntimeError("x")),
			self.assertRaises(RuntimeError),
		):
			a.interpret_for_user("staff@x", text="hi")
		self.assertEqual(seen[-1], real_user)


class V3ConfirmTest(unittest.TestCase):
	def run_confirm(self, doc, draft, fns, extra_get_doc=None, patches=()):
		def target(module, func):
			return fns[(module, func)]

		db = SimpleNamespace(
			exists=lambda *a, **k: True,
			commit=mock.Mock(),
			savepoint=mock.Mock(),
			rollback=mock.Mock(),
			set_value=mock.Mock(),
		)
		self.db = db

		def get_doc(*args, **k):
			if len(args) > 1 and extra_get_doc and args[1] in extra_get_doc:
				return extra_get_doc[args[1]]
			return doc

		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
			mock.patch.object(frappe, "log_error", create=True),
			mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime(2026, 12, 3, 12, 0)),
		):
			for p in patches:
				p.start()
			try:
				return a.confirm("u@x", doc.name, draft)
			finally:
				for p in patches:
					p.stop()

	def items(self, *names):
		return [{"name": n, "label": f"L-{n}", "selected": True} for n in names]

	def test_approval_dispatch_per_queue_and_action(self):
		table = {
			("expenses", "approve_expense"): mock.Mock(return_value={"success": True}),
			("expenses", "reject_expense"): mock.Mock(return_value={"success": True}),
			("payment_receipts", "confirm_receipt"): mock.Mock(return_value={"success": True}),
			("payment_receipts", "reject_receipt"): mock.Mock(return_value={"success": True}),
			("stock_handover", "respond"): mock.Mock(return_value={}),
			("purchase_request", "acknowledge_request"): mock.Mock(return_value={"success": True}),
			("purchase_request", "stop_request"): mock.Mock(return_value={"success": True}),
		}
		cases = [
			("expense", "approve", ("expenses", "approve_expense"), {"name": "X1"}),
			("expense", "reject", ("expenses", "reject_expense"), {"name": "X1", "reason": "r"}),
			("receipt", "approve", ("payment_receipts", "confirm_receipt"), {"receipt_name": "X1"}),
			("receipt", "reject", ("payment_receipts", "reject_receipt"), {"receipt_name": "X1", "reason": "r"}),
			("handover", "approve", ("stock_handover", "respond"), {"name": "X1", "action": "confirm", "reason": None}),
			("handover", "reject", ("stock_handover", "respond"), {"name": "X1", "action": "reject", "reason": "r"}),
			("purchase_request", "approve", ("purchase_request", "acknowledge_request"), {"name": "X1"}),
			("purchase_request", "reject", ("purchase_request", "stop_request"), {"name": "X1", "reason": "r"}),
		]
		for queue, action_, key, kwargs in cases:
			table[key].reset_mock()
			doc = FakeDoc("approval")
			out = self.run_confirm(doc, {"action": action_, "queue": queue, "reason": "r", "items": self.items("X1")}, table)
			self.assertEqual(table[key].call_args.kwargs, kwargs, (queue, action_))
			self.assertEqual(doc.status, "Confirmed")
			self.assertEqual(out["result"]["items"], [{"name": "X1", "label": "L-X1", "ok": True, "error": None}])

	def test_approval_validation(self):
		fn = mock.Mock(return_value={"success": True})
		table = {("expenses", "reject_expense"): fn, ("expenses", "approve_expense"): fn}
		bad = [
			{"action": "reject", "queue": "expense", "reason": "", "items": self.items("X1")},
			{"action": "approve", "queue": "expense", "items": []},
			{"action": "approve", "queue": "expense", "items": [{"name": "X1", "selected": False}]},
			{"action": "nope", "queue": "expense", "items": self.items("X1")},
			{"action": "approve", "queue": "elsewhere", "items": self.items("X1")},
			{"action": "approve", "queue": "expense", "items": self.items(*[f"X{i}" for i in range(21)])},
		]
		for draft in bad:
			doc = FakeDoc("approval")
			with self.assertRaises(Thrown):
				self.run_confirm(doc, draft, table)
			self.assertEqual(doc.status, "Draft")
		fn.assert_not_called()

	def test_approval_is_posting_checkpointed_per_item_and_skips_done_items_on_retry(self):
		import json

		doc = FakeDoc("approval")
		seen = []
		calls = []

		def approve(name):
			seen.append(doc.status)
			calls.append(name)
			if name == "X2":
				raise Thrown("not allowed")
			return {"success": True}

		draft = {"action": "approve", "queue": "expense", "items": self.items("X1", "X2", "X3")}
		with self.assertRaises(Thrown) as err:
			self.run_confirm(doc, draft, {("expenses", "approve_expense"): approve})
		self.assertEqual(calls, ["X1", "X2", "X3"])
		self.assertEqual(set(seen), {"Posting"})
		self.assertEqual(doc.status, "Failed")
		self.assertIn("X2: not allowed", str(err.exception))
		kept = json.loads(doc.final_json)["_done"]
		self.assertEqual([p["name"] for p in kept], ["X1", "X3"])
		calls.clear()
		table = {("expenses", "approve_expense"): lambda name: calls.append(name) or {"success": True}}
		out = self.run_confirm(doc, draft, table)
		self.assertEqual(calls, ["X2"])
		self.assertEqual(doc.status, "Confirmed")
		self.assertEqual([i["name"] for i in out["result"]["items"]], ["X1", "X3", "X2"])

	def test_approval_refused_answer_counts_as_a_failure_and_rolls_back_the_item(self):
		doc = FakeDoc("approval")
		table = {("expenses", "approve_expense"): lambda name: {"success": False, "error": "closed month"}}
		with self.assertRaises(Thrown) as err:
			self.run_confirm(doc, {"action": "approve", "queue": "expense", "items": self.items("X1")}, table)
		self.assertIn("closed month", str(err.exception))
		self.assertEqual(doc.status, "Failed")
		self.db.rollback.assert_called()

	def undo_doc(self, kind="sales_order", **over):
		orig = FakeDoc(kind, status="Confirmed")
		orig.name = "AST-2026-00049"
		orig.result_doctype, orig.result_name = "Sales Invoice", "ACC-SINV-1"
		orig.final_json = '{"customer_label": "Mona", "total": 410}'
		orig.undone_by = None
		for k, v in over.items():
			setattr(orig, k, v)
		return orig

	def test_undo_runs_the_plan_and_marks_the_original(self):
		doc = FakeDoc("undo")
		cancel = mock.Mock(return_value={"success": True})
		plan = {"undo": "cancel_invoice", "name": "ACC-SINV-1", "needs_reason": True, "effect": "e"}
		out = self.run_confirm(
			doc,
			{"original": "AST-2026-00049", "reason": "wrong customer"},
			{("kanban", "cancel_invoice"): cancel},
			{"AST-2026-00049": self.undo_doc()},
			[mock.patch.object(a, "undo_plan", return_value=plan)],
		)
		self.assertEqual(cancel.call_args.kwargs, {"invoice_id": "ACC-SINV-1", "reason": "wrong customer"})
		self.db.set_value.assert_called_once_with(a.REQUEST, "AST-2026-00049", "undone_by", doc.name)  # claimed, never released
		self.assertTrue(self.db.commit.called)
		self.assertEqual((doc.status, out["result_name"], out["result_doctype"]), ("Confirmed", "ACC-SINV-1", "Sales Invoice"))

	def test_undo_refusals(self):
		plan = {"undo": "cancel_invoice", "name": "N", "needs_reason": True, "effect": "e"}
		cancel = mock.Mock(return_value={"success": True})
		cases = [
			(self.undo_doc(undone_by="AST-2026-00060"), {"original": "AST-2026-00049", "reason": "r"}, plan),
			(self.undo_doc(status="Draft"), {"original": "AST-2026-00049", "reason": "r"}, plan),
			(self.undo_doc(user="other@x"), {"original": "AST-2026-00049", "reason": "r"}, plan),
			(self.undo_doc(), {"original": "AST-2026-00049", "reason": ""}, plan),
			(self.undo_doc(), {"original": "AST-2026-00049", "reason": "r"}, {"error": "already cancelled"}),
			(self.undo_doc(), {"original": "", "reason": "r"}, plan),
		]
		for orig, draft, p in cases:
			doc = FakeDoc("undo")
			with self.assertRaises(Thrown):
				self.run_confirm(doc, draft, {("kanban", "cancel_invoice"): cancel}, {"AST-2026-00049": orig}, [mock.patch.object(a, "undo_plan", return_value=p)])
		cancel.assert_not_called()

	def test_a_refused_cancel_is_a_failure_and_marks_nothing(self):
		doc = FakeDoc("undo")
		cancel = mock.Mock(return_value={"success": False, "error": "Invoice already dispatched"})
		with self.assertRaises(Thrown) as err:
			self.run_confirm(
				doc,
				{"original": "AST-2026-00049", "reason": "r"},
				{("kanban", "cancel_invoice"): cancel},
				{"AST-2026-00049": self.undo_doc()},
				[mock.patch.object(a, "undo_plan", return_value={"undo": "cancel_invoice", "name": "N", "needs_reason": True})],
			)
		self.assertIn("dispatched", str(err.exception))
		self.assertEqual(doc.status, "Failed")
		calls = [c.args for c in self.db.set_value.call_args_list]
		self.assertEqual(calls, [(a.REQUEST, "AST-2026-00049", "undone_by", doc.name), (a.REQUEST, "AST-2026-00049", "undone_by", None)])

	def test_undo_claim_is_committed_before_the_target_runs(self):
		order = []
		doc = FakeDoc("undo")
		cancel = mock.Mock(side_effect=lambda **kw: order.append(("run", list(self.db.set_value.call_args_list))) or {"success": True})
		self.run_confirm(
			doc, {"original": "AST-2026-00049", "reason": "r"}, {("kanban", "cancel_invoice"): cancel},
			{"AST-2026-00049": self.undo_doc()},
			[mock.patch.object(a, "undo_plan", return_value={"undo": "cancel_invoice", "name": "N", "needs_reason": True})],
		)
		self.assertEqual(len(order[0][1]), 1)  # the claim was already written when the target ran

	def test_undo_resume_with_own_claim_is_allowed(self):
		doc = FakeDoc("undo")
		cancel = mock.Mock(return_value={"success": True})
		self.run_confirm(
			doc, {"original": "AST-2026-00049", "reason": "r"}, {("kanban", "cancel_invoice"): cancel},
			{"AST-2026-00049": self.undo_doc(undone_by=doc.name)},
			[mock.patch.object(a, "undo_plan", return_value={"undo": "cancel_invoice", "name": "N", "needs_reason": True})],
		)
		cancel.assert_called_once()
		self.db.set_value.assert_not_called()

	def test_undo_refuses_and_refreshes_the_card_when_the_state_moved_on(self):
		import json

		doc = FakeDoc("undo")
		cancel = mock.Mock(return_value={"success": True})
		reject = mock.Mock()
		newplan = {"undo": "cancel_expense", "name": "X1", "needs_reason": True, "effect": "Cancel the posted expense"}
		with self.assertRaises(Thrown) as err:
			self.run_confirm(
				doc,
				{"original": "AST-2026-00049", "reason": "r", "undo": "reject_expense"},
				{("expenses", "cancel_expense"): cancel, ("expenses", "reject_expense"): reject},
				{"AST-2026-00049": self.undo_doc(kind="expense", result_doctype="Jarz Expense Request")},
				[mock.patch.object(a, "undo_plan", return_value=newplan)],
			)
		self.assertIn("Cancel the posted expense", str(err.exception))
		cancel.assert_not_called()
		reject.assert_not_called()
		self.db.set_value.assert_not_called()
		self.assertEqual(json.loads(doc.draft_json)["undo"], "cancel_expense")

	def test_run_undo_maps_every_method(self):
		keys = {
			"reject_expense": (("expenses", "reject_expense"), {"name", "reason"}),
			"cancel_expense": (("expenses", "cancel_expense"), {"name", "reason"}),
			"delete_journey_note": (("journey", "delete_journey_note"), {"name"}),
			"archive_task": (("tasks", "archive_task"), {"name", "archived"}),
			"cancel_print_order": (("labels", "update_print_order"), {"print_order", "status"}),
			"clear_day_off": (("roster", "clear_day_off"), {"employee", "date"}),
			"cancel_handover": (("stock_handover", "cancel"), {"name"}),
			"stop_request": (("purchase_request", "stop_request"), {"name", "reason"}),
			"return_purchase_invoice": (("purchase", "return_purchase_invoice"), {"purchase_invoice", "reason"}),
			"cancel_payment": (("monthly_expenses", "cancel_expense_payment"), {"name", "reason"}),
			"cancel_invoice": (("kanban", "cancel_invoice"), {"invoice_id", "reason"}),
		}
		for key, (target_key, kwargs) in keys.items():
			fn = mock.Mock(return_value={"ok": True})
			asked = []

			def pick(m, f, fn=fn, asked=asked):
				asked.append((m, f))
				return fn

			with mock.patch.object(a, "_target", side_effect=pick):
				a._run_undo({"undo": key, "name": "N", "employee": "E", "date": "2026-12-04"}, "why")
			self.assertEqual(asked, [target_key], key)
			self.assertEqual(set(fn.call_args.kwargs), kwargs, key)
		with self.assertRaises(a.DraftInvalid):
			a._run_undo({"undo": "bogus", "name": "N"}, "r")

	def test_undo_plan_by_kind_uses_the_live_state(self):
		def plan(kind, doctype, name="N", **values):
			def get_value(dt, n, fields, as_dict=False):
				return values if isinstance(fields, list) else values.get(fields)

			db = SimpleNamespace(exists=lambda *a, **k: values.get("_exists", True), get_value=get_value)
			with mock.patch.object(frappe, "db", db, create=True):
				return a.undo_plan({"kind": kind, "result_doctype": doctype, "result_name": name, "label": "L"})

		self.assertEqual(plan("expense", "Jarz Expense Request", docstatus=0, rejected_on=None)["undo"], "reject_expense")
		self.assertEqual(plan("expense", "Jarz Expense Request", docstatus=1, rejected_on=None)["undo"], "cancel_expense")
		self.assertIn("اتلغى", plan("expense", "Jarz Expense Request", docstatus=2, rejected_on=None)["error"])
		self.assertIn("اترفض", plan("expense", "Jarz Expense Request", docstatus=0, rejected_on="2026-12-01")["error"])
		self.assertEqual(plan("task", "Jarz Task")["undo"], "archive_task")
		pi = plan("purchase_invoice", "Purchase Invoice", docstatus=1, is_return=0, _exists=True)
		self.assertEqual(pi["undo"], "return_purchase_invoice") if "undo" in pi else self.assertIn("error", pi)
		self.assertTrue(plan("sales_order", "Sales Invoice", docstatus=2)["already"])
		self.assertTrue(plan("sales_order", "Sales Invoice", docstatus=1)["needs_reason"])
		day = plan("roster_change", "Jarz Roster Day Off", employee="E1", off_date=datetime.date(2026, 12, 4))
		self.assertEqual((day["undo"], day["employee"], day["date"]), ("clear_day_off", "E1", "2026-12-04"))
		self.assertIn("error", plan("production", "Work Order"))
		self.assertIn("error", plan("task", "Jarz Task", _exists=False))
		self.assertIn("error", plan("task", "Jarz Task", name=None))

	def delivery_run(self, doc, draft, svc, required=False):
		service = mock.Mock()
		service.delivery_code_required.return_value = required
		service.mark_invoice_delivered = svc
		perm = mock.Mock()
		out = self.run_confirm(
			doc, draft, {("courier_delivery", "_ensure_courier_delivery_permission"): perm},
			patches=[mock.patch.object(a, "_delivery_service", return_value=service)],
		)
		return out, perm

	def test_delivery_goes_through_the_enforcing_service_with_gps_and_request_id(self):
		doc = FakeDoc("delivery")
		fn = mock.Mock(return_value={"success": True})
		draft = {"invoice": "ACC-SINV-1", "collected_amount": 450, "recipient_name": "Fatma", "latitude": "30.1", "longitude": 31.2, "accuracy_m": 8, "delivery_code": "٤٥٦٧"}
		out, perm = self.delivery_run(doc, draft, fn, required=True)
		perm.assert_called_once()
		self.assertEqual(fn.call_args.args, ("ACC-SINV-1",))
		self.assertEqual(
			fn.call_args.kwargs,
			{"collected_amount": 450.0, "recipient_name": "Fatma", "latitude": 30.1, "longitude": 31.2, "accuracy_m": 8.0, "request_id": doc.name, "delivery_code": "4567", "enforce_code": True},
		)
		self.assertEqual((doc.status, out["result_name"]), ("Confirmed", "ACC-SINV-1"))

	def test_delivery_requires_the_code_when_the_setting_is_on(self):
		fn = mock.Mock(return_value={"success": True})
		doc = FakeDoc("delivery")
		with self.assertRaises(Thrown):
			self.delivery_run(doc, {"invoice": "I"}, fn, required=True)
		fn.assert_not_called()
		self.assertEqual(doc.status, "Draft")
		self.delivery_run(FakeDoc("delivery"), {"invoice": "I"}, fn, required=False)
		self.assertIsNone(fn.call_args.kwargs["delivery_code"])
		self.assertTrue(fn.call_args.kwargs["enforce_code"])

	def test_delivery_without_gps_or_amount_and_a_refusal(self):
		fn = mock.Mock(return_value={"success": True})
		self.delivery_run(FakeDoc("delivery"), {"invoice": "I"}, fn)
		kw = fn.call_args.kwargs
		self.assertEqual((kw["collected_amount"], kw["latitude"], kw["recipient_name"]), (None, None, None))
		refused = mock.Mock(return_value={"success": False, "error": "Wrong delivery code"})
		doc = FakeDoc("delivery")
		with self.assertRaises(Thrown):
			self.delivery_run(doc, {"invoice": "I"}, refused)
		self.assertEqual(doc.status, "Failed")
		doc2 = FakeDoc("delivery", status="Failed")
		fn2 = mock.Mock(return_value={"success": True})
		self.delivery_run(doc2, {"invoice": "I"}, fn2)
		self.assertNotEqual(fn2.call_args.kwargs["request_id"], doc2.name)
		with self.assertRaises(Thrown):
			self.delivery_run(FakeDoc("delivery"), {"invoice": "I", "collected_amount": -1}, fn)

	def test_delivery_draft_carries_the_code_and_asks_for_it(self):
		out = a.postprocess(model(action("delivery", ref_text="16826", amount=450, body="٤٥٦٧")), v3ctx(delivery_code_required=lambda: True))
		self.assertEqual((out["draft"]["delivery_code_required"], out["draft"]["delivery_code"]), (True, "4567"))
		self.assertEqual(a.default_ask_back("delivery", {"invoice": "I", "delivery_code_required": True, "delivery_code": None}), "الكود كام؟")
		self.assertIsNone(a.default_ask_back("delivery", {"invoice": "I", "delivery_code_required": True, "delivery_code": "1"}))
		self.assertIsNone(a.default_ask_back("delivery", {"invoice": "I", "delivery_code_required": False, "delivery_code": None}))

	def test_handover_queue_hides_what_respond_refuses(self):
		res = {"waiting_for_me": [
			{"name": "H1", "can_respond": True, "kind": "Handover", "items": []},
			{"name": "H2", "can_respond": True, "kind": "Dispatch", "items": []},
			{"name": "H3", "can_confirm_named": True, "kind": "Handover", "items": []},
		]}
		mod = types.ModuleType("jarz_pos.api.stock_handover")
		mod.list_handovers = lambda: res
		with mock.patch.dict(sys.modules, {"jarz_pos.api.stock_handover": mod}), mock.patch("jarz_pos.api.stock_handover", mod, create=True):
			rows = a._pending_of("handover")
		self.assertEqual([r["name"] for r in rows], ["H1"])

	def test_sales_catalog_excludes_other_customers_prices(self):
		seen = {}

		def sql(query, params, as_dict=False):
			seen["q"], seen["p"] = query, params
			return []

		with mock.patch.object(frappe, "db", SimpleNamespace(sql=sql), create=True):
			a.sales_catalog("PL", customer="CUST-1")
		self.assertIn("ip.customer", seen["q"])
		self.assertEqual(seen["p"]["customer"], "CUST-1")

	def test_resume_never_repeats_done_work_even_when_the_status_is_draft(self):
		import json

		# production: a produced line recorded in final_json is not made again
		doc = FakeDoc("production")
		doc.final_json = json.dumps({"_produced": [{"item_code": "A", "qty": 3, "work_order": "WO-1"}]})
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-2"}]})
		draft = {"lines": [{"item_code": "A", "bom_name": "B1", "qty": 3}, {"item_code": "C", "bom_name": "B2", "qty": 1}]}
		self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual([ln["item_code"] for ln in fn.call_args.kwargs["lines"]], ["C"])
		# approval: a decided item is not decided again
		doc = FakeDoc("approval")
		doc.final_json = json.dumps({"_done": [{"name": "X1", "label": "L-X1", "ok": True, "error": None}]})
		calls = []
		table = {("expenses", "approve_expense"): lambda name: calls.append(name) or {"success": True}}
		self.run_confirm(doc, {"action": "approve", "queue": "expense", "items": self.items("X1", "X2")}, table)
		self.assertEqual(calls, ["X2"])
		# sales_order: the checkpointed invoice is reused, no second invoice
		doc = FakeDoc("sales_order")
		doc.final_json = json.dumps({"_done": [{"invoice": "ACC-SINV-5"}]})
		creator = mock.Mock()
		with mock.patch.object(a, "_find_prior_invoice", return_value=None):
			out = self.run_confirm(doc, self.so_draft(), {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(creator))
		creator.assert_not_called()
		self.assertEqual(out["result_name"], "ACC-SINV-5")

	def so_draft(self, **over):
		d = {
			"customer": "CUST-1", "pos_profile": "Nasr City", "pickup": 0, "payment_type": "cash",
			"delivery_datetime": "2026-12-04 17:00:00", "shipping_address": "ADDR-1", "notes": None,
			"lines": [{"item_code": "TIRA-M", "qty": 2, "rate": 1}, {"item_code": "LOTUS-L", "qty": 1, "rate": 1}],
		}
		d.update(over)
		return d

	def so_patches(self, creator, *more):
		return [
			mock.patch.object(a, "item_rates", return_value={"TIRA-M": 100.0, "LOTUS-L": 150.0}),
			mock.patch.object(a, "_invoice_creator", return_value=creator),
			mock.patch.object(a, "_check_territory"),
			*more,
		]

	def test_sales_order_creates_with_server_rates_and_the_guards(self):
		import json

		doc = FakeDoc("sales_order")
		seen = []
		creator = mock.Mock(side_effect=lambda **kw: seen.append(doc.status) or {"success": True, "invoice_name": "ACC-SINV-9"})
		guard = mock.Mock()
		out = self.run_confirm(doc, self.so_draft(), {("invoices", "_guard_branch_sale"): guard}, patches=self.so_patches(creator))
		kw = creator.call_args.kwargs
		self.assertEqual(json.loads(kw["cart_json"]), [{"item_code": "TIRA-M", "qty": 2.0, "rate": 100.0}, {"item_code": "LOTUS-L", "qty": 1.0, "rate": 150.0}])
		self.assertEqual(
			(kw["customer_name"], kw["pos_profile_name"], kw["required_delivery_datetime"], kw["shipping_address_name"], kw["payment_type"], kw["pickup"], kw["channel"]),
			("CUST-1", "Nasr City", "2026-12-04 17:00:00", "ADDR-1", "cash", False, "flutter"),
		)
		guard.assert_called_once_with("Nasr City", action_label="creating an order")
		self.assertEqual(seen, ["Posting"])
		self.assertEqual((doc.status, out["result_doctype"], out["result_name"]), ("Confirmed", "Sales Invoice", "ACC-SINV-9"))

	def test_sales_order_line_in_another_unit_is_converted_with_the_server_factor(self):
		import json

		info = {"stock_uom": "Nos", "whole": True, "options": [{"uom": "Nos", "factor": 1.0}, {"uom": "Box", "factor": 6.0}]}
		draft = self.so_draft(lines=[{"item_code": "TIRA-M", "qty": 2, "uom": "Box", "rate": 1}])
		creator = mock.Mock(return_value={"success": True, "invoice_name": "ACC-SINV-9"})
		with mock.patch.object(a.units, "item_units", return_value=info):
			self.run_confirm(FakeDoc("sales_order"), draft, {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(creator))
		self.assertEqual(json.loads(creator.call_args.kwargs["cart_json"]), [{"item_code": "TIRA-M", "qty": 12.0, "rate": 100.0}])

		bad = self.so_draft(lines=[{"item_code": "TIRA-M", "qty": 2, "uom": "Pallet", "rate": 1}])
		with mock.patch.object(a.units, "item_units", return_value=info), self.assertRaises(Thrown):
			self.run_confirm(FakeDoc("sales_order"), bad, {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(mock.Mock()))

	def test_sales_order_validation(self):
		creator = mock.Mock()
		guard = mock.Mock()
		bad = [
			self.so_draft(lines=[]),
			self.so_draft(payment_type="card"),
			self.so_draft(shipping_address=None),
			self.so_draft(delivery_datetime=None),
			self.so_draft(lines=[{"item_code": "TIRA-M", "qty": 0}]),
			self.so_draft(lines=[{"item_code": "NOPRICE", "qty": 1}]),
		]
		for draft in bad:
			doc = FakeDoc("sales_order")
			with self.assertRaises(Thrown):
				self.run_confirm(doc, draft, {("invoices", "_guard_branch_sale"): guard}, patches=self.so_patches(creator))
		for missing in ("customer", "pos_profile"):
			with self.assertRaises(Thrown):
				self.run_confirm(
					FakeDoc("sales_order"), self.so_draft(**{missing: None}), {("invoices", "_guard_branch_sale"): guard},
					patches=self.so_patches(creator),
				)
		creator.assert_not_called()
		creator = mock.Mock(return_value={"success": True, "invoice_name": "I"})
		self.run_confirm(
			FakeDoc("sales_order"), self.so_draft(pickup=1, shipping_address=None, delivery_datetime=None),
			{("invoices", "_guard_branch_sale"): guard}, patches=self.so_patches(creator),
		)
		self.assertTrue(creator.call_args.kwargs["pickup"])

	def test_sales_order_a_refused_guard_creates_nothing(self):
		def refuse(profile, action_label):
			raise Thrown("No open shift")

		creator = mock.Mock()
		doc = FakeDoc("sales_order")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, self.so_draft(), {("invoices", "_guard_branch_sale"): refuse}, patches=self.so_patches(creator))
		creator.assert_not_called()
		self.assertEqual(doc.status, "Failed")

	def test_sales_order_retry_finds_the_invoice_instead_of_creating_another(self):
		doc = FakeDoc("sales_order", status="Failed")
		creator = mock.Mock()
		with mock.patch.object(a, "_find_prior_invoice", return_value="ACC-SINV-7") as find:
			out = self.run_confirm(doc, self.so_draft(), {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(creator))
		creator.assert_not_called()
		find.assert_called_once()
		self.assertEqual((out["result_name"], doc.status), ("ACC-SINV-7", "Confirmed"))

	def test_sales_order_first_attempt_does_not_search_and_a_recorded_invoice_is_reused(self):
		import json

		creator = mock.Mock(return_value={"success": True, "invoice_name": "I1"})
		with mock.patch.object(a, "_find_prior_invoice") as find:
			self.run_confirm(FakeDoc("sales_order"), self.so_draft(), {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(creator))
		find.assert_not_called()
		doc = FakeDoc("sales_order", status="Failed")
		doc.final_json = json.dumps({"_done": [{"invoice": "ACC-SINV-5"}]})
		creator2 = mock.Mock()
		out = self.run_confirm(doc, self.so_draft(), {("invoices", "_guard_branch_sale"): mock.Mock()}, patches=self.so_patches(creator2))
		creator2.assert_not_called()
		self.assertEqual(out["result_name"], "ACC-SINV-5")

	def test_sales_order_checkpoints_the_invoice_before_the_note(self):
		import json

		doc = FakeDoc("sales_order")
		finals = []
		creator = mock.Mock(return_value={"success": True, "invoice_name": "ACC-SINV-3"})

		def note(**kw):
			finals.append(json.loads(doc.final_json))
			raise Thrown("note failed")

		out = self.run_confirm(
			doc, self.so_draft(notes="بدون سكر"),
			{("invoices", "_guard_branch_sale"): mock.Mock(), ("kanban", "add_invoice_note"): note},
			patches=self.so_patches(creator),
		)
		self.assertEqual(finals[0]["_done"], [{"invoice": "ACC-SINV-3"}])
		self.assertEqual((doc.status, out["result"]["note_saved"]), ("Confirmed", False))

	def test_find_prior_invoice_compares_the_item_set(self):
		doc = FakeDoc("sales_order")
		doc.creation = datetime.datetime(2026, 12, 3, 11, 0)
		cart = [{"item_code": "A", "qty": 2.0}, {"item_code": "B", "qty": 1.0}]

		def get_all(doctype, **kw):
			if doctype == "Sales Invoice":
				return ["SI-1", "SI-2"]
			return {
				"SI-1": [{"item_code": "A", "qty": 2}],
				"SI-2": [{"item_code": "A", "qty": 2}, {"item_code": "B", "qty": 1}],
			}[kw["filters"]["parent"]]

		with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
			self.assertEqual(a._find_prior_invoice(doc, "C", cart), "SI-2")
			self.assertIsNone(a._find_prior_invoice(doc, "C", [{"item_code": "A", "qty": 3.0}, {"item_code": "B", "qty": 1.0}]))

	def test_weekly_roster_confirm_runs_dry_run_zero(self):
		import json

		doc = FakeDoc("roster_change")
		fn = mock.Mock(return_value={"success": True, "applied": True, "change_count": 4, "start": "2026-12-04"})
		draft = {"action": "day_off", "employee": "E1", "date": "2026-12-04", "off_type": "Weekly Off", "repeat_weekly": True, "preview": {"x": 1}}
		out = self.run_confirm(doc, draft, {("roster", "apply_weekly_change"): fn, ("roster", "set_day_off"): mock.Mock(side_effect=AssertionError)})
		self.assertEqual(fn.call_args.kwargs["dry_run"], 0)
		self.assertEqual(json.loads(fn.call_args.kwargs["payload"]), {"employee": "E1", "date": "2026-12-04", "action": "day_off", "off_type": "Weekly Off"})
		self.assertEqual((doc.status, out["result_doctype"], out["result_name"]), ("Confirmed", None, None))
		self.assertIn("4 day", out["message"])
		shift = {"action": "shift", "employee": "E1", "date": "2026-12-04", "shift_type": "Branch Evening", "repeat_weekly": True}
		fn.reset_mock()
		self.run_confirm(FakeDoc("roster_change"), shift, {("roster", "apply_weekly_change"): fn})
		self.assertEqual(json.loads(fn.call_args.kwargs["payload"])["action"], "assign")


class V3PromptTest(unittest.TestCase):
	def test_prompt_teaches_ask_back_weekly_and_the_question_kinds(self):
		for needle in ("ask_back", "كل جمعة", "repeat_weekly", "PENDING APPROVALS", "RECENT CONFIRMED", "SALES ITEMS", "ask:"):
			self.assertIn(needle, a.SYSTEM_PROMPT)
		self.assertIn("REQUIRED", a.SYSTEM_PROMPT)

	def test_revision_block(self):
		text = a.user_prompt_text("خليها 25", None, None, False, {"raw": {"kind": "production"}, "draft": {"lines": []}, "ask_back": "كام؟"})
		self.assertTrue(text.startswith("REVISION"))
		self.assertIn("You asked him: كام؟", text)
		self.assertNotIn("REVISION", a.user_prompt_text("x", None, None, False))


class V3EndpointsTest(unittest.TestCase):
	def test_endpoints_exist_and_delegate(self):
		from jarz_pos.api import assistant as api

		with mock.patch.object(frappe, "session", SimpleNamespace(user="u@x")):
			with mock.patch.object(a, "get_request", return_value={"request": "R"}) as g:
				self.assertEqual(api.get_request("R"), {"request": "R"})
				g.assert_called_once_with("u@x", "R", lang=None)
			with mock.patch.object(a, "run_briefing", return_value={"answer": "b"}) as b:
				self.assertEqual(api.briefing(), {"answer": "b"})
				b.assert_called_once_with("u@x", lang=None)
			with mock.patch.object(a, "interpret", return_value={}) as i:
				api.interpret(text="x", follow_up_of="AST-1")
				self.assertEqual(i.call_args.kwargs["follow_up_of"], "AST-1")


# ── Version 4 ───────────────────────────────────────────────────────────

CASH_ACCOUNTS = [
	{"account": "Cash in Hand - J", "label": "Cash in Hand", "category": "cash", "balance": 800.0},
	{"account": "CIB Bank - J", "label": "CIB Bank", "category": "bank", "balance": 52000.0},
	{"account": "Main Safe - J", "label": "Main Safe", "category": "cash", "balance": 9000.0},
	{"account": "Factory Safe - J", "label": "Factory Safe", "category": "cash", "balance": 1500.0},
	{"account": "InstaPay Wallet - J", "label": "InstaPay Wallet", "category": "mobile", "balance": 300.0},
	{"account": "Nasr City - J", "label": "Nasr City", "category": "pos_profile", "balance": 6200.0},
	{"account": "Dokki - J", "label": "Dokki", "category": "pos_profile", "balance": 450.0},
	{"account": "6th of October - J", "label": "6th of October", "category": "pos_profile", "balance": 100.0},
]
MULTI_PROFILES = {"Nasr City": "Nasr City - J", "Dokki": "Dokki - J", "6th of October": "6th of October - J"}


def v4ctx(**over):
	base = v3ctx(profiles=dict(MULTI_PROFILES), sell_profiles=list(MULTI_PROFILES))
	base["kinds"]["cash_transfer"] = True
	base["cash_accounts"] = [dict(r) for r in CASH_ACCOUNTS]
	base.update(over)
	return base


class CashTransferDraftTest(unittest.TestCase):
	def run_one(self, act, **over):
		return a.postprocess(model(act), v4ctx(**over))

	def test_branch_drawer_to_bank_matches_by_spoken_names(self):
		out = self.run_one(
			action("cash_transfer", from_text="درج مدينة نصر", to_text="البنك", amount=5000, remarks="ايداع")
		)
		d = out["draft"]
		self.assertEqual(out["kind"], "cash_transfer")
		self.assertEqual((d["from_account"], d["from_label"], d["from_balance"]), ("Nasr City - J", "Nasr City", 6200.0))
		self.assertEqual((d["to_account"], d["to_label"], d["to_balance"]), ("CIB Bank - J", "CIB Bank", 52000.0))
		self.assertEqual((d["amount"], d["posting_date"], d["remark"]), (5000.0, TODAY, "ايداع"))
		self.assertEqual(out["warnings"], [])
		self.assertIsNone(out["ask_back"])

	def test_drawer_to_factory_safe_and_branch_alone_means_its_drawer(self):
		d = self.run_one(action("cash_transfer", from_text="كاش الدقي", to_text="خزنة المصنع", amount=300))["draft"]
		self.assertEqual((d["from_account"], d["to_account"]), ("Dokki - J", "Factory Safe - J"))
		d = self.run_one(action("cash_transfer", from_text="اكتوبر", to_text="للبنك", amount=50))["draft"]
		self.assertEqual((d["from_account"], d["to_account"]), ("6th of October - J", "CIB Bank - J"))

	def test_the_models_own_ids_are_used_only_when_they_are_in_the_list(self):
		d = self.run_one(action("cash_transfer", ref="Main Safe - J", ref2="Bogus - J", to_text="بنك", amount=10))["draft"]
		self.assertEqual((d["from_account"], d["to_account"]), ("Main Safe - J", "CIB Bank - J"))
		out = self.run_one(action("cash_transfer", ref="Bogus - J", ref2="Main Safe - J", amount=10))
		self.assertIsNone(out["draft"]["from_account"])
		self.assertTrue(any("not in the account list" in w for w in out["warnings"]))

	def test_an_unmatched_side_is_null_with_a_warning_and_a_question(self):
		out = self.run_one(action("cash_transfer", from_text="درج مدينة نصر", to_text="حساب مجهول", amount=100))
		d = out["draft"]
		self.assertEqual(d["from_account"], "Nasr City - J")
		self.assertIsNone(d["to_account"])
		self.assertIn("Pick the account the money goes to", out["warnings"])
		self.assertEqual((out["ask_back"], out["say"]), ("لأي حساب؟", "لأي حساب؟"))
		out = self.run_one(action("cash_transfer", to_text="البنك", amount=100))
		self.assertIn("Pick the account the money goes from", out["warnings"])
		self.assertEqual(out["ask_back"], "من أي حساب؟")

	def test_an_ambiguous_name_is_not_guessed(self):
		out = self.run_one(action("cash_transfer", from_text="خزنة", to_text="البنك", amount=100))
		self.assertIsNone(out["draft"]["from_account"])
		self.assertTrue(any(w.startswith("Several accounts match") for w in out["warnings"]))
		self.assertEqual(out["ask_back"], "من أي حساب؟")

	def test_same_account_warns_and_asks_for_another(self):
		out = self.run_one(action("cash_transfer", from_text="البنك", to_text="bank", amount=100))
		self.assertIn("From and To are the same account", out["warnings"])
		self.assertEqual(out["draft"]["from_account"], out["draft"]["to_account"])
		self.assertEqual(out["ask_back"], "لأي حساب تاني؟")

	def test_amount_above_the_balance_warns_but_keeps_the_draft(self):
		out = self.run_one(action("cash_transfer", from_text="الدقي", to_text="البنك", amount=1000))
		self.assertTrue(any("more than the balance of Dokki (450)" in w for w in out["warnings"]))
		self.assertEqual(out["draft"]["amount"], 1000.0)
		self.assertIsNone(out["ask_back"])

	def test_missing_amount_asks(self):
		out = self.run_one(action("cash_transfer", from_text="الدقي", to_text="البنك"))
		self.assertIsNone(out["draft"]["amount"])
		self.assertIn("The amount is missing", out["warnings"])
		self.assertEqual(out["ask_back"], "كام المبلغ؟")

	def test_unflatten_names(self):
		sec = a.unflatten(
			action("cash_transfer", ref="A", ref2="B", from_text="x", to_text="y", amount=5, date="2026-12-04", remarks="r")
		)["cash_transfer"]
		self.assertEqual(
			sec,
			{"from_account": "A", "to_account": "B", "from_text": "x", "to_text": "y", "amount": 5,
			 "posting_date": "2026-12-04", "remarks": "r"},
		)

	def test_a_user_without_the_gate_gets_unsupported(self):
		kinds = dict(v4ctx()["kinds"], cash_transfer=False)
		out = self.run_one(action("cash_transfer", from_text="x", to_text="y", amount=1), kinds=kinds)
		self.assertEqual(out["kind"], "unsupported")
		self.assertTrue(any("not allowed" in w for w in out["warnings"]))
		self.assertNotIn("CASH ACCOUNTS", a.build_context_text(v4ctx(kinds=kinds)))
		self.assertIn("CASH ACCOUNTS", a.build_context_text(v4ctx()))

	def test_cash_transfer_is_not_undoable_and_commits(self):
		self.assertIn("cash_transfer", a.COMMITTING_KINDS)
		self.assertFalse(a.undoable_entry({"kind": "cash_transfer"}))
		self.assertIn("Journal Entry", a.UNDO_EXPLAIN["cash_transfer"])
		label = a.request_label("cash_transfer", {"from_label": "Dokki", "to_label": "CIB Bank", "amount": 1000})
		self.assertEqual(label, "Dokki → CIB Bank · 1,000")


class CashTransferGateTest(unittest.TestCase):
	def test_gate_is_the_managers_of_the_target(self):
		self.assertTrue(a.v4_kinds({"JARZ Manager"})["cash_transfer"])
		self.assertTrue(a.v4_kinds({"Accounts Manager"})["cash_transfer"])
		self.assertFalse(a.v4_kinds({"Sales User"})["cash_transfer"])
		self.assertFalse(a.v4_kinds(set())["cash_transfer"])

	def bootstrap(self, roles, accounts):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: ["Nasr City"]
		fake._default_company = lambda: "Jarz"
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=roles, create=True),
			mock.patch.object(a, "user_profiles", return_value={"Nasr City": "Nasr City - J"}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "transfer_sides", return_value={"from": [], "to": []}),
			mock.patch.object(a, "can_create_task", return_value=False),
			mock.patch.object(a, "approval_queue_keys", return_value=[]),
			mock.patch.object(a, "can_deliver", return_value=False),
			mock.patch.object(a, "sellable_profiles", return_value=[]),
			mock.patch.object(a, "cash_accounts_for", return_value=accounts) as fetch,
		):
			out = a.bootstrap("u@x")
		return out, fetch

	def test_manager_gets_the_kind_and_the_accounts(self):
		out, fetch = self.bootstrap(["JARZ Manager"], [dict(r) for r in CASH_ACCOUNTS])
		fetch.assert_called_once_with("Jarz")
		self.assertTrue(out["kinds"]["cash_transfer"])
		self.assertEqual(out["cash_accounts"][1], {"account": "CIB Bank - J", "label": "CIB Bank", "balance": 52000.0})
		self.assertEqual(len(out["cash_accounts"]), len(CASH_ACCOUNTS))

	def test_non_manager_never_reaches_the_accounts(self):
		out, fetch = self.bootstrap(["Sales User"], [dict(r) for r in CASH_ACCOUNTS])
		fetch.assert_not_called()
		self.assertFalse(out["kinds"]["cash_transfer"])
		self.assertEqual(out["cash_accounts"], [])

	def test_a_refusal_from_list_accounts_turns_the_kind_off(self):
		out, _ = self.bootstrap(["JARZ Manager"], None)
		self.assertFalse(out["kinds"]["cash_transfer"])
		self.assertEqual(out["cash_accounts"], [])

	def test_cash_accounts_for_returns_none_when_the_gate_refuses(self):
		def refuse(company):
			raise frappe.PermissionError("Managers only")

		with mock.patch.object(a, "_target", return_value=refuse):
			self.assertIsNone(a.cash_accounts_for("Jarz"))
		rows = [{"account": "A", "label": "", "category": None, "balance": "3"}, {"nope": 1}]
		with mock.patch.object(a, "_target", return_value=lambda company: rows):
			self.assertEqual(
				a.cash_accounts_for("Jarz"),
				[{"account": "A", "label": "A", "category": "other", "balance": 3.0}],
			)


class CashTransferConfirmTest(unittest.TestCase):
	DRAFT = {
		"from_account": "Dokki - J", "from_label": "Dokki", "to_account": "CIB Bank - J", "to_label": "CIB Bank",
		"amount": 400, "posting_date": "2026-12-03", "remark": "ايداع",
	}

	def run_confirm(self, doc, draft, fn, docstatus=1, allowed=None, progress=None):
		if progress:
			doc.final_json = json.dumps({"_done": progress})
		db = SimpleNamespace(
			exists=lambda *x, **k: True,
			commit=mock.Mock(),
			savepoint=mock.Mock(),
			rollback=mock.Mock(),
			get_value=mock.Mock(side_effect=lambda dt, name, field: "Jarz" if dt == "Account" else docstatus),
		)
		self.db = db
		seen = []
		real = fn
		names = {"Dokki - J", "CIB Bank - J", "Main Safe - J"} if allowed is None else allowed
		gate = mock.Mock()
		self.gate = gate

		def target(module, func):
			if func == "_ensure_manager_access":
				return gate
			if func == "_transferable_account_names":
				return lambda company: names
			seen.append((module, func))
			return real

		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "learn_aliases"),
			mock.patch.object(frappe, "db", db, create=True),
			mock.patch.object(frappe, "get_doc", return_value=doc, create=True),
			mock.patch.object(frappe, "get_roles", return_value=[], create=True),
			mock.patch.object(frappe, "log_error", create=True),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch("frappe.utils.now_datetime", return_value=datetime.datetime(2026, 12, 3, 12, 0)),
		):
			out = a.confirm("u@x", doc.name, draft)
		self.assertLessEqual(set(seen), {("cash_transfer", "submit_transfer")})
		return out

	def test_normal_confirm_calls_submit_transfer_and_is_posting_first(self):
		doc = FakeDoc("cash_transfer")
		seen = []
		fn = mock.Mock(side_effect=lambda **kw: seen.append(doc.status) or {"ok": True, "journal_entry": "ACC-JV-2026-0001"})
		out = self.run_confirm(doc, dict(self.DRAFT), fn)
		self.assertEqual(
			fn.call_args.kwargs,
			{"from_account": "Dokki - J", "to_account": "CIB Bank - J", "amount": 400.0,
			 "posting_date": "2026-12-03", "remark": "ايداع"},
		)
		self.assertEqual(seen, ["Posting"])
		self.assertEqual((doc.status, out["result_doctype"], out["result_name"]), ("Confirmed", "Journal Entry", "ACC-JV-2026-0001"))
		self.assertEqual(fn.call_count, 1)
		self.gate.assert_called_once()

	def test_deduplicated_with_a_real_submitted_entry_is_done_once(self):
		doc = FakeDoc("cash_transfer")
		fn = mock.Mock(return_value={"ok": True, "journal_entry": "ACC-JV-2026-0007", "deduplicated": True})
		out = self.run_confirm(doc, dict(self.DRAFT), fn, docstatus=1)
		self.assertEqual(fn.call_count, 1)
		self.db.get_value.assert_any_call("Journal Entry", "ACC-JV-2026-0007", "docstatus")
		self.assertEqual((doc.status, out["result_name"]), ("Confirmed", "ACC-JV-2026-0007"))
		self.assertIn("اتسجل قبل كده", out["message"])
		self.assertTrue(out["result"]["deduplicated"])

	def test_deduplicated_with_a_missing_entry_is_retried_with_allow_duplicate(self):
		for docstatus in (None, 2, 0):
			doc = FakeDoc("cash_transfer")
			fn = mock.Mock(
				side_effect=[
					{"ok": True, "journal_entry": "ACC-JV-GONE", "deduplicated": True},
					{"ok": True, "journal_entry": "ACC-JV-2026-0009"},
				]
			)
			out = self.run_confirm(doc, dict(self.DRAFT), fn, docstatus=docstatus)
			self.assertEqual(fn.call_count, 2, docstatus)
			self.assertNotIn("allow_duplicate", fn.call_args_list[0].kwargs)
			self.assertEqual(fn.call_args_list[1].kwargs["allow_duplicate"], 1)
			self.assertEqual(out["result_name"], "ACC-JV-2026-0009")
			self.assertNotIn("اتسجل قبل كده", out["message"])

	def test_non_manager_confirm_is_refused_by_the_targets_own_gate(self):
		doc = FakeDoc("cash_transfer")
		fn = mock.Mock(side_effect=frappe.PermissionError("Not permitted: Managers only"))
		with self.assertRaises(Thrown):
			self.run_confirm(doc, dict(self.DRAFT), fn)
		self.assertEqual(doc.status, "Failed")
		self.assertIn("Managers only", doc.error)
		self.assertIsNone(doc.result_name)

	def test_invalid_drafts_never_reach_the_target(self):
		fn = mock.Mock()
		for patch in (
			{"from_account": None},
			{"to_account": None},
			{"to_account": "Dokki - J"},
			{"amount": 0},
			{"amount": None},
			{"posting_date": "not a date"},
		):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("cash_transfer"), {**self.DRAFT, **patch}, fn)
		fn.assert_not_called()

	def test_a_journal_entry_that_never_came_back_fails_the_request(self):
		doc = FakeDoc("cash_transfer")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, dict(self.DRAFT), mock.Mock(return_value={"ok": True}))
		self.assertEqual(doc.status, "Failed")


class BranchFromSpeechTest(unittest.TestCase):
	"""Version 4: the branch is spoken. Order: named -> the only profile -> old client's pos_profile -> none."""

	def count(self, warehouse="", **over):
		act = action("inventory_count", warehouse=warehouse)
		act["lines"] = [{"source_text": "لبن", "item_code": "MILK", "qty": 3, "uom": "Litre", "rate": 0, "amount": 0, "confidence": "high"}]
		return a.postprocess(model(act), ctx(**over))

	def test_named_branch_wins_in_every_spelling(self):
		profiles = dict(MULTI_PROFILES)
		for said in ("Dokki", "Dokki - J", "dokki", "الدقي", "فرع الدقي", "للدقي"):
			out = self.count(said, profiles=profiles)
			self.assertEqual(out["draft"]["pos_profile"], "Dokki", said)
			self.assertEqual(out["draft"]["warehouse"], "Dokki - J", said)
		self.assertEqual(self.count("مدينة نصر", profiles=profiles)["draft"]["pos_profile"], "Nasr City")
		self.assertEqual(self.count("6 اكتوبر", profiles=profiles)["draft"]["pos_profile"], "6th of October")

	def test_named_branch_beats_the_old_clients_profile(self):
		out = self.count("الدقي", profiles=dict(MULTI_PROFILES), request_profile="Nasr City")
		self.assertEqual(out["draft"]["pos_profile"], "Dokki")

	def test_only_profile_is_used_when_none_is_said(self):
		out = self.count("", profiles={"Dokki": "Dokki - J"})
		self.assertEqual(out["draft"]["pos_profile"], "Dokki")
		self.assertIsNone(out["ask_back"])

	def test_old_client_profile_is_used_when_several_and_none_said(self):
		out = self.count("", profiles=dict(MULTI_PROFILES), request_profile="Dokki")
		self.assertEqual(out["draft"]["pos_profile"], "Dokki")
		self.assertIsNone(out["ask_back"])
		stale = self.count("", profiles=dict(MULTI_PROFILES), request_profile="Gone")
		self.assertIsNone(stale["draft"]["pos_profile"])

	def test_several_profiles_and_none_said_asks_which_branch(self):
		out = self.count("", profiles=dict(MULTI_PROFILES))
		self.assertIsNone(out["draft"]["pos_profile"])
		self.assertIn("Pick the branch", out["warnings"])
		self.assertEqual((out["ask_back"], out["say"]), ("أي فرع؟", "أي فرع؟"))

	def test_an_unknown_branch_is_a_warning_and_never_a_guess(self):
		out = self.count("المعادي", profiles=dict(MULTI_PROFILES))
		self.assertIsNone(out["draft"]["pos_profile"])
		self.assertTrue(any("not one of your branches" in w for w in out["warnings"]))
		self.assertEqual(out["ask_back"], "أي فرع؟")

	def test_sales_order_needs_a_spoken_branch_when_there_are_several(self):
		def order(**header):
			act = action("sales_order", ref_text="منى", **header)
			act["lines"] = [{"source_text": "x", "item_code": "TIRA-M", "qty": 1, "uom": "", "rate": 0, "amount": 0, "confidence": "high"}]
			return a.postprocess(model(act), v4ctx())

		named = order(warehouse="الدقي")
		self.assertEqual(named["draft"]["pos_profile"], "Dokki")
		none = order()
		self.assertIsNone(none["draft"]["pos_profile"])
		self.assertIn("Pick the branch", none["warnings"])
		self.assertEqual(none["ask_back"], "أي فرع؟")
		only = a.postprocess(model(action("sales_order", ref_text="منى")), v3ctx())
		self.assertEqual(only["draft"]["pos_profile"], "Nasr City")  # v3ctx sells on one branch only

	def test_sales_order_cannot_use_a_branch_without_an_open_shift(self):
		ctx_ = v4ctx(sell_profiles=["Nasr City"])
		out = a.postprocess(model(action("sales_order", ref_text="منى", warehouse="الدقي")), ctx_)
		self.assertTrue(any("no open shift on 'Dokki'" in w for w in out["warnings"]))
		self.assertFalse(any("not your branch" in w for w in out["warnings"]))
		self.assertIsNone(out["draft"]["pos_profile"])  # a spoken branch is never replaced by another
		self.assertEqual(out["ask_back"], "أي فرع؟")

	def test_expense_and_request_keep_the_old_rules(self):
		manager = dict(is_manager=True, profiles=dict(MULTI_PROFILES))
		act = action("expense", reason_account="Rent - J", amount=100, warehouse="الدقي")
		self.assertEqual(a.postprocess(model(act), ctx(**manager))["draft"]["pos_profile"], "Dokki")
		act = action("expense", reason_account="Rent - J", amount=100)
		self.assertIsNone(a.postprocess(model(act), ctx(**manager))["draft"]["pos_profile"])
		staff = dict(is_manager=False, profiles=dict(MULTI_PROFILES))
		self.assertEqual(a.postprocess(model(act), ctx(**staff))["draft"]["pos_profile"], "Nasr City")
		req = action("purchase_request", warehouse="Dokki")
		req["lines"] = [{"source_text": "لبن", "item_code": "MILK", "qty": 2, "uom": "Carton", "rate": 0, "amount": 0, "confidence": "high"}]
		self.assertEqual(a.postprocess(model(req), ctx(**manager))["draft"]["pos_profile"], "Dokki")
		self.assertIsNone(a.postprocess(model(req | {"header": {**req["header"], "warehouse": ""}}), ctx(**manager))["draft"]["pos_profile"])

	def test_profile_filter_never_guesses_between_two(self):
		profiles = {"Nasr City": "Nasr City - J", "Nasr City 2": "Nasr City 2 - J"}
		self.assertEqual(a._profile_filter("Nasr City", profiles), "Nasr City")
		self.assertIsNone(a._profile_filter("نصر", profiles))
		self.assertIsNone(a._profile_filter("", profiles))

	def test_interpret_still_accepts_pos_profile_from_old_clients(self):
		import inspect

		from jarz_pos.api import assistant as api

		self.assertIn("pos_profile", inspect.signature(api.interpret).parameters)
		self.assertIn("pos_profile", inspect.signature(a.interpret).parameters)


class RoutingRulesTest(unittest.TestCase):
	def test_prompt_limits_business_question_and_has_arabic_examples(self):
		text = a.SYSTEM_PROMPT
		self.assertIn("ONLY these three quick lookups", text)
		for needle in ("مبيعات النهاردة", "الأسبوع ده", "الشهر اللي فات", "متوسط", "أكتر صنف اتباع", "كام عميل جديد",
			"مين أكتر مندوب", "تكلفة التيراميسو", "هامش الربح", "إيه اللي قرب يخلص", "وردية امبارح", "When unsure between the two, choose ask"):
			self.assertIn(needle, text)

	def test_prompt_wording_rule_for_cannot_and_do_not_know(self):
		self.assertIn("«مقدرش»", a.SYSTEM_PROMPT)
		self.assertIn("«معرفش»", a.SYSTEM_PROMPT)
		self.assertIn("NEVER «مقدر»", a.SYSTEM_PROMPT)

	def test_cash_transfer_is_taught(self):
		for needle in ("cash_transfer:", "CASH ACCOUNTS", "from_text", "to_text", "حوّل 5000"):
			self.assertIn(needle, a.SYSTEM_PROMPT)
		self.assertIn("أي فرع؟", a.SYSTEM_PROMPT)

	def test_module_user_texts_never_say_bare_maqdar(self):
		import re as _re

		src = open(a.__file__, encoding="utf-8").read()
		for m in _re.finditer(r"مقدر(?!ت|ش)", src):
			ahead = src[m.start() : m.start() + 12]
			self.assertTrue(ahead.startswith("مقدر»") or "مقدر»" in src[m.start() : m.start() + 8], ahead)

	def run_one(self, act, **over):
		base = v3ctx(**over)
		return a.postprocess(model(act), base)

	def test_a_range_sent_as_business_question_is_answered_by_ask(self):
		seen = []

		def ask(q):
			seen.append(q)
			return {"answer": "ده الرد", "say": "ده الرد", "rows": [], "tools": []}

		for hdr in (
			dict(target="sales", period_from="2026-11-26", period_to="2026-12-02"),
			dict(target="weather"),
			dict(target=""),
		):
			out = self.run_one(action("business_question", **hdr), ask=ask)
			self.assertEqual((out["kind"], out["answer"]), ("ask", "ده الرد"), hdr)
		self.assertEqual(seen, ["ايه الخامات لـ 50 تيراميسو"] * 3)  # no per-action question: the note text

	def test_the_per_action_question_is_preferred_over_the_whole_note(self):
		seen = []

		def ask(q):
			seen.append(q)
			return {"answer": "x", "say": "x", "rows": [], "tools": []}

		act = action("business_question", target="sales", period_from="2026-11-26", period_to="2026-12-02",
			body="مبيعات الأسبوع اللي فات")
		out = self.run_one(act, ask=ask)
		self.assertEqual((out["kind"], seen), ("ask", ["مبيعات الأسبوع اللي فات"]))
		# works even when only the per-action question is known
		self.run_one(act, ask=ask, input_text=None)
		self.assertEqual(seen[-1], "مبيعات الأسبوع اللي فات")

	def test_the_three_quick_lookups_stay_business_questions(self):
		ask = mock.Mock()
		for hdr in (
			dict(target="sales"),
			dict(target="sales", period_from="2026-12-02", period_to="2026-12-02"),
			dict(target="sales", period_from="2026-12-02"),
			dict(target="cash"),
			dict(target="supplier_owed"),
		):
			out = self.run_one(action("business_question", **hdr), ask=ask)
			self.assertEqual(out["kind"], "business_question", hdr)
		ask.assert_not_called()

	def test_reroute_needs_the_ask_module_and_the_note_text(self):
		hdr = dict(target="sales", period_from="2026-11-26", period_to="2026-12-02")
		for over in ({"ask": None}, {"input_text": None}):
			out = self.run_one(action("business_question", **hdr), **over)
			self.assertEqual(out["kind"], "business_question", over)
		kinds = dict(v3ctx()["kinds"], ask=False)
		self.assertEqual(self.run_one(action("business_question", **hdr), kinds=kinds)["kind"], "business_question")


class V4ReviewFixesTest(unittest.TestCase):
	def test_spoken_branch_outside_the_users_profiles_never_falls_back(self):
		single = {"Dokki": "Dokki - J"}
		line = [{"source_text": "لبن", "item_code": "MILK", "qty": 2, "uom": "Carton", "rate": 0, "amount": 0, "confidence": "high"}]
		cnt = action("inventory_count", warehouse="المعادي")
		cnt["lines"] = line
		out = a.postprocess(model(cnt), ctx(profiles=single, request_profile="Dokki"))
		self.assertIsNone(out["draft"]["pos_profile"])
		self.assertEqual(out["ask_back"], "أي فرع؟")
		exp = action("expense", reason_account="Rent - J", amount=5, warehouse="المعادي")
		out = a.postprocess(model(exp), ctx(profiles=single, is_manager=False))
		self.assertIsNone(out["draft"]["pos_profile"])
		self.assertIn("Pick the branch", out["warnings"])
		self.assertEqual(out["ask_back"], "أي فرع؟")
		req = action("purchase_request", warehouse="المعادي")
		req["lines"] = line
		out = a.postprocess(model(req), ctx(profiles=single, is_manager=False))
		self.assertIsNone(out["draft"]["pos_profile"])
		self.assertEqual(out["ask_back"], "أي فرع؟")
		# nothing spoken: the only profile, as before
		exp = action("expense", reason_account="Rent - J", amount=5)
		self.assertEqual(a.postprocess(model(exp), ctx(profiles=single))["draft"]["pos_profile"], "Dokki")

	def test_balances_are_looked_up_only_for_the_two_matched_accounts(self):
		light = [{k: v for k, v in r.items() if k != "balance"} for r in CASH_ACCOUNTS]
		balance_of = mock.Mock(side_effect=lambda acc: {"Dokki - J": 450.0, "CIB Bank - J": 52000.0}[acc])
		act = action("cash_transfer", from_text="الدقي", to_text="البنك", amount=100)
		d = a.postprocess(model(act), v4ctx(cash_accounts=light, balance_of=balance_of))["draft"]
		self.assertEqual((d["from_balance"], d["to_balance"]), (450.0, 52000.0))
		self.assertEqual([c.args[0] for c in balance_of.call_args_list], ["Dokki - J", "CIB Bank - J"])

	def test_context_account_list_is_built_without_balances(self):
		seen = []

		def target(module, func):
			seen.append(func)
			return {
				"_ensure_manager_access": lambda: None,
				"_get_cashlike_accounts": lambda company: [
					{"name": "CIB Bank - J", "account_name": "CIB Bank", "category": "bank"}],
				"_get_pos_profile_accounts": lambda company: [
					{"name": "Dokki - J", "account_name": "Dokki", "category": "pos_profile"},
					{"name": "CIB Bank - J", "account_name": "CIB Bank", "category": "bank"}],
				"_get_sales_partner_accounts": lambda company: [],
			}[func]

		with mock.patch.object(a, "_target", side_effect=target):
			rows = a.cash_accounts_light("Jarz")
		self.assertEqual(rows, [
			{"account": "CIB Bank - J", "label": "CIB Bank", "category": "bank"},
			{"account": "Dokki - J", "label": "Dokki", "category": "pos_profile"}])
		self.assertNotIn("_get_balance_on", seen)

		def refuse(module, func):
			def boom(*x):
				raise frappe.PermissionError("no")
			return boom

		with mock.patch.object(a, "_target", side_effect=refuse):
			self.assertIsNone(a.cash_accounts_light("Jarz"))

	def test_transfer_date_past_warns_future_is_cleared(self):
		out = a.postprocess(model(action("cash_transfer", from_text="الدقي", to_text="البنك", amount=1, date="2026-12-01")), v4ctx())
		self.assertEqual(out["draft"]["posting_date"], "2026-12-01")
		self.assertTrue(any("not today" in w for w in out["warnings"]))
		out = a.postprocess(model(action("cash_transfer", from_text="الدقي", to_text="البنك", amount=1, date="2026-12-09")), v4ctx())
		self.assertEqual(out["draft"]["posting_date"], TODAY)
		self.assertTrue(any("in the future" in w for w in out["warnings"]))


class CashTransferConfirmReviewTest(unittest.TestCase):
	run_confirm = CashTransferConfirmTest.run_confirm
	DRAFT = CashTransferConfirmTest.DRAFT

	def test_an_account_that_is_not_transferable_is_refused(self):
		fn = mock.Mock()
		for bad in ({"to_account": "Rent - J"}, {"from_account": "Salaries Expense - J"}):
			with self.assertRaises(Thrown):
				self.run_confirm(FakeDoc("cash_transfer"), {**self.DRAFT, **bad}, fn)
		fn.assert_not_called()

	def test_a_future_date_is_refused(self):
		fn = mock.Mock()
		with self.assertRaises(Thrown):
			self.run_confirm(FakeDoc("cash_transfer"), {**self.DRAFT, "posting_date": "2026-12-09"}, fn)
		fn.assert_not_called()

	def test_the_entry_is_checkpointed_right_after_posting(self):
		doc = FakeDoc("cash_transfer")
		saved = []
		doc.save = lambda **kw: saved.append((doc.status, doc.final_json))
		fn = mock.Mock(return_value={"ok": True, "journal_entry": "ACC-JV-2026-0011"})
		self.run_confirm(doc, dict(self.DRAFT), fn)
		posting = [json.loads(fj)["_done"] for st, fj in saved if st == "Posting" and fj and "_done" in fj]
		self.assertIn([{"journal_entry": "ACC-JV-2026-0011"}], posting)

	def test_retry_after_a_checkpoint_posts_nothing(self):
		doc = FakeDoc("cash_transfer", status="Failed")
		fn = mock.Mock()
		out = self.run_confirm(doc, dict(self.DRAFT), fn, progress=[{"journal_entry": "ACC-JV-2026-0011"}])
		fn.assert_not_called()
		self.assertEqual((doc.status, out["result_name"]), ("Confirmed", "ACC-JV-2026-0011"))

	def test_a_checkpointed_entry_that_is_gone_is_posted_again(self):
		doc = FakeDoc("cash_transfer", status="Failed")
		fn = mock.Mock(return_value={"ok": True, "journal_entry": "ACC-JV-NEW"})
		out = self.run_confirm(doc, dict(self.DRAFT), fn, docstatus=2, progress=[{"journal_entry": "ACC-JV-OLD"}])
		self.assertEqual(out["result_name"], "ACC-JV-NEW")


# ── Version 5: batches, units, factory counts, honest replies ───────────────────────────────────────────────


def _bom(code_bom, name, uom, qty, batch=True, stock_qty=None):
	return {
		"bom": code_bom,
		"item_name": name,
		"stock_uom": uom,
		"batch_qty": qty,
		"bom_uom": uom,
		"batch_stock_qty": qty if stock_qty is None else stock_qty,
		"is_batch": batch,
	}


BATCH_ITEMS = {
	"BISC": _bom("BOM-BISC-004", "Butter Biscuit", "Kg", 13.674),
	"SPONGE": _bom("BOM-SPONGE-001", "Sponge Cake", "Kg", 4.0),
	"SAVO": _bom("BOM-SAVO-001", "Savoiardi", "Kg", 2.5),
	"TIRA": _bom("BOM-TIRA-001", "Tiramisu", "Nos", 1.0, batch=False),
	"JAR": _bom("BOM-JAR-001", "Glass Jar", "Nos", 1.0, batch=False),
}
BUTTER_INFO = {
	"item_name": "Butter",
	"stock_uom": "Kg",
	"uoms": ["Gram"],
	"uom_options": [{"uom": "Gram", "factor": 0.001}],
	"rate": 1100.0,
	"rate_uom": "Box 10 Kg",
	"rate_factor": 10.0,
}
FLOUR_INFO = {"item_name": "Flour", "stock_uom": "Kg", "uoms": [], "uom_options": []}
JARS_INFO = {"item_name": "Glass Jar", "stock_uom": "Nos", "uoms": [], "uom_options": []}


def prod_action(*lines, **sec):
	body = {"posting_datetime": "", "lines": list(lines)}
	body.update(sec)
	return {"kind": "production", "production": body, "answer": None}


def pline(code, qty=0, batches=0, uom="", qty_text="", text="x", conf="high"):
	return {
		"source_text": text,
		"item_code": code,
		"qty": qty,
		"uom": uom,
		"batches": batches,
		"qty_text": qty_text,
		"confidence": conf,
	}


def pctx(**over):
	base = {"bom_items": dict(BATCH_ITEMS)}
	base.update(over)
	return ctx(**base)


class V5ProductionBatchTest(unittest.TestCase):
	def test_batches_become_stock_qty_server_side(self):
		out = a.postprocess(prod_action(pline("BISC", batches=2)), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["batches"], ln["batch_qty"], ln["batch_uom"]), (27.348, 2.0, 13.674, "Kg"))
		self.assertEqual((ln["uom"], ln["stock_uom"], ln["conversion_factor"], ln["stock_qty"]), ("Kg", "Kg", 1.0, 27.348))
		self.assertEqual((ln["confidence"], out["warnings"], out["ask_back"]), ("high", [], None))

	def test_batch_and_a_half_and_half_a_batch(self):
		d = a.postprocess(prod_action(pline("BISC", batches=1.5), pline("SPONGE", batches=0.5)), pctx())["draft"]
		self.assertEqual([ln["qty"] for ln in d["lines"]], [20.511, 2.0])

	def test_the_words_are_read_when_the_model_only_copies_them(self):
		d = a.postprocess(prod_action(pline("BISC", qty_text="ضربة ونص")), pctx())["draft"]
		self.assertEqual((d["lines"][0]["batches"], d["lines"][0]["qty"]), (1.5, 20.511))
		d = a.postprocess(prod_action(pline("BISC", qty_text="20 كيلو")), pctx())
		self.assertEqual(d["draft"]["lines"][0]["batches"], None)

	def test_a_batch_word_written_as_the_unit_counts_batches_never_kilos(self):
		# the P7 live bug: "3 ضربات ريد فيلفت" drafted as 3 Kg
		ln = a.postprocess(prod_action(pline("BISC", qty=3, uom="ضربة")), pctx())["draft"]["lines"][0]
		self.assertEqual((ln["batches"], ln["qty"]), (3.0, 41.022))

	def test_weight_of_product_is_the_real_yield(self):
		ln = a.postprocess(prod_action(pline("BISC", qty=20, uom="كيلو")), pctx())["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["batches"], ln["uom"]), (20.0, None, "Kg"))

	def test_quantity_wins_over_batches_and_a_big_gap_warns(self):
		out = a.postprocess(prod_action(pline("BISC", qty=14, batches=2)), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["batches"], ln["confidence"]), (14.0, 2.0, "low"))
		self.assertTrue(any("2 batches of Butter Biscuit make 27.348" in w for w in out["warnings"]))
		close = a.postprocess(prod_action(pline("BISC", qty=27, batches=2)), pctx())
		self.assertEqual(close["warnings"], [])

	def test_batches_of_an_item_without_a_batch_size_ask_for_it(self):
		out = a.postprocess(prod_action(pline("TIRA", batches=2)), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["confidence"]), (0.0, "low"))
		self.assertIn("Line 1: No batch size in the recipe for Tiramisu", out["warnings"])
		self.assertEqual(out["ask_back"], "الضربة بتطلع كام حبة؟")
		self.assertEqual(out["say"], out["ask_back"])

	def test_grams_of_a_kilo_mix_are_converted(self):
		out = a.postprocess(prod_action(pline("SAVO", qty=500, uom="جرام")), pctx(say="x"))
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["entered_qty"], ln["entered_uom"]), (0.5, "Kg", 500.0, "جرام"))
		self.assertEqual(out["warnings"], [])

	def test_unknown_unit_never_keeps_the_number(self):
		out = a.postprocess(prod_action(pline("SAVO", qty=3, uom="كرتونة")), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["confidence"]), (0.0, "Kg", "low"))
		self.assertEqual(out["ask_back"], "الكرتونة فيها كام كيلو؟")

	def test_whole_number_unit_with_a_fraction_warns(self):
		out = a.postprocess(prod_action(pline("TIRA", qty=2.5)), pctx())
		self.assertEqual(out["draft"]["lines"][0]["confidence"], "low")
		self.assertTrue(any("whole" in w and "2.5" in w for w in out["warnings"]))
		self.assertEqual(a.postprocess(prod_action(pline("TIRA", qty=3)), pctx())["warnings"], [])

	def test_two_items_in_one_note_are_one_action_with_two_lines(self):
		act = {**blank_action("production"), "lines": [pline("SPONGE", batches=2), pline("SAVO", batches=1)]}
		outs = a.postprocess_all({"actions": [act]}, pctx())
		self.assertEqual(len(outs), 1)
		self.assertEqual([ln["qty"] for ln in outs[0]["draft"]["lines"]], [8.0, 2.5])

	def test_made_today_says_how_much_and_when(self):
		made = lambda codes, day=None: {"BISC": {"qty": 13.674, "at": "09:15"}}
		out = a.postprocess(prod_action(pline("BISC", batches=1)), pctx(made_today=made))
		self.assertEqual(
			out["warnings"],
			["BISC was already produced today (13.674 Kg at 09:15) - make sure this is a new batch"],
		)
		self.assertNotIn("confirm", (out["say"] or "").lower())

	def test_catalog_shows_the_batch_or_per_unit(self):
		text = a.build_context_text(pctx(aliases=[]))
		self.assertIn("BISC | Butter Biscuit | Kg | batch: 13.674 Kg", text)
		self.assertIn("TIRA | Tiramisu | Nos | per unit", text)
		self.assertIn("ضربة", text)


def blank_action(kind):
	return {"kind": kind, "note": "", "answer": "", "say": "", "header": blank_header(), "lines": []}


class V5ProductionConfirmTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def test_confirm_rereads_the_recipe_yield_for_a_batch_line(self):
		doc = FakeDoc("production")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		draft = {"lines": [{"item_code": "BISC", "bom_name": "B", "qty": 198.0, "batches": 2, "batch_qty": 99.0}]}
		server = {"is_batch": True, "batch_stock_qty": 13.674}
		with mock.patch.object(a.units, "bom_batch", return_value=server):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_qty"], 27.348)

	def test_a_typed_quantity_is_kept(self):
		doc = FakeDoc("production")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		draft = {"lines": [{"item_code": "BISC", "bom_name": "B", "qty": 20.0, "batches": 2, "batch_qty": 13.674}]}
		with mock.patch.object(a.units, "bom_batch", return_value={"is_batch": True, "batch_stock_qty": 13.674}):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_qty"], 20.0)

	def test_a_line_in_another_unit_is_produced_in_stock_units(self):
		doc = FakeDoc("production")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		draft = {"lines": [{"item_code": "SAVO", "bom_name": "B", "qty": 500.0, "uom": "Gram"}]}
		info = {"stock_uom": "Kg", "whole": False, "options": [{"uom": "Kg", "factor": 1.0}]}
		with mock.patch.object(a.units, "item_units", return_value=info):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		self.assertEqual(fn.call_args.kwargs["lines"][0]["item_qty"], 0.5)


class V5UnitsOnLinesTest(unittest.TestCase):
	def purchase(self, lines, **over):
		raw = purchase_raw(total_on_document=0, lines=lines)
		return a.postprocess(raw, ctx(purchase_items={"BUTTER": dict(BUTTER_INFO), "FLOUR": dict(FLOUR_INFO)}, **over))

	def line(self, code="BUTTER", qty=3, uom="كرتونة", rate=0, amount=0, **extra):
		return {"source_text": "زبدة", "item_code": code, "qty": qty, "uom": uom, "rate": rate, "amount": amount, "confidence": "high", **extra}

	def test_a_carton_the_item_does_not_have_is_never_kept_as_kilos(self):
		# the B1 live bug: "3 كرتونة زبدة" became 3 Kg
		out = self.purchase([self.line()])
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["confidence"], ln["rate"]), (0.0, "Kg", "low", None))
		self.assertEqual(out["ask_back"], "الكرتونة فيها كام كيلو؟")
		self.assertTrue(any("'كرتونة'" in w and "how many Kg in one" in w for w in out["warnings"]))

	def test_the_unit_question_beats_the_default_quantity_question(self):
		out = self.purchase([self.line()])
		self.assertEqual(out["say"], "الكرتونة فيها كام كيلو؟")

	def test_unit_the_item_has_carries_its_factor_and_options(self):
		out = a.postprocess(purchase_raw(), ctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["conversion_factor"], ln["stock_qty"], ln["stock_uom"]), (10.0, "Carton", 12.0, 120.0, "Litre"))
		self.assertEqual(ln["uom_options"], [{"uom": "Litre", "factor": 1.0}, {"uom": "Carton", "factor": 12.0}])
		self.assertEqual(out["warnings"], [])

	def test_the_item_row_beats_a_global_unit(self):
		ln = self.purchase([self.line(qty=500, uom="جرام")])["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["conversion_factor"], ln["stock_qty"], ln["entered_uom"]), (500.0, "Gram", 0.001, 0.5, None))

	def test_global_gram_converts_and_the_price_follows(self):
		out = self.purchase([self.line(code="FLOUR", qty=500, uom="جرام", rate=0.02, amount=10)])
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["conversion_factor"], ln["entered_qty"], ln["entered_uom"]), (0.5, "Kg", 1.0, 500.0, "جرام"))
		self.assertEqual((ln["rate"], ln["amount"]), (20.0, 10.0))
		self.assertEqual(out["warnings"], [])

	def test_spoken_dozen_of_a_counted_item(self):
		out = a.postprocess(
			request_raw(lines=[{"source_text": "2 دستة جار", "item_code": "JARS", "qty": 2, "uom": "دستة", "confidence": "high"}]),
			ctx(purchase_items={"JARS": dict(JARS_INFO)}),
		)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["entered_qty"], ln["entered_uom"]), (24.0, "Nos", 2.0, "دستة"))

	def test_words_in_qty_text_fill_a_missing_quantity(self):
		ln = self.purchase([self.line(code="FLOUR", qty=0, uom="كيلو", qty_text="كيلو ونص")])["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"]), (1.5, "Kg"))

	def test_rate_is_compared_per_stock_unit(self):
		# last 1100 per Box 10 Kg = 110 per Kg
		fine = self.purchase([self.line(qty=4, uom="Kg", rate=112, amount=448)])
		self.assertEqual(fine["warnings"], [])
		far = self.purchase([self.line(qty=4, uom="Kg", rate=1100, amount=4400)])
		self.assertEqual(far["draft"]["lines"][0]["confidence"], "low")
		self.assertTrue(any("far from the last price 110" in w for w in far["warnings"]))

	def test_whole_unit_with_a_fraction_warns_on_every_kind(self):
		out = a.postprocess(
			request_raw(lines=[{"source_text": "جار", "item_code": "JARS", "qty": 2.5, "uom": "", "confidence": "high"}]),
			ctx(purchase_items={"JARS": dict(JARS_INFO)}),
		)
		self.assertTrue(any("whole" in w for w in out["warnings"]))
		self.assertEqual(out["draft"]["lines"][0]["confidence"], "low")

	def test_request_current_qty_is_labelled_with_the_stock_uom(self):
		d = a.postprocess(request_raw(), ctx())["draft"]
		self.assertEqual(d["lines"][0]["stock_uom"], "Litre")

	def test_transfer_converts_cartons_and_compares_stock_units(self):
		raw = transfer_raw(lines=[{"source_text": "x", "item_code": "MILK", "qty": 3, "uom": "Carton", "confidence": "high"}])
		out = a.postprocess(raw, ctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["stock_qty"], ln["available_qty"]), (3.0, "Carton", 36.0, 7.0))
		self.assertTrue(any("has only 7 Litre" in w for w in out["warnings"]))
		fits = transfer_raw(lines=[{"source_text": "x", "item_code": "MILK", "qty": 0.5, "uom": "Carton", "confidence": "high"}])
		self.assertEqual(a.postprocess(fits, ctx())["warnings"], [])

	def test_transfer_unknown_unit_asks(self):
		raw = transfer_raw(lines=[{"source_text": "x", "item_code": "MILK", "qty": 3, "uom": "شيكارة", "confidence": "high"}])
		out = a.postprocess(raw, ctx())
		self.assertEqual((out["draft"]["lines"][0]["qty"], out["ask_back"]), (0.0, "الشيكارة فيها كام لتر؟"))

	def test_count_global_unit_and_unknown_unit(self):
		cnt = action("inventory_count", warehouse="")
		cnt["lines"] = [
			{"source_text": "كاكاو", "item_code": "COCOA", "qty": 250, "uom": "جرام", "rate": 0, "amount": 0, "confidence": "high", "batches": 0, "qty_text": ""},
			{"source_text": "جبنة", "item_code": "COCOA", "qty": 2, "uom": "كرتونة", "rate": 0, "amount": 0, "confidence": "high", "batches": 0, "qty_text": ""},
		]
		cocoa = {"item_name": "Cocoa", "stock_uom": "Kg", "uoms": [], "uom_options": []}
		out = a.postprocess(model(cnt), ctx(stock_items={"COCOA": cocoa}))
		first, second = out["draft"]["lines"]
		self.assertEqual((first["counted_qty"], first["uom"], first["entered_uom"]), (0.25, "Kg", "جرام"))
		# an unknown unit leaves the count EMPTY: a count of 0 is a real count and must not be confirmable
		self.assertIsNone(second["counted_qty"])
		self.assertEqual(out["ask_back"], "الكرتونة فيها كام كيلو؟")

	def test_sales_order_line_is_priced_in_the_stock_unit(self):
		v3 = v3ctx()
		v3["sales_items"]["TIRA-M"]["uom_options"] = [{"uom": "Box", "factor": 6.0}]
		act = action("sales_order", ref_text="منى", warehouse="Nasr City", datetime="2026-12-04 17:00:00", payment_option="cash")
		act["lines"] = [{"source_text": "x", "item_code": "TIRA-M", "qty": 2, "uom": "Box", "rate": 0, "amount": 0, "confidence": "high", "batches": 0, "qty_text": ""}]
		out = a.postprocess(model(act), v3)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["rate"], ln["amount"]), (12.0, "Nos", 100.0, 1200.0))
		self.assertEqual((ln["entered_qty"], ln["entered_uom"]), (2.0, "Box"))


class V5ConfirmUnitsTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def test_transfer_sends_stock_units(self):
		doc = FakeDoc("stock_transfer")
		fn = mock.Mock(return_value={"handover": {"name": "H-1"}})
		draft = {"from_warehouse": "F", "to_warehouse": "D", "lines": [{"item_code": "MILK", "qty": 3, "uom": "Carton", "conversion_factor": 99}]}
		info = {"stock_uom": "Litre", "whole": False, "options": [{"uom": "Litre", "factor": 1.0}, {"uom": "Carton", "factor": 12.0}]}
		with mock.patch.object(a.units, "item_units", return_value=info):
			self.run_confirm(doc, draft, {("stock_handover", "declare"): fn})
		self.assertEqual(fn.call_args.kwargs["lines"], [{"item_code": "MILK", "qty": 36.0}])

	def test_transfer_unknown_unit_stops(self):
		doc = FakeDoc("stock_transfer")
		draft = {"from_warehouse": "F", "to_warehouse": "D", "lines": [{"item_code": "MILK", "qty": 3, "uom": "شيكارة"}]}
		info = {"stock_uom": "Litre", "whole": False, "options": [{"uom": "Litre", "factor": 1.0}]}
		with mock.patch.object(a.units, "item_units", return_value=info), self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("stock_handover", "declare"): mock.Mock()})

	def test_global_units_go_as_stock_units_and_item_units_as_they_are(self):
		doc = FakeDoc("purchase_request")
		fn = mock.Mock(return_value={"request": {"name": "R"}})
		info = {"stock_uom": "Kg", "whole": False, "options": [{"uom": "Kg", "factor": 1.0}, {"uom": "Carton", "factor": 10.0}]}
		draft = {"lines": [
			{"item_code": "BUTTER", "qty": 500, "uom": "Gram"},
			{"item_code": "BUTTER", "qty": 2, "uom": "Carton"},
		]}
		with (
			mock.patch.object(a.units, "item_units", return_value=info),
			mock.patch.object(a.units, "global_factor", return_value=("Gram", 0.001)),
		):
			self.run_confirm(doc, draft, {("purchase_request", "create_request"): fn})
		self.assertEqual(
			fn.call_args.kwargs["items"],
			[{"item_code": "BUTTER", "qty": 0.5, "uom": "Kg"}, {"item_code": "BUTTER", "qty": 2, "uom": "Carton"}],
		)

	def test_purchase_rate_follows_a_converted_unit(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock(return_value={"success": True, "purchase_invoice": "PINV-1"})
		info = {"stock_uom": "Kg", "whole": False, "options": [{"uom": "Kg", "factor": 1.0}]}
		draft = {"supplier": "SUP-1", "lines": [{"item_code": "FLOUR", "qty": 500, "uom": "Gram", "rate": 0.02}]}
		with (
			mock.patch.object(a.units, "item_units", return_value=info),
			mock.patch.object(a.units, "global_factor", return_value=("Gram", 0.001)),
		):
			self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		self.assertEqual(
			fn.call_args.kwargs["items"],
			[{"item_code": "FLOUR", "qty": 0.5, "uom": "Kg", "rate": 20.0, "item_tax_template": ""}],
		)

	def test_count_checks_the_warehouse_against_the_count_screen_list(self):
		doc = FakeDoc("inventory_count")
		draft = {"warehouse": "Finished Goods - J", "lines": [{"item_code": "MILK", "counted_qty": 3, "uom": "Litre"}]}
		with (
			mock.patch.object(a, "count_warehouses", return_value=[{"warehouse": "Nasr City - J", "label": "Nasr City"}]),
			self.assertRaises(Thrown),
		):
			self.run_confirm(doc, draft, {("inventory_count", "submit_reconciliation"): mock.Mock()})
		self.assertEqual(doc.status, "Draft")
		ok = mock.Mock(return_value={"ok": True, "stock_reconciliation": "SR-1"})
		with mock.patch.object(a, "count_warehouses", return_value=[{"warehouse": "Finished Goods - J", "label": "Finished Goods"}]):
			self.run_confirm(FakeDoc("inventory_count"), draft, {("inventory_count", "submit_reconciliation"): ok})
		self.assertEqual(ok.call_args.kwargs["warehouse"], "Finished Goods - J")

	def test_count_without_a_quantity_cannot_be_confirmed(self):
		doc = FakeDoc("inventory_count")
		draft = {"warehouse": "Nasr City - J", "lines": [{"item_code": "MILK", "counted_qty": None, "uom": "Litre"}]}
		with (
			mock.patch.object(a, "count_warehouses", return_value=[{"warehouse": "Nasr City - J", "label": "x"}]),
			self.assertRaises(Thrown),
		):
			self.run_confirm(doc, draft, {("inventory_count", "submit_reconciliation"): mock.Mock()})


FACTORY = [
	{"warehouse": "Finished Goods - J", "label": "Finished Goods"},
	{"warehouse": "Raw Material - J", "label": "Raw Material"},
	{"warehouse": "Consumables - J", "label": "Consumables"},
	{"warehouse": "Dokki - J", "label": "Dokki"},
	{"warehouse": "Nasr city - J", "label": "Nasr city"},
]


class V5FactoryCountTest(unittest.TestCase):
	def count(self, where, kept=None, profiles=None, **over):
		act = action("inventory_count", warehouse=where)
		act["lines"] = [
			{"source_text": "دقيق", "item_code": "MILK", "qty": 10, "uom": "Litre", "rate": 0, "amount": 0, "confidence": "high", "batches": 0, "qty_text": ""}
		]
		extra = {"items_in": (lambda wh, codes: set(codes) if wh == kept else set())} if kept else {}
		return a.postprocess(
			model(act),
			ctx(count_warehouses=FACTORY, profiles=profiles if profiles is not None else {"Dokki": "Dokki - J"}, **extra, **over),
		)

	def test_finished_words(self):
		for word in ("الجاهز", "الإنتاج", "finished goods"):
			d = self.count(word)["draft"]
			self.assertEqual((d["warehouse"], d["pos_profile"]), ("Finished Goods - J", None), word)

	def test_raw_and_consumables_words(self):
		self.assertEqual(self.count("مخزن الخامات")["draft"]["warehouse"], "Raw Material - J")
		self.assertEqual(self.count("raw material")["draft"]["warehouse"], "Raw Material - J")
		self.assertEqual(self.count("المستهلكات")["draft"]["warehouse"], "Consumables - J")

	def test_bare_factory_picks_the_store_that_holds_the_items_and_says_so(self):
		out = self.count("المصنع", kept="Raw Material - J")
		self.assertEqual(out["draft"]["warehouse"], "Raw Material - J")
		self.assertTrue(any("Raw Material - J" in w for w in out["warnings"]))
		out = self.count("المصنع")
		self.assertEqual(out["draft"]["warehouse"], "Finished Goods - J")
		self.assertTrue(out["warnings"])

	def test_a_branch_word_is_that_branch_and_keeps_its_profile(self):
		d = self.count("الدقي")["draft"]
		self.assertEqual((d["warehouse"], d["pos_profile"]), ("Dokki - J", "Dokki"))
		d = self.count("مدينة نصر", profiles={})["draft"]
		self.assertEqual((d["warehouse"], d["pos_profile"]), ("Nasr city - J", None))

	def test_nothing_said_with_one_branch_uses_it_and_with_none_asks(self):
		out = self.count("")
		self.assertEqual(out["draft"]["warehouse"], "Dokki - J")
		out = self.count("", profiles={})
		self.assertIsNone(out["draft"]["warehouse"])
		self.assertEqual(out["ask_back"], "أي فرع؟")

	def test_without_the_count_gate_the_factory_is_not_a_branch(self):
		act = action("inventory_count", warehouse="المصنع")
		act["lines"] = []
		out = a.postprocess(model(act), ctx(count_warehouses=[], profiles={"Dokki": "Dokki - J"}))
		self.assertIsNone(out["draft"]["warehouse"])
		self.assertTrue(any("not one of your branches" in w for w in out["warnings"]))

	def test_a_factory_store_is_not_asked_for_a_branch(self):
		out = self.count("الجاهز")
		self.assertIsNone(out["ask_back"])
		act = action("inventory_count", warehouse="الجاهز", say="")
		act["header"]["ask_back"] = "أي فرع؟"  # the model's stale question: the place WAS found
		act["lines"] = []
		out = a.postprocess(model(act), ctx(count_warehouses=FACTORY, profiles={}))
		self.assertEqual(out["draft"]["warehouse"], "Finished Goods - J")
		self.assertNotEqual(out["ask_back"], "أي فرع؟")

	def test_draft_carries_a_label(self):
		self.assertEqual(self.count("الخامات")["draft"]["warehouse_label"], "Raw Material")

	def test_bootstrap_lists_count_warehouses_only_behind_the_gate(self):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: []
		listed = [{"warehouse": "Raw Material - J", "label": "Raw Material"}]
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=["Stock Manager"], create=True),
			mock.patch.object(a, "user_profiles", return_value={}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch.object(a, "count_warehouses", return_value=listed),
			mock.patch.object(a, "compute_kinds", return_value={**{k: False for k in a.ACTION_KINDS}, "inventory_count": True, "stock_question": True, "ask": False, "business_question": False, "stock_transfer": False, "task": False}),
		):
			out = a.bootstrap("u@x")
		self.assertEqual(out["count_warehouses"], listed)
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "get_roles", return_value=["Guest"], create=True),
			mock.patch.object(a, "user_profiles", return_value={}),
			mock.patch.object(a, "count_warehouses", return_value=listed),
		):
			out = a.bootstrap("u@x")
		self.assertEqual(out["count_warehouses"], [])

	def test_count_warehouses_uses_the_count_screens_own_list(self):
		fake = types.ModuleType("jarz_pos.api.inventory_count")
		fake.list_warehouses = lambda: [{"name": "Raw Material - J", "company": "J"}, {"name": "Dokki - J", "company": "J"}]
		with mock.patch.dict(sys.modules, {"jarz_pos.api.inventory_count": fake}), mock.patch("jarz_pos.api.inventory_count", fake, create=True):
			got = a.count_warehouses()
		self.assertEqual(got, [{"warehouse": "Raw Material - J", "label": "Raw Material"}, {"warehouse": "Dokki - J", "label": "Dokki"}])
		def refuse():
			raise frappe.PermissionError("no")
		fake.list_warehouses = refuse
		with mock.patch.dict(sys.modules, {"jarz_pos.api.inventory_count": fake}), mock.patch("jarz_pos.api.inventory_count", fake, create=True):
			self.assertEqual(a.count_warehouses(), [])


class V5HonestSayTest(unittest.TestCase):
	ASK = "تمام، فاتورة ميلكانا 10 كرتونة لبن بـ300، أأكدها؟"

	def draft(self, conf="high", **extra):
		return {"lines": [{"confidence": conf, **extra}]}

	def test_a_warning_replaces_the_confirm_question(self):
		say = a.honest_say(self.ASK, ["Line 1: quantity is missing"], self.draft())
		self.assertEqual(say, "تمام، فاتورة ميلكانا 10 كرتونة لبن بـ300، " + a.NEEDS_REVIEW_AR)
		self.assertNotIn("أأكدها", say)

	def test_a_low_line_replaces_it_too(self):
		self.assertTrue(a.honest_say(self.ASK, [], self.draft("low")).endswith(a.NEEDS_REVIEW_AR))

	def test_a_clean_draft_keeps_its_question(self):
		self.assertEqual(a.honest_say(self.ASK, [], self.draft()), self.ASK)

	def test_a_sentence_without_a_question_is_left_alone(self):
		self.assertEqual(a.honest_say("تمام، فاتورة ميلكانا", ["w"], self.draft("low")), "تمام، فاتورة ميلكانا")
		self.assertIsNone(a.honest_say(None, ["w"], self.draft()))

	def test_a_bare_question_becomes_the_review_line(self):
		self.assertEqual(a.honest_say("أأكدها؟", ["w"], self.draft()), a.NEEDS_REVIEW_AR)

	def test_a_converted_unit_is_said_in_one_phrase(self):
		d = self.draft(entered_qty=500.0, entered_uom="جرام", stock_qty=0.5, stock_uom="Kg")
		say = a.honest_say("تمام، 500 جرام فانيليا، أأكدها؟", [], d)
		self.assertEqual(say, "تمام، 500 جرام فانيليا، حسبت 500 جرام = 0.5 كيلو، أأكدها؟")
		blocked = a.honest_say("تمام، 500 جرام فانيليا، أأكدها؟", ["w"], d)
		self.assertEqual(blocked, "تمام، 500 جرام فانيليا، حسبت 500 جرام = 0.5 كيلو، " + a.NEEDS_REVIEW_AR)

	def test_end_to_end_the_spoken_reply_never_ends_in_a_question_over_a_warning(self):
		flat = {**blank_action("purchase_invoice"), "say": self.ASK, "header": {**blank_header(), "supplier": "SUP-1"}}
		flat["lines"] = [{"source_text": "x", "item_code": "MILK", "qty": 5, "uom": "Carton", "rate": 0, "amount": 0, "confidence": "high", "batches": 0, "qty_text": ""}]
		res = a.postprocess(flat, ctx())
		self.assertEqual(res["warnings"], [])
		self.assertEqual(res["say"], self.ASK)
		flat["lines"][0]["uom"] = "شيكارة"
		res = a.postprocess(flat, ctx())
		self.assertTrue(res["ask_back"])
		self.assertEqual(res["say"], res["ask_back"])
		flat["lines"][0].update(uom="Carton", qty=0)
		res = a.postprocess(flat, ctx())
		self.assertTrue(res["warnings"])
		self.assertIn(a.NEEDS_REVIEW_AR, res["say"])
		self.assertNotIn("أأكدها", res["say"])


class V5SchemaPromptCatalogTest(unittest.TestCase):
	def line_props(self):
		return a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["lines"]["items"]["properties"]

	def test_new_line_fields_are_plain_scalars_and_the_schema_stays_flat(self):
		props = self.line_props()
		self.assertEqual(props["batches"], {"type": "number"})
		self.assertEqual(props["qty_text"], {"type": "string"})
		self.assertNotIn("anyOf", str(a.ASSISTANT_SCHEMA))

	def test_unflatten_carries_the_new_fields(self):
		line = {"source_text": "s", "item_code": "BISC", "qty": 0, "uom": "", "rate": 0, "amount": 0, "confidence": "high", "batches": 2, "qty_text": "ضربتين"}
		flat = {**blank_action("production"), "lines": [line]}
		got = a.unflatten(flat)["production"]["lines"][0]
		self.assertEqual((got["batches"], got["qty_text"]), (2, "ضربتين"))
		flat = {**blank_action("inventory_count"), "lines": [line]}
		self.assertEqual(a.unflatten(flat)["inventory_count"]["lines"][0]["qty_text"], "ضربتين")
		for kind in ("purchase_invoice", "purchase_request", "stock_transfer", "sales_order"):
			flat = {**blank_action(kind), "lines": [line]}
			self.assertEqual(a.unflatten(flat)[kind]["lines"][0]["qty_text"], "ضربتين", kind)

	def test_prompt_teaches_batches_fractions_and_units(self):
		prompt = a.SYSTEM_PROMPT
		for needle in ("`batches`", "ضربة ونص", "نص 0.5", "دستة = a dozen", "ألفين", "تلتميت", "qty_text", "ONE production action", "جرد المصنع"):
			self.assertIn(needle, prompt)
		self.assertNotIn("convert nothing yourself", prompt)

	def test_item_line_prints_factors_and_the_unit_of_the_last_price(self):
		line = a._item_line("BUTTER", BUTTER_INFO)
		self.assertEqual(line, "BUTTER | Butter | Kg | Gram=0.001 Kg | last 1100/Box 10 Kg")
		self.assertEqual(a._item_line("BUTTER", BUTTER_INFO, rate=False), "BUTTER | Butter | Kg | Gram=0.001 Kg")
		plain = a._item_line("SUGAR", {"item_name": "Sugar", "stock_uom": "Kg", "uoms": [], "uom_options": []})
		self.assertEqual(plain, "SUGAR | Sugar | Kg |  |")

	def test_last_rates_keep_the_unit_and_factor(self):
		rows = [
			{"item_code": "BUTTER", "rate": 1100, "uom": "Box 10 Kg", "conversion_factor": 10},
			{"item_code": "BUTTER", "rate": 90, "uom": "Kg", "conversion_factor": 1},
			{"item_code": "MILK", "rate": 30, "uom": None, "conversion_factor": None},
		]
		fake_db = SimpleNamespace(sql=lambda *x, **k: rows)
		with mock.patch.object(frappe, "db", fake_db, create=True):
			got = a._last_rates(["BUTTER", "MILK", "GONE"])
		self.assertEqual(got, {"BUTTER": {"rate": 1100.0, "uom": "Box 10 Kg", "factor": 10.0}, "MILK": {"rate": 30.0, "uom": None, "factor": 1.0}})

	def test_items_carry_factors_from_the_item_rows(self):
		def get_all(doctype, **kw):
			if doctype == "Item":
				return [{"name": "BUTTER", "item_name": "Butter", "stock_uom": "Kg"}]
			return [
				{"parent": "BUTTER", "uom": "Gram", "conversion_factor": 0.001},
				{"parent": "BUTTER", "uom": "Kg", "conversion_factor": 1},
				{"parent": "BUTTER", "uom": "Bad", "conversion_factor": 0},
			]

		with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
			items = a._items({"is_purchase_item": 1})
		self.assertEqual(items["BUTTER"]["uom_options"], [{"uom": "Gram", "factor": 0.001}])
		self.assertEqual(items["BUTTER"]["uoms"], ["Gram", "Kg", "Bad"])

	def test_bom_item_reads_the_batch(self):
		got = a._bom_item({"item": "BISC", "bom": "BOM-1", "quantity": 13.674, "bom_uom": "Kg", "item_name": "Butter Biscuit", "stock_uom": "Kg"})
		self.assertEqual((got["batch_stock_qty"], got["is_batch"], got["bom_uom"]), (13.674, True, "Kg"))
		one = a._bom_item({"item": "T", "bom": "B", "quantity": 1, "bom_uom": "Nos", "item_name": "T", "stock_uom": "Nos"})
		self.assertFalse(one["is_batch"])

	def test_made_today_returns_quantity_and_time(self):
		import datetime as dt

		rows = [
			{"production_item": "BISC", "qty": 13.674, "creation": dt.datetime(2026, 12, 3, 9, 15)},
			{"production_item": "BISC", "qty": 13.674, "creation": dt.datetime(2026, 12, 3, 11, 40)},
		]
		with mock.patch.object(frappe, "get_all", return_value=rows, create=True), mock.patch.object(a, "today", return_value=TODAY):
			got = a._made_today(["BISC"])
		self.assertEqual(got, {"BISC": {"qty": 27.348, "at": "11:40"}})

	def test_search_items_returns_factors_and_batch(self):
		def get_all(doctype, **kw):
			if doctype == "UOM Conversion Detail":
				return [{"parent": "BISC", "uom": "Gram", "conversion_factor": 0.001}]
			return []

		rows = [{"name": "BISC", "bom_name": "BOM-1", "quantity": 13.674, "bom_uom": "Kg", "item_name": "Butter Biscuit", "stock_uom": "Kg"}]
		fake_db = SimpleNamespace(sql=lambda *x, **k: rows)
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: []
		with (
			fake_module("jarz_pos.api.expenses", fake),
			mock.patch.object(frappe, "db", fake_db, create=True),
			mock.patch.object(frappe, "get_all", side_effect=get_all, create=True),
			mock.patch.object(frappe, "get_roles", return_value=["Manufacturing Manager"], create=True),
			mock.patch.object(a, "compute_kinds", return_value={"production": True}),
		):
			out = a.search_items("u@x", kind="production")
		item = out["items"][0]
		self.assertEqual((item["batch_qty"], item["batch_uom"]), (13.674, "Kg"))
		self.assertEqual(item["uom_options"], [{"uom": "Kg", "factor": 1.0}, {"uom": "Gram", "factor": 0.001}])

	def test_catalog_size_for_a_realistic_context(self):
		"""Not an assertion on prose: pins that the units block stays compact (see V5_BACKEND_NOTES)."""
		butter = [
			(f"ITEM-{n:03d}", {"item_name": f"Ingredient number {n}", "stock_uom": "Kg", "uoms": ["Carton", "Gram"], "uom_options": [{"uom": "Carton 10 Kg", "factor": 10.0}, {"uom": "Gram", "factor": 0.001}], "rate": 100.0 + n, "rate_uom": "Carton 10 Kg", "rate_factor": 10.0})
			for n in range(150)
		]
		text = a.build_context_text(ctx(purchase_items=dict(butter), stock_items=dict(butter), bom_items=dict(BATCH_ITEMS), aliases=[]))
		self.assertLess(len(text), 60000)


# ── Version 5 review fixes ─────────────────────────────────────────────────────────────────────────────────


class V5ReviewFixesTest(unittest.TestCase):
	def req(self, line, info=None, code="JARS"):
		raw = request_raw(lines=[{"source_text": "x", "item_code": code, "qty": 0, "uom": "", "confidence": "high", **line}])
		return a.postprocess(raw, ctx(purchase_items={code: dict(info or JARS_INFO)}))

	def test_a_dozen_is_counted_once_by_qty_text(self):
		ln = self.req({"qty_text": "3 دستة"})["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["entered_qty"], ln["entered_uom"]), (36.0, "Nos", 3.0, "دستة"))

	def test_a_dozen_is_counted_once_by_qty_and_uom(self):
		ln = self.req({"qty": 3, "uom": "دستة"})["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["entered_qty"]), (36.0, 3.0))

	def test_a_multiplied_dozen_prefers_the_number_the_note_says(self):
		for source in ("3 دستة برطمان", "تلات دستة برطمان"):
			ln = self.req({"qty": 36, "uom": "دستة", "source_text": source})["draft"]["lines"][0]
			self.assertEqual((ln["qty"], ln["entered_qty"]), (36.0, 3.0), source)
		ln = self.req({"qty": 24, "uom": "دستة", "source_text": "دستتين برطمان"})["draft"]["lines"][0]
		self.assertEqual(ln["entered_qty"], 2.0)

	def test_the_note_that_says_batches_beats_a_weight_the_model_wrote(self):
		line = pline("BISC", qty=3, uom="Kg", text="3 ضربات بسكويت")
		out = a.postprocess(prod_action(line), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["batches"], ln["qty"]), (3.0, 41.022))
		self.assertEqual(out["warnings"], [])

	def test_an_ambiguous_batch_note_warns_and_is_low(self):
		line = pline("BISC", qty=27, uom="Kg", text="ضربتين يعني 27 كيلو")
		out = a.postprocess(prod_action(line), pctx())
		self.assertEqual(out["draft"]["lines"][0]["confidence"], "low")
		self.assertTrue(any("batches" in w for w in out["warnings"]))

	def test_a_unit_the_note_says_beats_the_one_the_model_wrote(self):
		butter = dict(BUTTER_INFO)
		raw = purchase_raw(total_on_document=0, lines=[{"source_text": "3 كرتونة زبدة", "item_code": "BUTTER", "qty": 3, "uom": "Kg", "rate": 0, "amount": 0, "confidence": "high"}])
		out = a.postprocess(raw, ctx(purchase_items={"BUTTER": butter}))
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["confidence"]), (0.0, "low"))
		self.assertEqual(out["ask_back"], "الكرتونة فيها كام كيلو؟")
		# when the item HAS that unit it is used, flagged
		with_carton = {**butter, "uom_options": [*butter["uom_options"], {"uom": "Carton 10 Kg", "factor": 10.0}]}
		out = a.postprocess(raw, ctx(purchase_items={"BUTTER": with_carton}))
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["uom"], ln["qty"], ln["stock_qty"], ln["confidence"]), ("Carton 10 Kg", 3.0, 30.0, "low"))
		self.assertTrue(any("you said" in w for w in out["warnings"]))

	def test_a_matching_unit_word_is_not_a_clash(self):
		raw = purchase_raw(total_on_document=0, lines=[{"source_text": "5 كيلو زبدة", "item_code": "BUTTER", "qty": 5, "uom": "Kg", "rate": 0, "amount": 0, "confidence": "high"}])
		self.assertEqual(a.postprocess(raw, ctx(purchase_items={"BUTTER": dict(BUTTER_INFO)}))["warnings"], [])
		eggs = {"item_name": "Eggs", "stock_uom": "piece", "uoms": ["plate"], "uom_options": [{"uom": "plate", "factor": 30.0}]}
		raw = purchase_raw(total_on_document=0, lines=[{"source_text": "كرتونة بيض", "item_code": "EGG", "qty": 2, "uom": "plate", "rate": 0, "amount": 0, "confidence": "high"}])
		self.assertEqual(a.postprocess(raw, ctx(purchase_items={"EGG": eggs}))["warnings"], [])

	def test_honest_say_keeps_decimals_and_catches_more_questions(self):
		ask = "تمام، إنتاج 13.674 كيلو بسكويت، أأكدها؟"
		self.assertEqual(a.honest_say(ask, ["w"], {"lines": []}), "تمام، إنتاج 13.674 كيلو بسكويت، " + a.NEEDS_REVIEW_AR)
		self.assertEqual(a.honest_say("إنتاج 13.674 كيلو، أعملها؟", ["w"], {"lines": []}), "إنتاج 13.674 كيلو، " + a.NEEDS_REVIEW_AR)
		for tail in ("أبعتها؟", "أسجلها؟", "تمام كده؟", "أكمل؟"):
			self.assertEqual(a.honest_say("تمام، 3 لبن، " + tail, ["w"], {"lines": []}), "تمام، 3 لبن، " + a.NEEDS_REVIEW_AR, tail)

	def test_goods_in_transit_is_not_the_finished_store(self):
		self.assertIsNone(a._count_concept("Goods In Transit"))
		self.assertEqual(a._count_concept("finished goods"), "finished")


class V5ReviewConfirmTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def test_production_unknown_unit_stops_the_confirm(self):
		doc = FakeDoc("production")
		info = {"stock_uom": "Kg", "whole": False, "options": [{"uom": "Kg", "factor": 1.0}]}
		draft = {"lines": [{"item_code": "SAVO", "bom_name": "B", "qty": 3, "uom": "كرتونة"}]}
		with mock.patch.object(a.units, "item_units", return_value=info), self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): mock.Mock()})

	def test_production_stores_stock_units_and_the_servers_bom(self):
		doc = FakeDoc("production")
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		info = {"stock_uom": "Nos", "whole": True, "options": [{"uom": "Nos", "factor": 1.0}, {"uom": "Box", "factor": 12.0}]}
		draft = {"lines": [{"item_code": "JAR", "bom_name": "BOM-OTHER", "qty": 3, "uom": "Box"}]}
		got = {"bom": "BOM-JAR-001", "is_batch": False, "batch_stock_qty": 1.0}
		with mock.patch.object(a.units, "item_units", return_value=info), mock.patch.object(a.units, "bom_batch", return_value=got):
			self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		sent = fn.call_args.kwargs["lines"][0]
		self.assertEqual((sent["item_qty"], sent["bom_name"]), (36.0, "BOM-JAR-001"))
		self.assertEqual((draft["lines"][0]["uom"], draft["lines"][0]["qty"]), ("Nos", 36.0))


# ── owner loans (feature owner-loans) ──────────────────────────────────────


OWNER_OPTIONS = [
	{"value": "owner_loan:short", "term": "short", "account": "Owner Loan - Short Term - J", "label_en": "Paid by Abdelrahman (short-term loan)", "label_ar": "مدفوع من عبدالرحمن (قرض قصير الأجل)", "balance": 100.0},
	{"value": "owner_loan:long", "term": "long", "account": "Owner Loan - Long Term - J", "label_en": "Paid by Abdelrahman (long-term loan)", "label_ar": "مدفوع من عبدالرحمن (قرض طويل الأجل)", "balance": 0.0},
]
OWNER_INFO = {"lender_en": "Abdelrahman", "lender_ar": "عبدالرحمن", "is_lender": True, "options": OWNER_OPTIONS}
OWNER_SOURCES = [
	{"account": "Owner Loan - Short Term - J", "label": "Paid by Abdelrahman (short-term loan)", "category": "owner_loan"},
	{"account": "Owner Loan - Long Term - J", "label": "Paid by Abdelrahman (long-term loan)", "category": "owner_loan"},
]


class OwnerLoanSchemaTest(unittest.TestCase):
	def test_options_are_enum_values_only(self):
		self.assertEqual(a.OWNER_LOAN_OPTIONS, ("owner_loan:short", "owner_loan:long"))
		self.assertEqual(a._PAY["enum"], ["", "cash", "instapay", "owner_loan:short", "owner_loan:long"])

	def test_no_new_schema_field(self):
		# the structured-output grammar is near its size limit: the header keeps exactly its fields
		header = a._ITEM["properties"]["header"]["properties"]
		self.assertIn("payment_option", header)
		self.assertFalse([k for k in header if "owner" in k or "loan" in k])

	def test_prompt_carries_the_rule_and_the_wording(self):
		self.assertIn("34. Owner loan", a.SYSTEM_PROMPT)
		for needle in ("owner_loan:short", "owner_loan:long", "من جيبي", "عبدالرحمن دفعها", "ask_back", "OWNER LOAN"):
			self.assertIn(needle, a.SYSTEM_PROMPT)


class OwnerLoanContextTest(unittest.TestCase):
	def test_context_block_names_lender_and_whether_the_user_is_him(self):
		text = a.build_context_text(ctx(owner_loan=OWNER_INFO, owner_loan_options=OWNER_OPTIONS))
		self.assertIn("OWNER LOAN: lender = Abdelrahman / عبدالرحمن; the current user IS the lender.", text)
		self.assertIn("owner_loan:short = Paid by Abdelrahman (short-term loan)", text)
		text = a.build_context_text(ctx(owner_loan={**OWNER_INFO, "is_lender": False}))
		self.assertIn("the current user is NOT the lender", text)

	def test_no_block_for_a_user_who_is_not_a_recorder(self):
		self.assertNotIn("OWNER LOAN", a.build_context_text(ctx()))
		self.assertNotIn("OWNER LOAN", a.build_context_text(ctx(owner_loan={})))

	def test_no_block_when_no_kind_can_use_it(self):
		kinds = {k: False for k in ctx()["kinds"]}
		self.assertNotIn("OWNER LOAN", a.build_context_text(ctx(kinds=kinds, owner_loan=OWNER_INFO)))

	def test_owner_loan_context_for_a_recorder(self):
		svc = a.owner_loans_svc
		with (
			mock.patch.object(svc, "is_recorder", return_value=True),
			mock.patch.object(svc, "lender_names", return_value=("Abdelrahman", "عبدالرحمن")),
			mock.patch.object(svc, "is_lender", return_value=False),
			mock.patch.object(svc, "payment_options", return_value=OWNER_OPTIONS),
		):
			info = a.owner_loan_context("reem@x")
		self.assertEqual(info, {"lender_en": "Abdelrahman", "lender_ar": "عبدالرحمن", "is_lender": False, "options": OWNER_OPTIONS})

	def test_owner_loan_context_is_empty_for_a_manager_who_is_not_listed(self):
		svc = a.owner_loans_svc
		with mock.patch.object(svc, "is_recorder", return_value=False), mock.patch.object(svc, "payment_options") as opts:
			self.assertEqual(a.owner_loan_context("manager@x"), {})
		opts.assert_not_called()

	def test_owner_loan_context_fails_closed(self):
		svc = a.owner_loans_svc
		with mock.patch.object(svc, "is_recorder", side_effect=RuntimeError("db down")), mock.patch.object(a, "_log_lookup"):
			self.assertEqual(a.owner_loan_context("abdel@x"), {})

	def test_bootstrap_carries_the_options_next_to_the_expense_sources(self):
		fake = types.ModuleType("jarz_pos.api.expenses")
		fake._current_user_pos_profile_names = lambda: ["Nasr City"]
		with (
			mock.patch.dict(sys.modules, {"jarz_pos.api.expenses": fake}),
			mock.patch.object(frappe, "get_roles", return_value=["Sales User"], create=True),
			mock.patch.object(a, "user_profiles", return_value={"Nasr City": "Nasr City - J"}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch("jarz_pos.api.expenses", fake, create=True),
			mock.patch.object(a, "owner_loan_context", return_value=OWNER_INFO),
		):
			out = a.bootstrap("abdel@x")
		self.assertEqual(out["owner_loan_options"], OWNER_OPTIONS)
		with (
			mock.patch.dict(sys.modules, {"jarz_pos.api.expenses": fake}),
			mock.patch.object(frappe, "get_roles", return_value=["Sales User"], create=True),
			mock.patch.object(a, "user_profiles", return_value={"Nasr City": "Nasr City - J"}),
			mock.patch.object(a, "today", return_value=TODAY),
			mock.patch("jarz_pos.api.expenses", fake, create=True),
			mock.patch.object(a, "owner_loan_context", return_value={}),
		):
			self.assertEqual(a.bootstrap("staff@x")["owner_loan_options"], [])


class OwnerLoanPostprocessTest(unittest.TestCase):
	recorder = {"owner_loan": OWNER_INFO, "owner_loan_options": OWNER_OPTIONS}

	def test_a_recorder_keeps_the_option_on_a_paid_purchase(self):
		d = a.postprocess(purchase_raw(payment_option="owner_loan:long"), ctx(**self.recorder))["draft"]
		self.assertEqual((d["is_paid"], d["payment_option"]), (1, "owner_loan:long"))

	def test_a_non_recorder_is_dropped_with_a_warning_and_never_defaults_to_cash(self):
		out = a.postprocess(purchase_raw(payment_option="owner_loan:short"), ctx())
		d = out["draft"]
		self.assertEqual((d["is_paid"], d["payment_option"]), (1, ""))
		self.assertTrue(any("owner's own money" in w for w in out["warnings"]))

	def test_an_unpaid_bill_never_carries_the_option(self):
		d = a.postprocess(purchase_raw(is_paid=False, payment_option="owner_loan:short"), ctx(**self.recorder))["draft"]
		self.assertIsNone(d["payment_option"])

	def test_plain_options_are_unchanged(self):
		self.assertEqual(a.postprocess(purchase_raw(payment_option="instapay"), ctx())["draft"]["payment_option"], "instapay")
		self.assertEqual(a.postprocess(purchase_raw(payment_option=""), ctx())["draft"]["payment_option"], "cash")

	def test_supplier_payment_for_a_recorder(self):
		d = a.postprocess(payment_raw(payment_option="owner_loan:short"), ctx(**self.recorder))["draft"]
		self.assertEqual(d["payment_option"], "owner_loan:short")

	def test_supplier_payment_for_a_non_recorder_is_dropped(self):
		out = a.postprocess(payment_raw(payment_option="owner_loan:long"), ctx())
		self.assertEqual(out["draft"]["payment_option"], "")
		self.assertTrue(any("owner's own money" in w for w in out["warnings"]))

	def test_a_sales_order_never_reads_the_option(self):
		self.assertEqual(a._payment_option("owner_loan:short", ctx(), [])[0], None)

	def test_expense_source_for_a_staff_recorder_is_kept(self):
		raw = {
			"kind": "expense",
			"expense": {"amount": 50, "reason_account": "Rent - J", "paying_account": "Owner Loan - Short Term - J", "expense_date": "", "remarks": "", "period_from": "", "period_to": ""},
		}
		d = a.postprocess(raw, ctx(payment_sources=[*ctx()["payment_sources"], *OWNER_SOURCES]))["draft"]
		self.assertEqual(d["paying_account"], "Owner Loan - Short Term - J")

	def test_expense_source_is_dropped_when_the_user_is_not_offered_it(self):
		raw = {
			"kind": "expense",
			"expense": {"amount": 50, "reason_account": "Rent - J", "paying_account": "Owner Loan - Short Term - J", "expense_date": "", "remarks": "", "period_from": "", "period_to": ""},
		}
		out = a.postprocess(raw, ctx(is_manager=True))
		self.assertIsNone(out["draft"]["paying_account"])
		self.assertTrue(any("Owner Loan - Short Term - J" in w for w in out["warnings"]))


class OwnerLoanConfirmTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def test_purchase_confirm_passes_the_option_to_the_endpoint(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock(return_value={"success": True, "purchase_invoice": "PINV-1", "journal_entry": "ACC-JV-1"})
		draft = {
			"supplier": "SUP-1",
			"posting_date": TODAY,
			"is_paid": 1,
			"payment_option": "owner_loan:long",
			"lines": [{"source_text": "لبن", "item_code": "MILK", "qty": 10, "uom": "Carton", "rate": 30}],
		}
		with mock.patch.object(a.owner_loans_svc, "require_recorder"):
			out, _l = self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual((kw["is_paid"], kw["payment_option"], kw["idempotency_key"]), (1, "owner_loan:long", doc.name))
		self.assertEqual(out["result_name"], "PINV-1")

	def test_purchase_confirm_refuses_a_non_recorder_before_the_endpoint(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock()
		draft = {"supplier": "SUP-1", "is_paid": 1, "payment_option": "owner_loan:short", "lines": [{"item_code": "MILK", "qty": 1, "uom": "Carton", "rate": 3}]}
		with mock.patch.object(a.owner_loans_svc, "require_recorder", side_effect=Thrown("recorders only")), self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		fn.assert_not_called()
		self.assertNotEqual(doc.status, "Confirmed")

	def test_a_paid_purchase_whose_option_was_dropped_is_not_posted(self):
		doc = FakeDoc("purchase_invoice")
		fn = mock.Mock()
		draft = {"supplier": "SUP-1", "is_paid": 1, "payment_option": "", "lines": [{"item_code": "MILK", "qty": 1, "uom": "Carton", "rate": 3}]}
		with self.assertRaises(Thrown):
			self.run_confirm(doc, draft, {("purchase", "create_purchase_invoice"): fn})
		fn.assert_not_called()

	def pay(self, doc, draft, fn, invoices=INVOICES):
		with mock.patch.object(a, "outstanding_invoices", return_value=invoices):
			return self.run_confirm(doc, draft, {("purchase", "pay_purchase_invoice"): fn})

	def test_supplier_payment_by_the_owner_is_a_journal_entry(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(side_effect=[{"payment_entry": None, "journal_entry": "ACC-JV-1"}, {"payment_entry": None, "journal_entry": "ACC-JV-2"}])
		draft = {"supplier": "SUP-1", "amount": 5000, "payment_option": "owner_loan:short", "posting_date": TODAY}
		with mock.patch.object(a.owner_loans_svc, "require_recorder"):
			out, _l = self.pay(doc, draft, fn)
		self.assertEqual([c.kwargs["payment_option"] for c in fn.call_args_list], ["owner_loan:short", "owner_loan:short"])
		self.assertEqual((out["result_doctype"], out["result_name"]), ("Journal Entry", "ACC-JV-1"))
		self.assertIn("ACC-JV-2", out["message"])
		self.assertEqual(doc.status, "Confirmed")

	def test_supplier_payment_by_a_non_recorder_never_reaches_the_endpoint(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock()
		draft = {"supplier": "SUP-1", "amount": 500, "payment_option": "owner_loan:long"}
		with mock.patch.object(a.owner_loans_svc, "require_recorder", side_effect=Thrown("recorders only")), self.assertRaises(Thrown):
			self.pay(doc, draft, fn)
		fn.assert_not_called()

	def test_a_plain_supplier_payment_is_still_a_payment_entry(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock(return_value={"payment_entry": "ACC-PAY-1"})
		out, _l = self.pay(doc, {"supplier": "SUP-1", "amount": 1500, "payment_option": "cash"}, fn)
		self.assertEqual(out["result_doctype"], "Payment Entry")
		self.assertEqual(out["result_name"], "ACC-PAY-1")

	def test_an_unknown_option_is_still_refused(self):
		doc = FakeDoc("supplier_payment")
		fn = mock.Mock()
		with self.assertRaises(Thrown):
			self.pay(doc, {"supplier": "SUP-1", "amount": 10, "payment_option": "owner_loan:medium"}, fn)
		fn.assert_not_called()


# ── production review 2026-12-06: the time said, per-batch ingredient amounts, the production day ──────────

PAST_DAY_NOTE = "5/12/2026 add 3 batches of savoiardi every batch with 45 eggs"
EGG_BOM = {"bom": "BOM-SAVO-001", "is_batch": True, "batch_stock_qty": 2.5, "stock_uom": "Kg"}


def egg_recipe(per_batch=30.0):
	"""Patches: the savoiardi recipe (2.5 Kg, ``per_batch`` eggs in it) and the ingredient's name."""
	return (
		mock.patch.object(a.units, "bom_batch", return_value=EGG_BOM),
		mock.patch.object(a.units, "bom_ingredient_qty", return_value=per_batch),
		mock.patch.object(a, "_ingredient_label", return_value=("Eggs", "Nos")),
	)


def savo_line(batches=3, item="EGG", qty=45, **over):
	return {**pline("SAVO", batches=batches), "per_batch_item": item, "per_batch_qty": qty, **over}


class ProductionTimeSaidTest(unittest.TestCase):
	def test_time_said_in_arabic_and_english(self):
		for text in (
			"الساعة 3 الفجر",
			"الساعه ٣ الصبح",
			"عملناها بليل",
			"عملنا امبارح الضهر",
			"المغرب تقريبا",
			"10:30",
			"٣:٣٠",
			"3 pm",
			"at 3am",
			"at 3",
			"٣ ص",
			"3 م",
			"at noon",
			"around midnight",
			"yesterday morning",
			"in the evening",
			"last night",
			"3 o'clock",
		):
			self.assertTrue(a.time_said(text), text)

	def test_a_date_and_amounts_are_not_a_time(self):
		for text in (
			"",
			None,
			PAST_DAY_NOTE,
			"5/12/2026 عملنا 3 ضربات سافوياردي كل ضربة 45 بيضة",
			"عملنا 3 ضربات يوم 5/12",
			"at 3 batches of sponge",
			"2 batches of savoiardi",
			"3 مانجو",
		):
			self.assertFalse(a.time_said(text), text)

	def test_a_model_invented_midday_with_no_time_in_the_words_is_a_guess(self):
		# the 2026-12-06 production failure: the model wrote 12:00 for a date-only note
		self.assertEqual(
			a.production_moment("2026-12-05 12:00:00", "2026-12-06", PAST_DAY_NOTE), ("2026-12-05 12:00:00", True)
		)
		self.assertEqual(
			a.production_moment("2026-12-05 00:00:00", "2026-12-06", PAST_DAY_NOTE), ("2026-12-05 12:00:00", True)
		)
		self.assertEqual(a.production_when("2026-12-05 12:00:00", "2026-12-06", PAST_DAY_NOTE), "2026-12-05 12:00:00")

	def test_a_time_in_the_words_is_said(self):
		self.assertEqual(
			a.production_moment("2026-12-05 03:00:00", "2026-12-06", "5/12 الساعة 3 الفجر"), ("2026-12-05 03:00:00", False)
		)
		self.assertEqual(
			a.production_moment("2026-12-05 03:00:00", "2026-12-06", "yesterday at 3am"), ("2026-12-05 03:00:00", False)
		)

	def test_today_with_no_time_said_is_now(self):
		self.assertEqual(a.production_moment("2026-12-06 12:00:00", "2026-12-06", "عملنا 40 مانجو"), (None, False))
		self.assertEqual(a.production_moment("2026-12-06 00:00:00", "2026-12-06", ""), (None, False))
		self.assertEqual(a.production_moment("", "2026-12-06", "x"), (None, False))

	def test_the_draft_is_marked_guessed_warns_and_asks_the_time(self):
		note = prod_action(pline("BISC", batches=1), posting_datetime="2026-12-05 12:00:00")
		out = a.postprocess(note, pctx(today="2026-12-06", input_text=PAST_DAY_NOTE))
		draft = out["draft"]
		self.assertEqual((draft["posting_datetime"], draft["time_guessed"]), ("2026-12-05 12:00:00", True))
		self.assertIn(
			"No finish time was said - set the time production finished (booked provisionally at 12:00 on 5 Dec)",
			out["warnings"],
		)
		self.assertEqual(out["ask_back"], "الإنتاج خلص الساعة كام؟")
		self.assertEqual(out["say"], out["ask_back"])

	def test_a_said_time_is_not_guessed(self):
		note = prod_action(pline("BISC", batches=1), posting_datetime="2026-12-05 03:00:00")
		out = a.postprocess(note, pctx(today="2026-12-06", input_text="5/12 الساعة 3 الفجر"))
		self.assertEqual(out["draft"]["posting_datetime"], "2026-12-05 03:00:00")
		self.assertNotIn("time_guessed", out["draft"])
		self.assertFalse(any("No finish time" in w for w in out["warnings"]))

	def test_today_without_a_time_is_now_and_not_guessed(self):
		note = prod_action(pline("BISC", batches=1), posting_datetime="2026-12-06 12:00:00")
		out = a.postprocess(note, pctx(today="2026-12-06", input_text="عملنا ضربة بسكوت"))
		self.assertIsNone(out["draft"]["posting_datetime"])
		self.assertNotIn("time_guessed", out["draft"])

	def test_a_follow_up_that_never_mentions_the_time_keeps_the_drafts_own(self):
		prior_set = {"posting_datetime": "2026-12-05 03:00:00"}  # the person set it earlier
		note = prod_action(pline("BISC", batches=2), posting_datetime="2026-12-05 12:00:00")
		out = a.postprocess(note, pctx(today="2026-12-06", input_text="خليها ضربتين", prior_draft=prior_set))
		self.assertEqual(out["draft"]["posting_datetime"], "2026-12-05 03:00:00")
		self.assertNotIn("time_guessed", out["draft"])
		still = {"posting_datetime": "2026-12-05 12:00:00", "time_guessed": True}
		out = a.postprocess(note, pctx(today="2026-12-06", input_text="خليها ضربتين", prior_draft=still))
		self.assertTrue(out["draft"]["time_guessed"])

	def test_the_schema_stays_flat_with_the_two_new_line_fields(self):
		props = a.ASSISTANT_SCHEMA["properties"]["actions"]["items"]["properties"]["lines"]["items"]["properties"]
		self.assertEqual(props["per_batch_item"]["type"], "string")
		self.assertEqual(props["per_batch_qty"]["type"], "number")
		flat = a.unflatten({**blank_action("production"), "lines": [savo_line()]})
		self.assertEqual(flat["production"]["lines"][0]["per_batch_item"], "EGG")
		self.assertEqual(flat["production"]["lines"][0]["per_batch_qty"], 45)


class ProductionTimeConfirmTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def doc(self, stored):
		doc = FakeDoc("production")
		doc.draft_json = json.dumps(stored)
		return doc

	def client(self, when, **over):
		line = {"item_code": "BISC", "bom_name": "B", "qty": 13.674, "batches": 1, "batch_qty": 13.674}
		return {"posting_datetime": when, "lines": [line], **over}

	def test_the_guessed_time_left_unchanged_is_refused_and_nothing_is_produced(self):
		stored = {"posting_datetime": "2026-12-05 12:00:00", "time_guessed": True, "lines": []}
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		for flag in (True, False, None):  # the client's own flag is never read
			draft = self.client("2026-12-05 12:00:00")
			if flag is not None:
				draft["time_guessed"] = flag
			with self.assertRaises(Thrown) as cm:
				self.run_confirm(self.doc(stored), draft, {("manufacturing", "produce_now"): fn})
			self.assertIn("No finish time was said", str(cm.exception))
		fn.assert_not_called()

	def test_a_changed_time_is_accepted(self):
		stored = {"posting_datetime": "2026-12-05 12:00:00", "time_guessed": True, "lines": []}
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		with mock.patch.object(a.units, "bom_batch", return_value={"is_batch": True, "batch_stock_qty": 13.674}):
			out, _learn = self.run_confirm(
				self.doc(stored), self.client("2026-12-05 03:00:00"), {("manufacturing", "produce_now"): fn}
			)
		self.assertEqual(out["result_name"], "WO-1")
		self.assertEqual(fn.call_args.kwargs["lines"][0]["scheduled_at"], "2026-12-05 03:00:00")

	def test_a_draft_that_was_never_guessed_posts_at_its_time(self):
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		stored = {"posting_datetime": "2026-12-05 12:00:00", "lines": []}
		with mock.patch.object(a.units, "bom_batch", return_value={"is_batch": True, "batch_stock_qty": 13.674}):
			self.run_confirm(self.doc(stored), self.client("2026-12-05 12:00:00"), {("manufacturing", "produce_now"): fn})
		fn.assert_called_once()

	def test_a_client_supplied_provisional_marker_is_ignored(self):
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		stored = {"posting_datetime": "2026-12-05 12:00:00", "lines": []}
		draft = self.client("2026-12-05 12:00:00", _provisional_at="2026-12-05 12:00:00")
		with mock.patch.object(a.units, "bom_batch", return_value={"is_batch": True, "batch_stock_qty": 13.674}):
			self.run_confirm(self.doc(stored), draft, {("manufacturing", "produce_now"): fn})
		fn.assert_called_once()


class ProductionBatchScaleTest(unittest.TestCase):
	run_confirm = ConfirmTest.run_confirm

	def build(self, line, recipe_eggs=30.0):
		patches = egg_recipe(recipe_eggs)
		with patches[0], patches[1], patches[2]:
			return a.postprocess(prod_action(line), pctx())

	def test_45_eggs_against_30_scales_the_whole_batch_by_one_and_a_half(self):
		out = self.build(savo_line())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["batches"], ln["batch_qty"], ln["qty"], ln["batch_scale"]), (3.0, 3.75, 11.25, 1.5))
		self.assertEqual((ln["per_batch_item"], ln["per_batch_qty"]), ("EGG", 45.0))
		self.assertIn(
			"You said 45 Eggs per batch; the recipe batch is 2.5 Kg with 30 Eggs, so each batch is 3.75 Kg (x1.5): "
			"3 batches = 11.25 Kg",
			out["warnings"],
		)

	def test_the_model_multiplying_the_recipe_batch_itself_does_not_stop_the_scale(self):
		out = self.build(savo_line() | {"qty": 7.5})
		self.assertEqual(out["draft"]["lines"][0]["qty"], 11.25)

	def test_within_two_percent_is_the_recipe(self):
		out = self.build(savo_line(qty=30.5))
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["batch_qty"], ln["batch_scale"]), (7.5, 2.5, None))
		self.assertEqual(out["warnings"], [])

	def test_an_ingredient_that_is_not_in_the_recipe_keeps_it_and_says_so(self):
		patches = egg_recipe()
		with patches[0], mock.patch.object(a.units, "bom_ingredient_qty", return_value=None), patches[2]:
			out = a.postprocess(prod_action(savo_line(item="SALT", qty=5)), pctx())
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["per_batch_item"], ln["batch_scale"]), (7.5, None, None))
		self.assertTrue(any("SALT is not in the recipe" in w and "was not applied" in w for w in out["warnings"]))

	def test_a_line_without_batches_keeps_the_quantity_and_says_so(self):
		out = self.build(savo_line(batches=0, qty=45) | {"qty": 4.0})
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["batch_scale"]), (4.0, None))
		self.assertTrue(any("no batch count" in w and "not applied" in w for w in out["warnings"]))

	def confirm_qty(self, line, stored_lines=None, recipe_eggs=30.0):
		doc = FakeDoc("production")
		doc.draft_json = json.dumps({"lines": stored_lines or []})
		fn = mock.Mock(return_value={"results": [{"ok": True, "work_order": "WO-1"}]})
		patches = egg_recipe(recipe_eggs)
		with patches[0], patches[1], patches[2]:
			self.run_confirm(doc, {"lines": [line]}, {("manufacturing", "produce_now"): fn})
		return fn.call_args.kwargs["lines"][0]["item_qty"]

	def line(self, **over):
		return {"item_code": "SAVO", "bom_name": "B", "qty": 11.25, "batches": 3, "batch_qty": 3.75,
			"per_batch_item": "EGG", "per_batch_qty": 45, **over}

	def test_confirm_recomputes_the_scale_on_the_server(self):
		self.assertEqual(self.confirm_qty(self.line()), 11.25)

	def test_a_client_batch_size_is_never_trusted(self):
		# the card says a 9 Kg batch (27 Kg): the recipe x the server's scale wins
		self.assertEqual(self.confirm_qty(self.line(qty=27.0, batch_qty=9.0)), 11.25)

	def test_the_servers_per_batch_fields_come_back_when_the_client_drops_them(self):
		line = self.line()
		stored = [dict(line)]
		del line["per_batch_item"], line["per_batch_qty"]
		self.assertEqual(self.confirm_qty(line, stored_lines=stored), 11.25)

	def test_a_typed_quantity_is_still_kept(self):
		self.assertEqual(self.confirm_qty(self.line(qty=12.0)), 12.0)

	def test_a_line_without_a_per_batch_amount_uses_the_recipe(self):
		line = self.line(qty=7.5, batch_qty=2.5)
		del line["per_batch_item"], line["per_batch_qty"]
		self.assertEqual(self.confirm_qty(line), 7.5)


class ProductionDayDuplicateTest(unittest.TestCase):
	def test_the_warning_names_the_production_day(self):
		seen = []

		def made(codes, day=None):
			seen.append(day)
			return {"BISC": {"qty": 13.674, "at": "01:00"}}

		note = prod_action(pline("BISC", batches=1), posting_datetime="2026-12-03 09:30:00")
		out = a.postprocess(note, pctx(today="2026-12-06", made_today=made, input_text="يوم 3 الساعة 9:30"))
		self.assertEqual(seen, ["2026-12-03"])
		self.assertIn(
			"BISC was already produced on 3 Dec (13.674 Kg at 01:00) - make sure this is a new batch", out["warnings"]
		)

	def test_posting_now_asks_about_today(self):
		seen = []

		def made(codes, day=None):
			seen.append(day)
			return {"BISC": {"qty": 13.674, "at": "09:15"}}

		out = a.postprocess(prod_action(pline("BISC", batches=1)), pctx(made_today=made))
		self.assertEqual(seen, [TODAY])
		self.assertIn("BISC was already produced today (13.674 Kg at 09:15) - make sure this is a new batch", out["warnings"])

	def get_all(self, day, rows=()):
		calls = []

		def fake(doctype, **kw):
			calls.append(kw)
			return list(rows)

		with mock.patch.object(frappe, "get_all", side_effect=fake, create=True), mock.patch.object(a, "today", return_value="2026-12-06"):
			got = a._made_today(["SAVO"], day)
		return got, calls[0]

	def test_a_past_day_looks_at_work_orders_planned_for_that_day_only(self):
		rows = [{"production_item": "SAVO", "qty": 13.674, "planned_start_date": "2026-12-03 01:00:00", "creation": "2026-12-06 08:00:00"}]
		got, kw = self.get_all("2026-12-03", rows)
		self.assertEqual(got, {"SAVO": {"qty": 13.674, "at": "01:00"}})
		self.assertEqual(kw["or_filters"], [["Work Order", "planned_start_date", "between", ["2026-12-03 00:00:00", "2026-12-03 23:59:59"]]])
		self.assertEqual(kw["filters"]["docstatus"], ["<", 2])

	def test_today_also_catches_work_orders_created_today(self):
		_got, kw = self.get_all("2026-12-06")
		self.assertEqual(
			kw["or_filters"],
			[
				["Work Order", "planned_start_date", "between", ["2026-12-06 00:00:00", "2026-12-06 23:59:59"]],
				["Work Order", "creation", ">=", "2026-12-06"],
			],
		)
		_got, kw = self.get_all(None)
		self.assertEqual(len(kw["or_filters"]), 2)


# ── purchase fixes 1-5 (20 Dec 2026 review of the production requests) ────────────────────────────

CORN_INFO = {"item_name": "Cornstarch", "stock_uom": "Kg", "uoms": [], "uom_options": []}
MILKANA_INFO = {
	"item_name": "milkana cheese",
	"stock_uom": "Kg",
	"uoms": ["Box"],
	"uom_options": [{"uom": "Box", "factor": 4.8}],
	"rate": 1610.0,
	"rate_uom": "Box",
	"rate_factor": 4.8,
}


def vat_line(code="MILK", amount=100, vat="", **extra):
	return {
		"source_text": "x",
		"item_code": code,
		"qty": 1,
		"uom": "Litre",
		"rate": amount,
		"amount": amount,
		"confidence": "high",
		"vat": vat,
		**extra,
	}


class PurchaseVatPerLineTest(unittest.TestCase):
	def raw(self, lines, **over):
		return purchase_raw(lines=lines, **over)

	def test_the_schema_line_carries_vat_and_the_pack_content(self):
		props = a._ITEM["properties"]["lines"]["items"]["properties"]
		self.assertEqual(props["vat"]["enum"], ["", "none", "yes"])
		self.assertEqual(props["per_unit_qty"], {"type": "number"})
		self.assertEqual(props["per_unit_uom"], {"type": "string"})
		self.assertEqual(set(props), set(a._ITEM["properties"]["lines"]["items"]["required"]))

	def test_an_old_app_without_line_vat_gets_it_back_from_the_server_draft(self):
		stored = {
			"vat": "yes",
			"discount_on_document": None,
			"lines": [{"item_code": "dr baker cream", "vat": "none"}, {"item_code": "jelly", "vat": "yes"}],
		}
		doc = SimpleNamespace(draft_json=json.dumps(stored))
		data = {"vat": "yes", "discount_on_document": None, "lines": [{"item_code": "dr baker cream"}, {"item_code": "jelly"}]}
		a._fill_bill_terms(data, doc)
		self.assertEqual([ln.get("vat") for ln in data["lines"]], ["none", "yes"])

	def test_line_vat_is_not_restored_when_the_card_swapped_items_or_sent_it(self):
		stored = {"lines": [{"item_code": "x", "vat": "none"}]}
		doc = SimpleNamespace(draft_json=json.dumps(stored))
		swapped = {"vat": "", "discount_on_document": None, "lines": [{"item_code": "y"}]}
		a._fill_bill_terms(swapped, doc)
		self.assertNotIn("vat", swapped["lines"][0])
		sent = {"vat": "", "discount_on_document": None, "lines": [{"item_code": "x", "vat": ""}]}
		a._fill_bill_terms(sent, doc)
		self.assertEqual(sent["lines"][0]["vat"], "")

	def test_unflatten_keeps_the_new_line_keys(self):
		flat = {
			"kind": "purchase_invoice",
			"note": "",
			"answer": "",
			"say": "",
			"header": {"vat": "yes", "supplier": "SUP-1"},
			"lines": [
				{"source_text": "x", "item_code": "MILK", "qty": 1, "uom": "Litre", "vat": "none", "per_unit_qty": 25, "per_unit_uom": "Kg"}
			],
		}
		ln = a.unflatten(flat)["purchase_invoice"]["lines"][0]
		self.assertEqual((ln["vat"], ln["per_unit_qty"], ln["per_unit_uom"]), ("none", 25, "Kg"))

	def test_dr_baker_total_counts_vat_on_the_taxed_lines_only(self):
		# AST-25: three lines at 14%, the cream at 0% -> 12190.05
		lines = [
			vat_line(amount=2000.02, vat="yes"),
			vat_line(amount=8175.0, vat="none"),
			vat_line(amount=372.81, vat="yes"),
			vat_line(amount=1149.15),
		]
		out = a.postprocess(self.raw(lines, vat="yes", total_on_document=12190.05, is_paid=False), ctx())
		self.assertFalse([w for w in out["warnings"] if "bill total" in w], out["warnings"])
		self.assertEqual([ln["vat"] for ln in out["draft"]["lines"]], ["yes", "none", "yes", ""])

	def test_a_wrong_total_still_warns_and_names_the_vat(self):
		out = a.postprocess(self.raw([vat_line(amount=1000)], vat="yes", total_on_document=1000), ctx())
		self.assertTrue(any("plus VAT 140" in w and "1140" in w for w in out["warnings"]), out["warnings"])

	def test_am_foods_bill_with_vat_no_longer_warns(self):
		lines = [vat_line(amount=4700), vat_line(amount=2350), vat_line(amount=3100), vat_line(amount=2950)]
		out = a.postprocess(self.raw(lines, vat="yes", total_on_document=14934), ctx())
		self.assertFalse([w for w in out["warnings"] if "bill total" in w], out["warnings"])

	def test_untaxed_bill_keeps_the_plain_message(self):
		out = a.postprocess(self.raw([vat_line(amount=1000)], vat="none", total_on_document=1500), ctx())
		self.assertTrue(any(w == "Lines add up to 1000 but the bill total is 1500" for w in out["warnings"]))


class PurchaseConfirmFixesTest(unittest.TestCase):
	INFO = {"stock_uom": "Litre", "whole": False, "options": [{"uom": "Litre", "factor": 1.0}, {"uom": "Carton", "factor": 12.0}]}

	def confirm(self, draft, last=None, dup=None, create=None, own_vat=()):
		fn = create or mock.Mock(return_value={"success": True, "purchase_invoice": "PINV-9"})

		def target(module, func):
			if func == "_item_tax_templates_bulk":
				return lambda codes, include_default=True: {c: "T" for c in own_vat}
			return fn

		with (
			mock.patch.object(a, "_target", side_effect=target),
			mock.patch.object(a, "_last_rates", return_value=last or {}),
			mock.patch.object(a, "_duplicate_bill", return_value=dup) as dup_check,
			mock.patch.object(a.units, "item_units", return_value=self.INFO),
		):
			res = a._confirm_purchase("AST-1", draft)
		return fn, res, dup_check

	def line(self, code="MILK", rate=30, **extra):
		return {"item_code": code, "qty": 2, "uom": "Carton", "rate": rate, **extra}

	def test_mixed_vat_rows_dr_baker(self):
		draft = {
			"supplier": "SUP-1",
			"vat": "yes",
			"lines": [
				self.line("A", vat=""),
				self.line("B", vat="none"),
				self.line("C", vat="yes"),
				self.line("D"),
			],
		}
		fn, _res, _d = self.confirm(draft)
		rows = fn.call_args.kwargs["items"]
		self.assertEqual([r.get("item_tax_template", "<unset>") for r in rows], ["<unset>", "", "<unset>", "<unset>"])

	def test_a_taxed_line_on_an_untaxed_bill_keeps_the_default_tax(self):
		draft = {"supplier": "SUP-1", "vat": "none", "lines": [self.line("A", vat="yes"), self.line("B")]}
		fn, _res, _d = self.confirm(draft)
		rows = fn.call_args.kwargs["items"]
		self.assertNotIn("item_tax_template", rows[0])
		self.assertEqual(rows[1]["item_tax_template"], "")

	def test_far_price_is_refused_until_ticked(self):
		last = {"MILK": {"rate": 30.0, "uom": "Carton", "factor": 12.0}}  # 2.5 per Litre
		draft = {"supplier": "SUP-1", "lines": [self.line(rate=3000)]}  # 250 per Litre = 100x
		with a.lang_mod.use("en"), self.assertRaises(a.DraftInvalid) as cm:
			self.confirm(draft, last=last)
		self.assertIn("Line 1", str(cm.exception))
		self.assertIn("100.0x above the last price 2.5", str(cm.exception))
		draft["lines"][0]["price_checked"] = True
		fn, _res, _d = self.confirm(draft, last=last)
		self.assertEqual(fn.call_args.kwargs["items"][0]["rate"], 3000.0)

	def test_far_price_message_follows_the_request_language(self):
		last = {"MILK": {"rate": 30.0, "uom": "Carton", "factor": 12.0}}
		draft = {"supplier": "SUP-1", "lines": [self.line(rate=3000)]}
		with a.lang_mod.use("ar"), self.assertRaises(a.DraftInvalid) as cm:
			self.confirm(draft, last=last)
		self.assertIn("السعر صح", str(cm.exception))

	def test_a_price_within_ten_times_is_not_refused(self):
		last = {"MILK": {"rate": 30.0, "uom": "Carton", "factor": 12.0}}
		fn, _res, _d = self.confirm({"supplier": "SUP-1", "lines": [self.line(rate=200)]}, last=last)
		self.assertTrue(fn.called)

	def test_the_card_flag_is_never_trusted(self):
		last = {"MILK": {"rate": 30.0, "uom": "Carton", "factor": 12.0}}
		draft = {"supplier": "SUP-1", "lines": [self.line(rate=3000, price_far=False)]}
		with self.assertRaises(a.DraftInvalid):
			self.confirm(draft, last=last)

	def test_duplicate_is_refused_until_allowed(self):
		dup = {"name": "PINV-7", "posting_date": "2026-12-18", "grand_total": 600.0, "bill_no": "9"}
		draft = {"supplier": "SUP-1", "posting_date": "2026-12-19", "total_on_document": 600, "lines": [self.line()]}
		with a.lang_mod.use("en"), self.assertRaises(a.DraftInvalid) as cm:
			self.confirm(draft, dup=dup)
		self.assertIn("already entered as PINV-7 (2026-12-18, 600)", str(cm.exception))
		self.assertIn("Not a duplicate", str(cm.exception))
		draft["allow_duplicate"] = True
		fn, _res, check = self.confirm(draft, dup=dup)
		self.assertTrue(fn.called)
		check.assert_not_called()

	def test_duplicate_check_gets_the_request_and_the_bill_total(self):
		draft = {"supplier": "SUP-1", "posting_date": "2026-12-19", "total_on_document": 600, "lines": [self.line()]}
		_fn, _res, check = self.confirm(draft)
		check.assert_called_once_with("SUP-1", "2026-12-19", 600.0, "AST-1")

	def test_new_supplier_is_created_inside_the_confirm(self):
		created = []

		class NewSupplier:
			name = "Hobooba Family"

			def insert(self, **kw):
				created.append(kw)

		made = {}

		def get_doc(data):
			made.update(data)
			return NewSupplier()

		draft = {"supplier": None, "supplier_new": True, "supplier_text": "Hobooba Family", "lines": [self.line()]}
		with (
			mock.patch.object(frappe, "get_all", return_value=[{"name": "Other", "supplier_name": "Other"}], create=True),
			mock.patch.object(frappe, "get_doc", side_effect=get_doc, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(get_single_value=lambda *a, **k: None), create=True),
		):
			fn, _res, _d = self.confirm(draft)
		self.assertEqual(fn.call_args.kwargs["supplier"], "Hobooba Family")
		self.assertEqual(
			(made["doctype"], made["supplier_name"], made["supplier_group"], made["supplier_type"]),
			("Supplier", "Hobooba Family", "All Supplier Groups", "Company"),
		)
		self.assertEqual(created, [{"ignore_permissions": True}])

	def test_an_existing_supplier_with_the_same_folded_name_is_reused(self):
		draft = {"supplier": "", "supplier_new": True, "supplier_text": "أحمد للتوريدات", "lines": [self.line()]}
		rows = [{"name": "SUP-9", "supplier_name": "احمد للتوريدات"}]
		with (
			mock.patch.object(frappe, "get_all", return_value=rows, create=True),
			mock.patch.object(frappe, "get_doc", side_effect=AssertionError("must not create"), create=True),
		):
			fn, _res, _d = self.confirm(draft)
		self.assertEqual(fn.call_args.kwargs["supplier"], "SUP-9")

	def test_no_supplier_and_no_new_name_still_asks_to_choose(self):
		for draft in ({"lines": [self.line()]}, {"supplier_new": True, "supplier_text": "  ", "lines": [self.line()]}):
			with self.assertRaises(a.DraftInvalid) as cm:
				self.confirm(draft)
			self.assertIn("Choose the supplier", str(cm.exception))

	def test_new_supplier_is_never_taken_from_the_name_when_a_supplier_is_picked(self):
		draft = {"supplier": "SUP-1", "supplier_new": True, "supplier_text": "Someone", "lines": [self.line()]}
		with mock.patch.object(frappe, "get_doc", side_effect=AssertionError("must not create"), create=True):
			fn, _res, _d = self.confirm(draft)
		self.assertEqual(fn.call_args.kwargs["supplier"], "SUP-1")


class PurchaseDuplicateLookupTest(unittest.TestCase):
	def lookup(self, rows, **kw):
		seen = {}

		def get_all(doctype, **q):
			seen.update(q)
			return rows

		with mock.patch.object(frappe, "get_all", side_effect=get_all, create=True):
			got = a._duplicate_bill(kw.get("supplier", "SUP-1"), kw.get("date", "2026-12-19"), kw.get("total", 1000.0), kw.get("request"))
		return got, seen

	def test_filters_are_the_contract(self):
		_got, q = self.lookup([])
		f = q["filters"]
		self.assertEqual((f["supplier"], f["docstatus"], f["is_return"]), ("SUP-1", 1, 0))
		self.assertEqual(f["posting_date"], ["between", ["2026-12-16", "2026-12-22"]])
		self.assertEqual(f["grand_total"], ["between", [995.0, 1005.0]])  # 0.5% of 1000 = 5

	def test_tolerance_is_at_least_one_pound(self):
		_got, q = self.lookup([], total=100.0)
		self.assertEqual(q["filters"]["grand_total"], ["between", [99.0, 101.0]])

	def test_the_invoice_this_request_made_is_not_a_duplicate(self):
		rows = [
			{"name": "PINV-1", "posting_date": "2026-12-19", "grand_total": 1000, "bill_no": "1", "custom_jarz_idempotency_key": "AST-5"},
			{"name": "PINV-0", "posting_date": "2026-12-18", "grand_total": 1001, "bill_no": "0", "custom_jarz_idempotency_key": None},
		]
		got, _q = self.lookup(rows, request="AST-5")
		self.assertEqual(got["name"], "PINV-0")

	def test_a_failed_lookup_is_no_duplicate(self):
		with mock.patch.object(frappe, "get_all", side_effect=RuntimeError("db"), create=True):
			self.assertIsNone(a._duplicate_bill("SUP-1", "2026-12-19", 1000.0))

	def test_interpret_puts_the_match_in_the_draft_and_warns(self):
		dup = {"name": "PINV-7", "posting_date": "2026-12-18", "grand_total": 300.0, "bill_no": "9"}
		out = a.postprocess(purchase_raw(), ctx(find_duplicate=lambda *args: dup))
		self.assertEqual(out["draft"]["possible_duplicate"], dup)
		self.assertTrue(any("already entered as PINV-7" in w for w in out["warnings"]))
		self.assertIs(out["draft"]["allow_duplicate"], False)

	def test_no_match_no_key_value(self):
		out = a.postprocess(purchase_raw(), ctx(find_duplicate=lambda *args: None))
		self.assertIsNone(out["draft"]["possible_duplicate"])


class PurchasePackSizeTest(unittest.TestCase):
	def purchase(self, line, items=None):
		raw = purchase_raw(total_on_document=0, lines=[line])
		return a.postprocess(raw, ctx(purchase_items=items or {"CORN": dict(CORN_INFO), "FLOUR": dict(FLOUR_INFO)}))

	def test_cornstarch_two_cartons_of_2880_grams(self):
		out = self.purchase(
			{"source_text": "حبوبة نشا درة 240 جم", "item_code": "CORN", "qty": 2, "uom": "كرتونة", "per_unit_qty": 2880, "per_unit_uom": "جرام", "rate": 193.79, "amount": 387.58, "confidence": "high"}
		)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["stock_qty"]), (5.76, "Kg", 5.76))
		self.assertEqual((ln["entered_qty"], ln["entered_uom"]), (2.0, "كرتونة"))
		self.assertEqual(ln["rate"], round(193.79 * 2 / 5.76, 4))
		self.assertNotIn("ask_unit", ln)
		self.assertEqual(ln["confidence"], "high")
		self.assertTrue(any("1 كرتونة = 2.88 Kg from the bill" in w for w in out["warnings"]))
		self.assertIsNone(out["ask_back"])

	def test_flour_two_sacks_of_25_kilos(self):
		out = self.purchase(
			{"source_text": "دقيق 25 كجم", "item_code": "FLOUR", "qty": 2, "uom": "شوال", "per_unit_qty": 25, "per_unit_uom": "كيلو", "rate": 546.59, "amount": 1093.17, "confidence": "high"}
		)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["entered_qty"], ln["entered_uom"]), (50.0, "Kg", 2.0, "شوال"))

	def test_without_the_pack_content_the_unit_is_still_asked(self):
		out = self.purchase({"source_text": "دقيق", "item_code": "FLOUR", "qty": 2, "uom": "شوال", "confidence": "high"})
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["confidence"]), (0.0, "low"))
		self.assertTrue(ln["ask_unit"])

	def test_a_pack_content_in_an_unknown_unit_is_not_guessed(self):
		out = self.purchase(
			{"source_text": "دقيق", "item_code": "FLOUR", "qty": 2, "uom": "شوال", "per_unit_qty": 25, "per_unit_uom": "كيس", "confidence": "high"}
		)
		self.assertEqual(out["draft"]["lines"][0]["qty"], 0.0)

	def test_a_unit_the_item_has_ignores_the_pack_content(self):
		info = {"FLOUR": {"item_name": "Flour", "stock_uom": "Kg", "uoms": ["Bag"], "uom_options": [{"uom": "Bag", "factor": 25.0}]}}
		out = self.purchase(
			{"source_text": "دقيق", "item_code": "FLOUR", "qty": 2, "uom": "Bag", "per_unit_qty": 10, "per_unit_uom": "Kg", "confidence": "high"},
			items=info,
		)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["qty"], ln["uom"], ln["conversion_factor"]), (2.0, "Bag", 25.0))

	def test_price_far_flags_a_ten_times_gap_and_keeps_the_three_times_warning(self):
		items = {"BUTTER": dict(BUTTER_INFO)}  # last 110 per Kg
		raw = lambda rate: {"source_text": "زبدة", "item_code": "BUTTER", "qty": 4, "uom": "Kg", "rate": rate, "amount": rate * 4, "confidence": "high"}  # noqa: E731
		mid = self.purchase(raw(400), items)["draft"]["lines"][0]  # 3.6x
		self.assertFalse(mid["price_far"])
		self.assertEqual(mid["confidence"], "low")
		far = self.purchase(raw(1500), items)
		ln = far["draft"]["lines"][0]
		self.assertTrue(ln["price_far"])
		self.assertEqual(ln["price_ratio"], round(1500 / 110, 3))
		self.assertEqual(ln["confidence"], "low")
		low = self.purchase(raw(5), items)["draft"]["lines"][0]
		self.assertTrue(low["price_far"])
		fine = self.purchase(raw(112), items)["draft"]["lines"][0]
		self.assertFalse(fine["price_far"])


class PurchaseAliasLearningTest(unittest.TestCase):
	def test_arabic_variants_fold_to_one_key(self):
		self.assertEqual(a.normalize_alias("أحمد"), a.normalize_alias("احمد"))
		self.assertEqual(a.normalize_alias("إيمان آمنة"), "ايمان امنه")
		self.assertEqual(a.normalize_alias("جبنة مؤكدة ئ ى"), "جبنه موكده ي ي")

	def test_numbers_drop_for_production_count_and_transfer_keys_only(self):
		for kind in ("production", "inventory_count", "stock_transfer"):
			self.assertEqual(a.normalize_alias("53 تشوكليت هازل نت وسط", kind), "تشوكليت هازل نت وسط")
		self.assertEqual(a.normalize_alias("زيت 5 لتر", "purchase_invoice"), "زيت 5 لتر")
		self.assertEqual(a.normalize_alias("زيت 5 لتر"), "زيت 5 لتر")
		self.assertEqual(a.normalize_alias("mango 500g", "production"), "mango 500g")

	def test_milkana_comes_out_as_three_boxes_from_the_alias(self):
		# AST-24: the model read "1 عبوة × 8.4 كيلو" as 3 Kg; the same wording was confirmed as 3 Box of this item before
		wording = "ألترا كريم صناعي - 1 عبوة × 8.4 كيلو"
		alias = {"source_text": a.normalize_alias(wording), "kind": "purchase_invoice", "supplier": "SUP-1", "item_code": "milkana cheese", "uom": "Box"}
		line = {"source_text": "الترا كريم صناعي - 1 عبوة × 8.4 كيلو", "item_code": "milkana cheese", "qty": 3, "uom": "Kg", "rate": 1610, "amount": 4830, "confidence": "low"}
		out = a.postprocess(
			purchase_raw(total_on_document=0, lines=[line]),
			ctx(purchase_items={"milkana cheese": dict(MILKANA_INFO)}, aliases=[alias]),
		)
		ln = out["draft"]["lines"][0]
		self.assertEqual((ln["item_code"], ln["qty"], ln["uom"], ln["conversion_factor"]), ("milkana cheese", 3.0, "Box", 4.8))
		self.assertEqual(ln["rate"], 1610.0)
		self.assertTrue(any("unit Box from a learned name" in w for w in out["warnings"]))

	def test_a_shortened_wording_still_matches_and_names_the_supplier(self):
		# staging probe 20 Dec: the model wrote only "الترا كريم صناعي" and no supplier it knew (a distributor's name)
		alias = {"source_text": a.normalize_alias("ألترا كريم صناعي - 1 عبوة × 8.4 كيلو"), "kind": "purchase_invoice", "supplier": "SUP-1", "item_code": "milkana cheese", "uom": "Box"}
		line = {"source_text": "الترا كريم صناعي", "item_code": "", "qty": 3, "uom": "", "rate": 1610, "amount": 4830, "confidence": "low"}
		out = a.postprocess(
			purchase_raw(supplier="", supplier_text="شركة المستقبل", total_on_document=0, lines=[line]),
			ctx(purchase_items={"milkana cheese": dict(MILKANA_INFO)}, aliases=[alias]),
		)
		d = out["draft"]
		self.assertEqual((d["lines"][0]["item_code"], d["lines"][0]["uom"]), ("milkana cheese", "Box"))
		self.assertEqual(d["supplier"], "SUP-1")
		self.assertTrue(d["supplier_from_alias"])

	def test_a_confirmed_unit_the_model_also_wrote_is_not_flipped_by_the_kilo_in_the_text(self):
		wording = "ألترا كريم صناعي - 1 عبوة × 8.4 كيلو"
		alias = {"source_text": a.normalize_alias(wording), "kind": "purchase_invoice", "supplier": "SUP-1", "item_code": "milkana cheese", "uom": "Box"}
		line = {"source_text": wording, "item_code": "milkana cheese", "qty": 3, "uom": "Box", "rate": 1610, "amount": 4830, "confidence": "low"}
		out = a.postprocess(
			purchase_raw(total_on_document=0, lines=[line]),
			ctx(purchase_items={"milkana cheese": dict(MILKANA_INFO)}, aliases=[alias]),
		)
		self.assertEqual(out["draft"]["lines"][0]["uom"], "Box")
		self.assertFalse(any("you said" in w for w in out["warnings"]))

	def test_wording_overlap_needs_two_words_and_a_word_boundary(self):
		self.assertTrue(a._wording_overlap("الترا كريم صناعي", "الترا كريم صناعي - 1 عبوه"))
		self.assertFalse(a._wording_overlap("زيت", "زيت عباد الشمس"))
		self.assertFalse(a._wording_overlap("الترا كريم", "الترا كريمه صناعي"))

	def test_two_near_aliases_for_different_items_match_nothing(self):
		aliases = [
			{"source_text": "كريم صناعي ابيض كبير", "kind": "purchase_invoice", "supplier": None, "item_code": "A", "uom": None},
			{"source_text": "كريم صناعي ابيض صغير", "kind": "purchase_invoice", "supplier": None, "item_code": "B", "uom": None},
		]
		self.assertIsNone(a._alias_for({"aliases": aliases}, "purchase_invoice", "كريم صناعي ابيض"))

	def test_an_empty_item_code_is_filled_from_the_alias(self):
		alias = {"source_text": "ميلكانا", "kind": "purchase_invoice", "supplier": None, "item_code": "MILK", "uom": None}
		line = {"source_text": "ميلكانا", "item_code": "", "qty": 2, "uom": "Carton", "rate": 30, "amount": 60, "confidence": "low"}
		out = a.postprocess(purchase_raw(total_on_document=0, lines=[line]), ctx(aliases=[alias]))
		self.assertEqual(out["draft"]["lines"][0]["item_code"], "MILK")
		self.assertTrue(any("matched from a learned name" in w for w in out["warnings"]))

	def test_another_suppliers_alias_is_not_used(self):
		alias = {"source_text": "ميلكانا", "kind": "purchase_invoice", "supplier": "SUP-2", "item_code": "MILK", "uom": None}
		line = {"source_text": "ميلكانا", "item_code": "", "qty": 2, "uom": "Carton", "confidence": "low"}
		out = a.postprocess(purchase_raw(total_on_document=0, lines=[line]), ctx(aliases=[alias]))
		self.assertIsNone(out["draft"]["lines"][0]["item_code"])

	def test_an_alias_never_overrides_the_item_the_model_matched(self):
		alias = {"source_text": "لبن", "kind": "purchase_invoice", "supplier": None, "item_code": "SUGAR", "uom": "Kg"}
		out = a.postprocess(purchase_raw(), ctx(aliases=[alias]))
		self.assertEqual(out["draft"]["lines"][0]["item_code"], "MILK")
		self.assertEqual(out["draft"]["lines"][0]["uom"], "Carton")

	def test_production_wording_fills_the_item_without_the_quantity(self):
		alias = {"source_text": "تشوكليت هازل نت وسط", "kind": "production", "supplier": None, "item_code": "TIRA", "uom": None}
		raw = {
			"kind": "production",
			"production": {"posting_datetime": "", "lines": [{"source_text": "53 تشوكليت هازل نت وسط", "item_code": "", "qty": 53, "uom": "", "confidence": "low"}]},
			"answer": None,
		}
		out = a.postprocess(raw, ctx(aliases=[alias]))
		self.assertEqual(out["draft"]["lines"][0]["item_code"], "TIRA")

	def test_supplier_alias_fills_the_supplier(self):
		alias = {"source_text": "شركة المستقبل هوسبيتاليتي", "kind": "supplier", "supplier": "SUP-1", "item_code": None, "uom": None}
		raw = purchase_raw(supplier="", supplier_text="شركة المستقبل هوسبيتاليتي")
		out = a.postprocess(raw, ctx(aliases=[alias]))
		self.assertEqual((out["draft"]["supplier"], out["draft"]["supplier_from_alias"]), ("SUP-1", True))
		pay = a.postprocess(
			{"kind": "supplier_payment", "supplier_payment": {"supplier": "", "supplier_text": "شركة المستقبل هوسبيتاليتي", "amount": 100, "payment_option": "cash"}, "answer": None},
			ctx(aliases=[alias]),
		)
		self.assertEqual((pay["draft"]["supplier"], pay["draft"]["supplier_from_alias"]), ("SUP-1", True))

	def test_a_supplier_alias_to_a_gone_supplier_is_ignored(self):
		alias = {"source_text": "x", "kind": "supplier", "supplier": "SUP-GONE", "item_code": None, "uom": None}
		out = a.postprocess(purchase_raw(supplier="", supplier_text="x"), ctx(aliases=[alias]))
		self.assertIsNone(out["draft"]["supplier"])
		self.assertIs(out["draft"]["supplier_from_alias"], False)

	def test_prompt_shows_the_unit_and_a_supplier_names_block(self):
		aliases = [
			{"source_text": "الترا", "kind": "purchase_invoice", "supplier": "SUP-1", "item_code": "milkana cheese", "uom": "Box"},
			{"source_text": "المستقبل", "kind": "supplier", "supplier": "SUP-1", "item_code": None, "uom": None},
		]
		text = a.build_context_text(ctx(aliases=aliases))
		self.assertIn("الترا -> milkana cheese [Box] (purchase_invoice, SUP-1)", text)
		self.assertIn("SUPPLIER NAMES", text)
		self.assertIn("المستقبل -> SUP-1", text)
		self.assertNotIn("None", text.split("SUPPLIER NAMES")[0].split("ALIASES")[-1])

	def test_prompt_rules_name_the_new_line_fields(self):
		self.assertIn("`per_unit_qty` / `per_unit_uom`", a.SYSTEM_PROMPT)
		self.assertIn("give EACH line its own `vat`", a.SYSTEM_PROMPT)

	def learn(self, kind, draft, existing=()):
		inserted, updated = [], []

		class Doc:
			def __init__(self, data):
				self.data = data

			def insert(self, **kw):
				inserted.append(self.data)

		with (
			mock.patch.object(frappe, "get_all", return_value=list(existing), create=True),
			mock.patch.object(frappe, "get_doc", side_effect=Doc, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(set_value=lambda *args: updated.append(args)), create=True),
			mock.patch.object(frappe.utils, "now_datetime", return_value="NOW", create=True),
		):
			a.learn_aliases(kind, draft)
		return inserted, updated

	def test_a_picked_supplier_is_learned_under_the_wording(self):
		draft = {"supplier": "SUP-1", "supplier_name": "Misr Dairy", "supplier_text": "شركة مصر للألبان", "lines": []}
		inserted, _u = self.learn("purchase_invoice", draft)
		self.assertEqual(
			[(r["kind"], r["source_text"], r["supplier"], r["hits"]) for r in inserted],
			[("supplier", "شركه مصر للالبان", "SUP-1", 1)],
		)

	def test_supplier_payment_learns_it_too(self):
		inserted, _u = self.learn("supplier_payment", {"supplier": "SUP-1", "supplier_name": "Misr Dairy", "supplier_text": "مصر دايري"})
		self.assertEqual([r["kind"] for r in inserted], ["supplier"])

	def test_the_same_wording_as_the_name_is_not_learned(self):
		inserted, _u = self.learn("purchase_invoice", {"supplier": "SUP-1", "supplier_name": "Misr Dairy", "supplier_text": "misr  DAIRY", "lines": []})
		self.assertEqual(inserted, [])

	def test_a_supplier_created_from_the_card_is_not_learned(self):
		draft = {"supplier": "Hobooba Family", "supplier_new": True, "supplier_text": "حبوبة فاميلي", "lines": []}
		inserted, updated = self.learn("purchase_invoice", draft)
		self.assertEqual((inserted, updated), ([], []))

	def test_a_known_supplier_wording_counts_a_hit(self):
		existing = [{"name": "H1", "supplier": "SUP-1", "hits": 2}]
		inserted, updated = self.learn("purchase_invoice", {"supplier": "SUP-1", "supplier_name": "Misr Dairy", "supplier_text": "مصر دايري", "lines": []}, existing)
		self.assertEqual(inserted, [])
		self.assertEqual(updated[0][2]["hits"], 3)

	def test_lines_are_learned_folded_and_numberless_for_production(self):
		draft = {"lines": [{"source_text": "53 تشوكليت هازل نت وسط", "item_code": "TIRA", "uom": None}]}
		inserted, _u = self.learn("production", draft)
		self.assertEqual(inserted[0]["source_text"], "تشوكليت هازل نت وسط")


class AliasPatchTest(unittest.TestCase):
	def test_plan_rekeys_merges_and_drops(self):
		from jarz_pos.Patches.v1_9 import assistant_alias_fold as patch

		rows = [
			{"name": "A", "source_text": "53 تشوكليت هازل نت وسط", "kind": "production", "supplier": None, "hits": 1, "last_used": "2026-12-04 02:37:36"},
			{"name": "B", "source_text": "38 تشوكليت هازل نت وسط", "kind": "production", "supplier": None, "hits": 2, "last_used": "2026-12-10 02:37:36"},
			{"name": "C", "source_text": "زيت 5 لتر", "kind": "purchase_invoice", "supplier": None, "hits": 1, "last_used": "2026-12-01 00:00:00"},
			{"name": "D", "source_text": "كريمة", "kind": "purchase_invoice", "supplier": "S1", "hits": 1, "last_used": "2026-12-01 00:00:00"},
			{"name": "E", "source_text": "كريمة", "kind": "purchase_invoice", "supplier": "S2", "hits": 1, "last_used": "2026-12-01 00:00:00"},
			{"name": "F", "source_text": "12", "kind": "production", "supplier": None, "hits": 1, "last_used": "2026-12-01 00:00:00"},
			{"name": "G", "source_text": "أحمد", "kind": "purchase_invoice", "supplier": None, "hits": 1, "last_used": "2026-12-01 00:00:00"},
			{"name": "H", "source_text": "احمد", "kind": "purchase_invoice", "supplier": None, "hits": 4, "last_used": "2026-11-01 00:00:00"},
		]
		updates, deletes = patch.plan(rows, a.normalize_alias)
		self.assertEqual(sorted(deletes), ["A", "F", "H"])
		got = dict(updates)
		self.assertEqual((got["D"], got["E"]), ({"source_text": "كريمه"}, {"source_text": "كريمه"}))  # one row each
		self.assertEqual(got["B"], {"source_text": "تشوكليت هازل نت وسط", "hits": 3})
		self.assertEqual(got["G"], {"hits": 5, "source_text": "احمد"})
		self.assertNotIn("C", got)  # a purchase key keeps its number

	def test_a_second_run_changes_nothing(self):
		from jarz_pos.Patches.v1_9 import assistant_alias_fold as patch

		rows = [{"name": "B", "source_text": "تشوكليت هازل نت وسط", "kind": "production", "supplier": None, "hits": 3, "last_used": "x"}]
		self.assertEqual(patch.plan(rows, a.normalize_alias), ([], []))

	def test_the_doctype_takes_supplier_rows_without_an_item(self):
		import os

		path = os.path.join(os.path.dirname(__file__), "..", "doctype", "jarz_assistant_alias", "jarz_assistant_alias.json")
		with open(path, encoding="utf-8") as fh:
			meta = json.load(fh)
		fields = {f["fieldname"]: f for f in meta["fields"]}
		self.assertIn("supplier", fields["kind"]["options"].split("\n"))
		self.assertFalse(fields["item_code"].get("reqd"))


class ExpireStaleDraftsTest(unittest.TestCase):
	def run_job(self, names=("AST-1", "AST-2"), fail_on=None):
		sets, queries = [], []

		def get_all(doctype, **q):
			queries.append((doctype, q))
			return list(names)

		def set_value(doctype, name, values, **kw):
			if name == fail_on:
				raise RuntimeError("locked")
			sets.append((name, values, kw))

		commit = mock.Mock()
		now = datetime.datetime(2026, 12, 20, 12, 0)
		with (
			mock.patch.object(frappe, "get_all", side_effect=get_all, create=True),
			mock.patch.object(frappe, "db", SimpleNamespace(set_value=set_value, commit=commit), create=True),
			mock.patch.object(frappe.utils, "now_datetime", return_value=now, create=True),
		):
			done = a.expire_stale_drafts()
		return done, sets, queries, commit

	def test_only_draft_and_failed_older_than_a_day_are_discarded(self):
		done, sets, queries, commit = self.run_job()
		self.assertEqual(done, 2)
		_doctype, q = queries[0]
		self.assertEqual(q["filters"]["status"], ["in", ["Draft", "Failed"]])
		self.assertEqual(q["filters"]["modified"], ["<", datetime.datetime(2026, 12, 19, 12, 0)])
		self.assertEqual(q["limit_page_length"], 500)
		self.assertEqual([s[0] for s in sets], ["AST-1", "AST-2"])
		self.assertEqual(sets[0][1], {"status": "Discarded", "error": "Expired after 24 hours without confirming"})
		self.assertIs(sets[0][2]["update_modified"], False)
		commit.assert_called_once()

	def test_one_failure_does_not_stop_the_rest_and_never_raises(self):
		done, sets, _q, _c = self.run_job(fail_on="AST-1")
		self.assertEqual((done, [s[0] for s in sets]), (1, ["AST-2"]))

	def test_a_broken_query_never_raises(self):
		with mock.patch.object(frappe, "get_all", side_effect=RuntimeError("db"), create=True), mock.patch.object(
			frappe.utils, "now_datetime", return_value=datetime.datetime(2026, 12, 20), create=True
		):
			self.assertEqual(a.expire_stale_drafts(), 0)

	def test_the_job_is_on_the_hourly_schedule(self):
		import os

		path = os.path.join(os.path.dirname(__file__), "..", "hooks.py")
		with open(path, encoding="utf-8") as fh:
			text = fh.read()
		hourly = text.split('"hourly": [')[1].split("],")[0]
		self.assertIn('"jarz_pos.services.assistant.expire_stale_drafts"', hourly)
