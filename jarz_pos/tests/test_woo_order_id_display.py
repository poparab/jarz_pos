"""Tests for exposing the WooCommerce order number to the POS app.

Staff, couriers and customers all identify an order by its Woo number, never by
the ERPNext Sales Invoice name, so every list/preview payload the Flutter app
renders an identifier from must carry ``woo_order_id``.

The trap these tests pin down: ``woo_order_id`` is an ``Int`` custom field on
Sales Invoice, so an order that never came from WooCommerce reads back as ``0``
rather than ``NULL``. Passed through untouched, the app would label POS-native
orders "#0". Normalization to ``None`` therefore happens once, centrally, and
these tests keep it that way.
"""

import unittest
from unittest.mock import patch


class TestNormalizeWooOrderId(unittest.TestCase):
	"""jarz_pos.utils.invoice_utils.normalize_woo_order_id."""

	def test_returns_the_id_for_a_woo_order(self):
		from jarz_pos.utils.invoice_utils import normalize_woo_order_id

		self.assertEqual(normalize_woo_order_id(16834), 16834)

	def test_coerces_a_stringified_id(self):
		from jarz_pos.utils.invoice_utils import normalize_woo_order_id

		self.assertEqual(normalize_woo_order_id("16834"), 16834)

	def test_zero_means_not_a_woo_order(self):
		"""The Int column's default — must never surface as the id 0."""
		from jarz_pos.utils.invoice_utils import normalize_woo_order_id

		self.assertIsNone(normalize_woo_order_id(0))
		self.assertIsNone(normalize_woo_order_id("0"))

	def test_none_and_blank_are_not_woo_orders(self):
		from jarz_pos.utils.invoice_utils import normalize_woo_order_id

		self.assertIsNone(normalize_woo_order_id(None))
		self.assertIsNone(normalize_woo_order_id(""))

	def test_unparseable_values_degrade_to_none(self):
		from jarz_pos.utils.invoice_utils import normalize_woo_order_id

		self.assertIsNone(normalize_woo_order_id("not-a-number"))


class TestGetWooOrderIds(unittest.TestCase):
	"""jarz_pos.utils.invoice_utils.get_woo_order_ids."""

	def test_maps_only_invoices_that_have_a_woo_id(self):
		from jarz_pos.utils import invoice_utils

		rows = [
			{"name": "ACC-SINV-2026-00001", "woo_order_id": 16834},
			{"name": "ACC-SINV-2026-00002", "woo_order_id": 0},
			{"name": "ACC-SINV-2026-00003", "woo_order_id": None},
		]

		with patch.object(invoice_utils.frappe, "get_all", return_value=rows):
			result = invoice_utils.get_woo_order_ids(
				["ACC-SINV-2026-00001", "ACC-SINV-2026-00002", "ACC-SINV-2026-00003"]
			)

		self.assertEqual(result, {"ACC-SINV-2026-00001": 16834})

	def test_empty_input_never_queries(self):
		from jarz_pos.utils import invoice_utils

		with patch.object(invoice_utils.frappe, "get_all") as get_all:
			self.assertEqual(invoice_utils.get_woo_order_ids([]), {})
			self.assertEqual(invoice_utils.get_woo_order_ids(None), {})
			get_all.assert_not_called()

	def test_blank_and_none_entries_are_dropped(self):
		from jarz_pos.utils import invoice_utils

		with patch.object(invoice_utils.frappe, "get_all") as get_all:
			invoice_utils.get_woo_order_ids([None, "", "   ", "ACC-SINV-2026-00001"])

		_, kwargs = get_all.call_args
		self.assertEqual(kwargs["filters"], {"name": ["in", ["ACC-SINV-2026-00001"]]})

	def test_is_one_query_regardless_of_row_count(self):
		"""The callers are list endpoints; an N+1 here would be a real cost."""
		from jarz_pos.utils import invoice_utils

		names = [f"ACC-SINV-2026-{i:05d}" for i in range(50)]

		with patch.object(invoice_utils.frappe, "get_all", return_value=[]) as get_all:
			invoice_utils.get_woo_order_ids(names)

		self.assertEqual(get_all.call_count, 1)


def _fake_table(rows):
	"""frappe.get_all stand-in answering ``name in [...]`` from a dict of rows."""

	def _get_all(doctype, filters=None, fields=None, **kwargs):
		wanted = filters["name"][1]
		return [dict(rows[n], name=n) for n in wanted if n in rows]

	return _get_all


class TestWooOrderIdFallback(unittest.TestCase):
	"""Credit notes and re-issued invoices show the original's Woo number."""

	ROWS = {
		"ORIG": {"woo_order_id": 17862, "return_against": None, "amended_from": None},
		"CN": {"woo_order_id": 0, "return_against": "ORIG", "amended_from": None},
		"ORIG-1": {"woo_order_id": 0, "return_against": None, "amended_from": "ORIG"},
		"CN-OF-AMENDED": {"woo_order_id": 0, "return_against": "ORIG-1", "amended_from": None},
		"NATIVE": {"woo_order_id": 0, "return_against": None, "amended_from": None},
		"CN-NATIVE": {"woo_order_id": 0, "return_against": "NATIVE", "amended_from": None},
		"OWN": {"woo_order_id": 555, "return_against": "ORIG", "amended_from": None},
	}

	def _ids(self, names):
		from jarz_pos.utils import invoice_utils

		with patch.object(invoice_utils.frappe, "get_all", side_effect=_fake_table(self.ROWS)) as ga:
			return invoice_utils.get_woo_order_ids(names), ga

	def test_credit_note_resolves_to_original(self):
		result, _ = self._ids(["CN"])
		self.assertEqual(result, {"CN": 17862})

	def test_amended_invoice_resolves_to_original(self):
		result, _ = self._ids(["ORIG-1"])
		self.assertEqual(result, {"ORIG-1": 17862})

	def test_credit_note_of_amended_invoice_takes_two_hops(self):
		result, _ = self._ids(["CN-OF-AMENDED"])
		self.assertEqual(result, {"CN-OF-AMENDED": 17862})

	def test_own_id_wins_over_the_chain(self):
		result, _ = self._ids(["OWN"])
		self.assertEqual(result, {"OWN": 555})

	def test_plain_non_woo_orders_stay_absent(self):
		result, _ = self._ids(["NATIVE", "CN-NATIVE"])
		self.assertEqual(result, {})

	def test_batched_one_query_per_hop(self):
		result, ga = self._ids(["ORIG", "CN", "ORIG-1", "OWN", "NATIVE"])
		self.assertEqual(result, {"ORIG": 17862, "CN": 17862, "ORIG-1": 17862, "OWN": 555})
		self.assertEqual(ga.call_count, 2)  # own rows, then the parents

	def test_resolve_uses_own_value_without_a_query(self):
		from jarz_pos.utils import invoice_utils

		with patch.object(invoice_utils.frappe, "get_all") as ga:
			self.assertEqual(invoice_utils.resolve_woo_order_id("X", 123), 123)
			ga.assert_not_called()

	def test_resolve_falls_back_when_own_is_zero(self):
		from jarz_pos.utils import invoice_utils

		with patch.object(invoice_utils.frappe, "get_all", side_effect=_fake_table(self.ROWS)):
			self.assertEqual(invoice_utils.resolve_woo_order_id("CN", 0), 17862)
			self.assertIsNone(invoice_utils.resolve_woo_order_id("NATIVE", 0))
			self.assertIsNone(invoice_utils.resolve_woo_order_id("", None))

	def test_resolve_never_raises(self):
		from jarz_pos.utils import invoice_utils

		with (
			patch.object(invoice_utils.frappe, "get_all", side_effect=RuntimeError("db down")),
			patch.object(invoice_utils.frappe, "log_error"),
			patch.object(invoice_utils.frappe, "get_traceback", return_value="tb"),
		):
			self.assertIsNone(invoice_utils.resolve_woo_order_id("CN", 0))


class TestReceiptDecorationWooId(unittest.TestCase):
	"""_decorate_receipt_row shows the original's number for a credit note."""

	def _decorate(self, invoice_data, rows):
		from jarz_pos.api import payment_receipts
		from jarz_pos.utils import invoice_utils

		class _Inv(dict):
			def __getattr__(self, k):
				return self[k]

		inv = _Inv(invoice_data)
		with (
			patch.object(payment_receipts.frappe, "get_doc", return_value=inv),
			patch.object(payment_receipts, "_has_payment_receipt_confirm_access", return_value=True),
			patch.object(invoice_utils.frappe, "get_all", side_effect=_fake_table(rows)),
		):
			return payment_receipts._decorate_receipt_row({"sales_invoice": inv["name"], "pos_profile": "P"})

	def test_credit_note_gets_original_woo_id(self):
		rows = TestWooOrderIdFallback.ROWS
		out = self._decorate({"name": "CN", "customer_name": "C", "woo_order_id": 0}, rows)
		self.assertEqual(out["woo_order_id"], 17862)
		self.assertEqual(out["invoice_id"], "CN")

	def test_own_id_is_kept(self):
		out = self._decorate({"name": "OWN", "customer_name": "C", "woo_order_id": 555}, {})
		self.assertEqual(out["woo_order_id"], 555)

	def test_native_order_stays_null(self):
		rows = TestWooOrderIdFallback.ROWS
		out = self._decorate({"name": "NATIVE", "customer_name": "C", "woo_order_id": 0}, rows)
		self.assertIsNone(out["woo_order_id"])


if __name__ == "__main__":
	unittest.main()
