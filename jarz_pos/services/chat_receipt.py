"""Attach a customer's payment screenshot (a chat photo) to an order's receipt.

Reuses ``api.payment_receipts`` end to end, so branch scope, the editable-image
rule and the stored receipt shape are exactly those of the order card's
"upload transfer proof" flow.
"""

from __future__ import annotations

import base64
import mimetypes
from typing import Any

import frappe
from frappe import _

from jarz_pos.services import chat_media

_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}
DEFAULT_METHOD = "InstaPay"


def pick_method(requested: str | None, pending: str | None, invoice_method: str | None) -> str:
	"""DocType Select label: requested, else the pending receipt's, else the invoice's, else InstaPay. Pure."""
	from jarz_pos.api.payment_receipts import receipt_method_label

	for candidate in (requested, pending, invoice_method):
		label = receipt_method_label(candidate)
		if label:
			return label
		if candidate and str(candidate).strip() and candidate is requested:
			frappe.throw(_("Payment method {0} does not take a transfer receipt.").format(candidate))
	return DEFAULT_METHOD


def default_amount(outstanding: Any, grand_total: Any) -> float:
	"""The order card's rule: outstanding when positive, else the grand total. Pure."""
	out = float(outstanding or 0)
	return out if out > 0 else float(grand_total or 0)


def message_image(message: str) -> tuple[bytes, str]:
	row = frappe.db.get_value(
		"Jarz Chat Message", message, ["name", "message_type", "media_file", "media_mime"], as_dict=True
	)
	if not row:
		frappe.throw(_("Message {0} not found.").format(message), frappe.DoesNotExistError)
	url = str(row.get("media_file") or "")
	if str(row.get("message_type") or "") != "image" or not url:
		frappe.throw(_("This message has no image to attach."))
	data = chat_media.read_image(url)
	if not data:
		frappe.throw(_("The image of this message could not be read."))
	mime = chat_media.sniff_mime(data)
	if not mime:
		frappe.throw(_("The file of this message is not a supported image."))
	return data, mime


def attach(
	message: str, sales_invoice: str, payment_method: str | None, amount: float | None
) -> dict[str, Any]:
	from jarz_pos.api import payment_receipts as pr

	data, mime = message_image(message)
	inv = frappe.db.get_value(
		"Sales Invoice",
		sales_invoice,
		[
			"name",
			"docstatus",
			"grand_total",
			"outstanding_amount",
			"custom_payment_method",
			"pos_profile",
			"custom_kanban_profile",
		],
		as_dict=True,
	)
	if not inv:
		frappe.throw(_("Sales Invoice {0} not found.").format(sales_invoice), frappe.DoesNotExistError)
	if int(inv.docstatus or 0) == 2:
		frappe.throw(_("Invoice {0} is cancelled; a receipt cannot be attached.").format(inv.name))
	profile = inv.get("pos_profile") or inv.get("custom_kanban_profile")
	if not profile:
		frappe.throw(_("Invoice {0} has no POS profile.").format(inv.name))

	live = frappe.get_all(
		"POS Payment Receipt",
		filters={"sales_invoice": inv.name, "status": ["!=", pr.RECEIPT_STATUS_CHANGED]},
		fields=["name", "payment_method", "status", "amount"],
		order_by="creation desc",
		limit_page_length=20,
	)
	if any(r.get("status") == pr.RECEIPT_STATUS_CONFIRMED for r in live):
		frappe.throw(_("This order's payment receipt is already confirmed."))
	pending_method = live[0].get("payment_method") if live else None
	method = pick_method(payment_method, pending_method, inv.get("custom_payment_method"))
	value = (
		float(amount) if amount not in (None, "") else default_amount(inv.outstanding_amount, inv.grand_total)
	)
	if value <= 0:
		frappe.throw(_("The receipt amount must be above zero."))

	created = pr.create_payment_receipt(inv.name, method, value, profile)
	receipt = str((created or {}).get("receipt_name") or "").strip()
	if not receipt:
		frappe.throw(_("The payment receipt could not be created."))
	filename = f"chat-{message}.{_EXT.get(mime) or (mimetypes.guess_extension(mime) or '.jpg').lstrip('.')}"
	uploaded = pr.upload_receipt_image(receipt, base64.b64encode(data).decode("ascii"), filename)
	return {
		"receipt": receipt,
		"sales_invoice": inv.name,
		"payment_method": method,
		"amount": value,
		"status": uploaded.get("status"),
		"receipt_image_url": uploaded.get("file_url"),
	}


def receipt_targets(customer: str | None) -> list[dict[str, Any]]:
	if not customer:
		return []
	meta = frappe.get_meta("Sales Invoice")
	want = [
		"name",
		"posting_date",
		"docstatus",
		"woo_order_id",
		"custom_sales_invoice_state",
		"custom_payment_method",
	]
	fields = [f for f in want if f in ("name", "posting_date", "docstatus") or meta.has_field(f)]
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"customer": customer, "docstatus": ["<", 2], "is_return": 0},
		fields=fields,
		order_by="posting_date desc, posting_time desc, creation desc",
		limit_page_length=10,
		ignore_permissions=True,
	)
	if not invoices:
		return []
	receipts = frappe.get_all(
		"POS Payment Receipt",
		filters={"sales_invoice": ["in", [i.name for i in invoices]], "status": ["!=", "Changed"]},
		fields=["sales_invoice", "status", "creation"],
		order_by="creation desc",
		limit_page_length=200,
	)
	latest: dict[str, str] = {}
	for r in receipts:
		latest.setdefault(r["sales_invoice"], r["status"])
	out = []
	for inv in invoices:
		try:
			woo = int(inv.get("woo_order_id") or 0) or None
		except (TypeError, ValueError):
			woo = None
		out.append(
			{
				"sales_invoice": inv.name,
				"order_number": str(woo) if woo else inv.name,
				"posting_date": str(inv.posting_date) if inv.get("posting_date") else None,
				"state": inv.get("custom_sales_invoice_state") or None,
				"payment_method": inv.get("custom_payment_method") or None,
				"has_receipt": inv.name in latest,
				"receipt_status": latest.get(inv.name),
				"docstatus": int(inv.docstatus or 0),
			}
		)
	return out
