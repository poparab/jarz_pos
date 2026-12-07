"""A photographed supplier bill with a special discount and no VAT must book at the bill's total.

Production case: 3 Box x 1,610 = 4,830, "خصم خاص" 90, tax 0.00, net 4,740. The assistant booked 5,506.20:
the discount had no field to travel in, the site-default 14% VAT was added to every line, and the
mismatch with the bill total was only a warning. Three things close that, pinned here:

* the draft carries ``discount_on_document`` and ``vat``; confirm sends ``item_tax_template: ""`` on every
  line when ``vat`` is "none", leaves the key out when "yes", and when VAT is not mentioned sends ``""``
  on every line whose item has no VAT template of its own (never the site default), plus
  ``discount_amount`` and ``expected_total``;
* ``create_purchase_invoice`` takes an optional ``discount_amount`` (on Net Total, before tax) and an
  optional ``expected_total`` that refuses a computed total that cannot be reproduced, before submit;
* a refusal does not burn the idempotency key.

Pure ``unittest`` with mocks - no site.
"""

import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from jarz_pos.tests import test_assistant as ta  # first: installs the frappe stand-in when frappe is absent

from jarz_pos.api import purchase as pu  # isort: skip
from jarz_pos.services import assistant as a  # isort: skip

VAT_RATE = 0.14


class FakePI:
	"""Just enough of a Purchase Invoice: totals are computed on ``insert`` like ERPNext's validate."""

	instances: list["FakePI"] = []

	def __init__(self):
		self.items: list[dict] = []
		self.taxes: list[dict] = []
		self.is_paid = 0
		self.apply_discount_on = "Grand Total"
		self.discount_amount = 0
		self.grand_total = 0
		self.rounded_total = 0
		self.paid_amount = 0
		self.name = "PINV-TEST-1"
		self.status = "Paid"
		self.outstanding_amount = 0
		self.inserted = False
		self.submitted = False
		FakePI.instances.append(self)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def append(self, table, row):
		getattr(self, table).append(SimpleNamespace(**row, get=lambda k, d=None, _r=row: _r.get(k, d)))

	def insert(self, **_kw):
		net = sum(r.qty * r.rate for r in self.items)
		if self.apply_discount_on == "Net Total":
			net -= self.discount_amount
		taxed = [r for r in self.items if r.get("item_tax_template")]
		share = (sum(r.qty * r.rate for r in taxed) / sum(r.qty * r.rate for r in self.items)) if net else 0
		self.grand_total = round(net + net * share * VAT_RATE, 2)
		self.rounded_total = round(self.grand_total)
		if self.is_paid:
			self.paid_amount = self.rounded_total or self.grand_total
		self.inserted = True

	def submit(self):
		self.submitted = True


def _row(code="BOX", qty=3, rate=1610, **extra):
	return {"item_code": code, "qty": qty, "uom": "Box", "rate": rate, **extra}


class _Create(unittest.TestCase):
	"""``create_purchase_invoice`` against a canned site."""

	def setUp(self):
		FakePI.instances = []

	def create(self, items, existing_key_row=None, **kwargs):
		def get_value(doctype, *args, **kw):
			if doctype == "Purchase Invoice":
				return existing_key_row
			return "Nos"

		with (
			patch.object(pu, "_ensure_manager_access"),
			patch.object(pu, "_", side_effect=lambda m, *a, **k: m),  # no site here: nothing to translate from
			patch.object(pu.frappe, "new_doc", side_effect=lambda dt: FakePI(), create=True),
			patch.object(
				pu.frappe, "db", SimpleNamespace(get_value=get_value, exists=lambda *a, **k: False), create=True
			),
			patch.object(pu.frappe, "delete_doc", create=True) as delete_doc,
			patch.object(pu.frappe, "log_error", create=True),
			patch.object(
				pu.frappe, "defaults", SimpleNamespace(get_user_default=lambda *_: "JARZ"), create=True
			),
			patch.object(pu, "_resolve_custody_option", return_value=None),
			patch.object(pu, "apply_stock_posting_datetime"),
			patch.object(pu, "_item_tax_templates_bulk", return_value={"BOX": "Egypt VAT 14% - J"}),
			patch.object(pu, "_validate_item_tax_template"),
			patch.object(pu, "_ensure_item_tax_rows"),
			patch.object(pu, "_validate_bill_no"),
			patch.object(pu, "_line_conversion_factor", return_value=1),
			patch.object(pu, "resolve_purchase_warehouse", return_value="Stores - J"),
			patch.object(pu, "_get_cash_option_account", return_value="Cash - J"),
			patch.object(pu.frappe, "get_cached_doc", create=True),
		):
			self.delete_doc = delete_doc
			return pu.create_purchase_invoice(supplier="SUP-1", items=items, **kwargs)


class TestDiscountOnNetTotal(_Create):
	def test_discount_is_set_on_net_total(self):
		self.create([_row(item_tax_template="")], discount_amount=90)
		pi = FakePI.instances[0]
		self.assertEqual((pi.apply_discount_on, pi.discount_amount), ("Net Total", 90.0))
		self.assertEqual(pi.grand_total, 4740)

	def test_no_discount_leaves_the_invoice_as_before(self):
		self.create([_row(item_tax_template="")])
		pi = FakePI.instances[0]
		self.assertEqual((pi.apply_discount_on, pi.discount_amount), ("Grand Total", 0))
		self.assertEqual(pi.grand_total, 4830)

	def test_paid_invoice_follows_the_discounted_total(self):
		self.create([_row(item_tax_template="")], discount_amount=90, is_paid=1, payment_option="cash")
		pi = FakePI.instances[0]
		self.assertEqual(pi.paid_amount, 4740)

	def test_discount_is_taken_before_vat(self):
		"""Taxed lines: 14% of the discounted net, not of the gross."""
		self.create([_row()], discount_amount=90)  # key absent: site default 14%
		self.assertEqual(FakePI.instances[0].grand_total, round(4740 * 1.14, 2))

	def test_negative_discount_is_refused(self):
		with self.assertRaises(ta.Thrown):
			self.create([_row()], discount_amount=-5)
		self.assertFalse(any(p.inserted for p in FakePI.instances))

	def test_discount_not_below_the_net_total_is_refused(self):
		for bad in (4830, 5000):
			with self.assertRaises(ta.Thrown):
				self.create([_row()], discount_amount=bad)
		self.assertFalse(any(p.inserted for p in FakePI.instances))


class TestExpectedTotal(_Create):
	def test_the_production_bill_reproduces(self):
		"""3 x 1610, discount 90, no VAT, bill total 4740."""
		out = self.create([_row(item_tax_template="")], discount_amount=90, expected_total=4740)
		pi = FakePI.instances[0]
		self.assertTrue(pi.submitted)
		self.assertEqual(out["purchase_invoice"], "PINV-TEST-1")

	def test_the_old_booking_is_refused_before_submit(self):
		"""No discount and the default VAT: 5,506.20 against a bill of 4,740."""
		with self.assertRaises(ta.Thrown) as err:
			self.create([_row()], expected_total=4740)
		pi = FakePI.instances[0]
		self.assertFalse(pi.submitted)
		self.assertIn("5506", str(err.exception))
		self.assertIn("4740", str(err.exception))
		self.delete_doc.assert_called_once()

	def test_small_rounding_gap_is_accepted(self):
		self.create([_row(item_tax_template="")], discount_amount=90, expected_total=4740.6)
		self.assertTrue(FakePI.instances[0].submitted)

	def test_omitted_expected_total_never_checks(self):
		self.create([_row()])  # 5,506.20 book as before
		self.assertTrue(FakePI.instances[0].submitted)

	def test_refusal_does_not_burn_the_idempotency_key(self):
		"""The refused draft is dropped, so the same key books the corrected bill."""
		with self.assertRaises(ta.Thrown):
			self.create([_row()], expected_total=4740, idempotency_key="AST-1")
		self.delete_doc.assert_called_once_with(
			"Purchase Invoice", "PINV-TEST-1", force=1, ignore_permissions=True
		)
		out = self.create(
			[_row(item_tax_template="")], discount_amount=90, expected_total=4740, idempotency_key="AST-1"
		)
		self.assertFalse(out["deduplicated"])
		self.assertEqual(FakePI.instances[-1].custom_jarz_idempotency_key, "AST-1")


class TestAssistantDraft(unittest.TestCase):
	def post(self, **over):
		raw = ta.purchase_raw(
			total_on_document=4740,
			discount_on_document=90,
			vat="none",
			is_paid=False,
			payment_option="",
			lines=[
				{
					"source_text": "Box",
					"item_code": "SUGAR",
					"qty": 3,
					"uom": "",
					"rate": 1610,
					"amount": 4830,
					"confidence": "high",
				}
			],
		)
		raw["purchase_invoice"].update(over)
		warnings: list[str] = []
		return a._purchase(raw["purchase_invoice"], ta.ctx(), warnings), warnings

	def test_draft_carries_discount_and_vat(self):
		draft, warnings = self.post()
		self.assertEqual((draft["discount_on_document"], draft["vat"]), (90.0, "none"))
		self.assertEqual(draft["total_on_document"], 4740)
		self.assertFalse([w for w in warnings if "bill total" in w])

	def test_total_check_subtracts_the_discount(self):
		draft, warnings = self.post(discount_on_document=0)
		self.assertTrue([w for w in warnings if "Lines add up to 4830 but the bill total is 4740" in w])
		self.assertIsNone(draft["discount_on_document"])

	def test_unknown_vat_value_means_not_stated(self):
		draft, _ = self.post(vat="maybe")
		self.assertEqual(draft["vat"], "")

	def test_discount_not_below_the_lines_is_dropped_with_a_warning(self):
		draft, warnings = self.post(discount_on_document=5000)
		self.assertIsNone(draft["discount_on_document"])
		self.assertTrue([w for w in warnings if "discount" in w])

	def test_header_maps_through_unflatten(self):
		raw = {
			"kind": "purchase_invoice",
			"header": {"supplier": "SUP-1", "total_on_document": 4740, "discount_on_document": 90, "vat": "none"},
			"lines": [],
		}
		sec = a.unflatten(raw)["purchase_invoice"]
		self.assertEqual((sec["discount_on_document"], sec["vat"]), (90, "none"))

	def test_schema_and_prompt_know_the_new_fields(self):
		header = a._ITEM["properties"]["header"]["properties"]
		self.assertIn("discount_on_document", header)
		self.assertEqual(header["vat"]["enum"], ["", "none", "yes"])


class TestConfirmPurchase(unittest.TestCase):
	def confirm(self, own_vat=(), **over):
		draft = {
			"supplier": "SUP-1",
			"posting_date": ta.TODAY,
			"is_paid": 0,
			"total_on_document": 4740,
			"discount_on_document": 90,
			"lines": [{"item_code": "BOX", "qty": 3, "uom": "Box", "rate": 1610}],
		}
		draft.update(over)
		fn = mock.Mock(return_value={"success": True, "purchase_invoice": "PINV-1"})
		with mock.patch.object(a, "_target", return_value=fn), mock.patch.object(
			a, "_items_with_own_vat", return_value=set(own_vat)
		):
			a._confirm_purchase("AST-1", draft)
		return fn.call_args.kwargs

	def test_vat_none_sends_an_empty_template_on_every_line(self):
		kw = self.confirm(
			vat="none",
			lines=[
				{"item_code": "BOX", "qty": 3, "uom": "Box", "rate": 1610},
				{"item_code": "SUGAR", "qty": 1, "uom": "Kg", "rate": 10},
			],
		)
		self.assertEqual([r["item_tax_template"] for r in kw["items"]], ["", ""])

	def test_vat_yes_leaves_the_key_out(self):
		kw = self.confirm(vat="yes")
		self.assertNotIn("item_tax_template", kw["items"][0])

	def test_unstated_vat_is_untaxed_not_the_site_default(self):
		# EGS jars 2026-12-07: 504 x 14.25 = 7182 said, nothing about tax; the 14% site default made it 8187
		for vat in ("", None):
			kw = self.confirm(vat=vat)
			self.assertEqual(kw["items"][0]["item_tax_template"], "", vat)
		self.assertEqual(self.confirm()["items"][0]["item_tax_template"], "")  # an old draft without the key

	def test_unstated_vat_keeps_an_items_own_template(self):
		kw = self.confirm(
			vat="",
			own_vat={"SUGAR"},
			lines=[
				{"item_code": "BOX", "qty": 3, "uom": "Box", "rate": 1610},
				{"item_code": "SUGAR", "qty": 1, "uom": "Kg", "rate": 10},
			],
		)
		self.assertEqual(kw["items"][0]["item_tax_template"], "")
		self.assertNotIn("item_tax_template", kw["items"][1])  # inherits the item's own VAT downstream

	def test_own_vat_lookup_skips_the_site_default(self):
		bulk = mock.Mock(return_value={"BOX": None, "SUGAR": "VAT 14%"})
		with mock.patch.object(a, "_target", return_value=bulk):
			self.assertEqual(a._items_with_own_vat(["BOX", "SUGAR", "BOX"]), {"SUGAR"})
		bulk.assert_called_once_with(["BOX", "SUGAR"], include_default=False)

	def test_discount_and_expected_total_are_passed_through(self):
		kw = self.confirm(vat="none")
		self.assertEqual((kw["discount_amount"], kw["expected_total"]), (90.0, 4740.0))

	def test_absent_discount_and_total_pass_none(self):
		kw = self.confirm(discount_on_document=0, total_on_document=None)
		self.assertEqual((kw["discount_amount"], kw["expected_total"]), (None, None))


class TestOldAppDropsBillTerms(unittest.TestCase):
	"""An app build without the two fields sends the draft back without them; the server's draft has them."""

	STORED = '{"vat": "none", "discount_on_document": 90, "total_on_document": 4740}'

	def doc(self, stored=STORED):
		return SimpleNamespace(draft_json=stored)

	def test_missing_keys_come_from_the_stored_draft(self):
		data = {"supplier": "Milkana", "total_on_document": 4740}
		a._fill_bill_terms(data, self.doc())
		self.assertEqual((data["vat"], data["discount_on_document"]), ("none", 90))

	def test_keys_the_client_sent_are_its_decision(self):
		data = {"vat": "", "discount_on_document": None}
		a._fill_bill_terms(data, self.doc())
		self.assertEqual((data["vat"], data["discount_on_document"]), ("", None))

	def test_only_the_missing_key_is_filled(self):
		data = {"vat": "yes"}
		a._fill_bill_terms(data, self.doc())
		self.assertEqual((data["vat"], data["discount_on_document"]), ("yes", 90))

	def test_a_request_drafted_before_the_fields_existed_stays_as_before(self):
		data = {"supplier": "Milkana"}
		a._fill_bill_terms(data, self.doc('{"supplier": "Milkana"}'))
		self.assertNotIn("vat", data)
		a._fill_bill_terms(data, self.doc(None))
		self.assertNotIn("discount_on_document", data)

	def test_old_app_confirm_of_the_production_bill_books_4740(self):
		data = {"total_on_document": 4740}
		a._fill_bill_terms(data, self.doc())
		self.assertEqual(data["total_on_document"] + 0, 4740)
		self.assertEqual(4830 - data["discount_on_document"], data["total_on_document"])


if __name__ == "__main__":
	unittest.main()
