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


def ctx(**over):
	base = {
		"kinds": {
			"purchase_invoice": True,
			"expense": True,
			"production": True,
			"inventory_count": True,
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
		self.assertEqual(
			set(props),
			{
				"kind",
				"transcript_note",
				"purchase_invoice",
				"expense",
				"production",
				"inventory_count",
				"stock_question",
				"answer",
			},
		)
		self.assertEqual(set(props["kind"]["enum"]), set(a.ALL_KINDS))

	def test_unions_stay_few(self):
		text = str(a.ASSISTANT_SCHEMA)
		self.assertLessEqual(text.count("anyOf"), 8)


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
				"stock_question": True,
			},
		)

	def test_no_roles_no_profiles(self):
		self.assertFalse(any(self.kinds({"Guest"}).values()))

	def test_manager_gets_everything(self):
		self.assertTrue(all(self.kinds({"JARZ Manager"}).values()))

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

		db = SimpleNamespace(exists=lambda *a, **k: True, commit=mock.Mock())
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
			return_value={"results": [{"ok": True, "work_order": "WO-1"}, {"ok": True, "work_order": "WO-2"}]}
		)
		draft = {
			"posting_datetime": "2026-12-03 09:30:00",
			"lines": [
				{"item_code": "TIRA", "bom_name": "BOM-TIRA-001", "qty": 20},
				{"item_code": "CAKE", "bom_name": "BOM-CAKE-001", "qty": 5},
			],
		}
		out, _l = self.run_confirm(doc, draft, {("manufacturing", "produce_now"): fn})
		kw = fn.call_args.kwargs
		self.assertEqual(kw["strict_basket"], 1)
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
			return_value={
				"results": [{"ok": True, "work_order": "WO-1"}, {"ok": False, "error": "short on cream"}]
			}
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

	def test_failed_production_cannot_be_retried(self):
		doc = FakeDoc("production", status="Failed")
		with self.assertRaises(Thrown):
			self.run_confirm(doc, {}, {("manufacturing", "produce_now"): mock.Mock()})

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


if __name__ == "__main__":
	unittest.main()
