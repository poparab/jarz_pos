"""Resolve an order number a customer wrote in chat to a Sales Invoice.

``resolve_order_ref`` is what the inbox calls when a moderator taps "24129",
"#24129", "طلب 24129" or an invoice name. Order of tries: the exact invoice
name, the WooCommerce order id (``woo_order_id``, the number customers see),
then a numeric suffix of the invoice name. Live invoices win over cancelled ones
(submitted first, then draft).
"""

from __future__ import annotations

import re
from typing import Any

import frappe

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_NOT_FOUND = {
	"found": False,
	"sales_invoice": None,
	"order_number": None,
	"customer": None,
	"customer_name": None,
	"posting_date": None,
	"state": None,
	"pos_profile": None,
	"docstatus": None,
	"belongs_to_chat_customer": None,
}
_INVOICE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+")
_DIGITS = re.compile(r"\d+")
_FIELDS = (
	"name",
	"customer",
	"customer_name",
	"posting_date",
	"docstatus",
	"woo_order_id",
	"custom_sales_invoice_state",
	"pos_profile",
	"custom_kanban_profile",
)


def parse_ref(ref: Any) -> tuple[str | None, str | None]:
	"""``(invoice_name_candidate, digits)`` from free text. Pure."""
	text = str(ref or "").translate(_ARABIC_DIGITS).replace("#", " ").strip()
	name = _INVOICE_NAME.search(text)
	candidate = name.group(0) if name and _DIGITS.search(name.group(0)) else None
	digits = _DIGITS.findall(text)
	return candidate, (max(digits, key=len) if digits else None)


def _rank(row: dict[str, Any]) -> tuple[int, str]:
	order = {1: 0, 0: 1}.get(int(row.get("docstatus") or 0), 2)
	return order, str(row.get("name") or "")


def pick_best(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
	"""Non-cancelled first (submitted, then draft); newest name first within a rank. Pure."""
	if not rows:
		return None
	by_name = sorted(rows, key=lambda r: str(r.get("name") or ""), reverse=True)
	return sorted(by_name, key=lambda r: _rank(r)[0])[0]


def _fields() -> list[str]:
	meta = frappe.get_meta("Sales Invoice")
	return [f for f in _FIELDS if f == "name" or meta.has_field(f) or f in ("docstatus",)]


def _summary(row: dict[str, Any], chat_customer: str | None) -> dict[str, Any]:
	woo = row.get("woo_order_id")
	try:
		woo = int(woo or 0) or None
	except (TypeError, ValueError):
		woo = None
	customer = row.get("customer") or None
	return {
		"found": True,
		"sales_invoice": row["name"],
		"order_number": str(woo) if woo else row["name"],
		"customer": customer,
		"customer_name": row.get("customer_name") or None,
		"posting_date": str(row["posting_date"]) if row.get("posting_date") else None,
		"state": row.get("custom_sales_invoice_state") or None,
		"pos_profile": row.get("pos_profile") or row.get("custom_kanban_profile") or None,
		"docstatus": int(row.get("docstatus") or 0),
		"belongs_to_chat_customer": (customer == chat_customer) if chat_customer else None,
	}


def resolve(ref: Any, chat_customer: str | None = None) -> dict[str, Any]:
	candidate, digits = parse_ref(ref)
	fields = _fields()
	row = None
	if candidate:
		row = frappe.db.get_value("Sales Invoice", candidate, fields, as_dict=True)
	if not row and digits and frappe.get_meta("Sales Invoice").has_field("woo_order_id"):
		rows = frappe.get_all(
			"Sales Invoice",
			filters={"woo_order_id": int(digits)},
			fields=fields,
			limit_page_length=20,
			ignore_permissions=True,
		)
		row = pick_best(rows)
	if not row and digits and len(digits) >= 3:
		rows = frappe.get_all(
			"Sales Invoice",
			filters={"name": ["like", f"%{digits}"]},
			fields=fields,
			limit_page_length=50,
			ignore_permissions=True,
		)
		row = pick_best([r for r in rows if re.search(rf"(?<!\d){digits}$", str(r.get("name")))])
	if not row:
		return dict(_NOT_FOUND)
	return _summary(row, chat_customer)
