"""Chat order-number resolution and receipt-from-chat helpers (pure parts)."""

import unittest
from unittest import mock

import frappe

from jarz_pos.api import chat
from jarz_pos.services import chat_order_ref as ref
from jarz_pos.services import chat_receipt as rcpt


class ParseRefTest(unittest.TestCase):
	def test_plain_hash_and_arabic(self):
		self.assertEqual(ref.parse_ref("24129"), (None, "24129"))
		self.assertEqual(ref.parse_ref("#24129"), (None, "24129"))
		self.assertEqual(ref.parse_ref("طلب ٢٤١٢٩"), (None, "24129"))

	def test_invoice_name(self):
		self.assertEqual(ref.parse_ref("ACC-SINV-2026-01234"), ("ACC-SINV-2026-01234", "01234"))
		self.assertEqual(ref.parse_ref(""), (None, None))

	def test_pick_best_prefers_live(self):
		rows = [
			{"name": "A-3", "docstatus": 2},
			{"name": "A-1", "docstatus": 0},
			{"name": "A-2", "docstatus": 1},
		]
		self.assertEqual(ref.pick_best(rows)["name"], "A-2")
		self.assertEqual(ref.pick_best([{"name": "A-3", "docstatus": 2}])["name"], "A-3")
		self.assertIsNone(ref.pick_best([]))

	def test_summary_shape(self):
		row = {
			"name": "SINV-1",
			"customer": "C1",
			"customer_name": "Sara",
			"posting_date": "2026-12-01",
			"docstatus": 1,
			"woo_order_id": 24129,
			"custom_sales_invoice_state": "Delivered",
			"pos_profile": "Dokki",
		}
		out = ref._summary(row, "C1")
		self.assertEqual(out["order_number"], "24129")
		self.assertTrue(out["belongs_to_chat_customer"])
		self.assertFalse(ref._summary(row, "C2")["belongs_to_chat_customer"])
		self.assertIsNone(ref._summary(row, None)["belongs_to_chat_customer"])
		self.assertEqual(set(out), set(ref._NOT_FOUND))


class ReceiptHelpersTest(unittest.TestCase):
	def test_default_amount(self):
		self.assertEqual(rcpt.default_amount(150, 400), 150)
		self.assertEqual(rcpt.default_amount(0, 400), 400)

	def test_pick_method(self):
		self.assertEqual(rcpt.pick_method(None, None, None), "InstaPay")
		self.assertEqual(rcpt.pick_method(None, "Wallet", "Instapay"), "Wallet")
		self.assertEqual(rcpt.pick_method("mobile wallet", None, None), "Wallet")
		self.assertEqual(rcpt.pick_method(None, None, "Mobile Wallet"), "Wallet")
		self.assertEqual(rcpt.pick_method(None, None, "Cash"), "InstaPay")

	def test_pick_method_rejects_cash_request(self):
		with mock.patch.object(frappe, "throw", side_effect=frappe.ValidationError):
			with self.assertRaises(frappe.ValidationError):
				rcpt.pick_method("cash", None, None)

	def test_message_without_image_refused(self):
		row = frappe._dict(name="M1", message_type="text", media_file="", media_mime="")
		with (
			mock.patch.object(frappe.db, "get_value", return_value=row),
			mock.patch.object(frappe, "throw", side_effect=frappe.ValidationError),
		):
			with self.assertRaises(frappe.ValidationError):
				rcpt.message_image("M1")

	def test_attach_refuses_cancelled_and_confirmed(self):
		inv = frappe._dict(
			name="S1",
			docstatus=2,
			grand_total=100,
			outstanding_amount=100,
			custom_payment_method="",
			pos_profile="P",
			custom_kanban_profile=None,
		)
		with (
			mock.patch.object(rcpt, "message_image", return_value=(b"x", "image/png")),
			mock.patch.object(frappe.db, "get_value", return_value=inv),
			mock.patch.object(frappe, "throw", side_effect=frappe.ValidationError),
		):
			with self.assertRaises(frappe.ValidationError):
				rcpt.attach("M1", "S1", None, None)
		inv.docstatus = 1
		with (
			mock.patch.object(rcpt, "message_image", return_value=(b"x", "image/png")),
			mock.patch.object(frappe.db, "get_value", return_value=inv),
			mock.patch.object(frappe, "get_all", return_value=[{"name": "R", "status": "Confirmed"}]),
			mock.patch.object(frappe, "throw", side_effect=frappe.ValidationError),
		):
			with self.assertRaises(frappe.ValidationError):
				rcpt.attach("M1", "S1", None, None)

	def test_attach_happy_path_reuses_receipt_functions(self):
		inv = frappe._dict(
			name="S1",
			docstatus=1,
			grand_total=400,
			outstanding_amount=0,
			custom_payment_method="Instapay",
			pos_profile="Dokki",
			custom_kanban_profile=None,
		)
		with (
			mock.patch.object(rcpt, "message_image", return_value=(b"\x89PNG", "image/png")),
			mock.patch.object(frappe.db, "get_value", return_value=inv),
			mock.patch.object(frappe, "get_all", return_value=[]),
			mock.patch(
				"jarz_pos.api.payment_receipts.create_payment_receipt", return_value={"receipt_name": "R1"}
			) as c,
			mock.patch(
				"jarz_pos.api.payment_receipts.upload_receipt_image",
				return_value={"status": "Unconfirmed", "file_url": "/files/x.png"},
			) as u,
		):
			out = rcpt.attach("M1", "S1", None, None)
		c.assert_called_once_with("S1", "InstaPay", 400.0, "Dokki")
		self.assertEqual(u.call_args.args[0], "R1")
		self.assertEqual(out["receipt_image_url"], "/files/x.png")
		self.assertEqual(out["amount"], 400.0)

	def test_targets_empty_without_customer(self):
		self.assertEqual(rcpt.receipt_targets(None), [])


class EndpointRegistrationTest(unittest.TestCase):
	def test_methods(self):
		allowed = frappe.allowed_http_methods_for_whitelisted_func
		self.assertEqual(allowed.get(chat.attach_receipt_from_chat), ["POST"])
		self.assertIn("GET", allowed.get(chat.resolve_order_ref))
		self.assertIn("GET", allowed.get(chat.get_receipt_targets))
