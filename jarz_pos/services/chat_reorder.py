"""A chat customer's past orders, and "order again" from one of them.

Two things the inbox could not do before 2026-12-10:

* **See the orders.** The customer card only gave a count, the last date and a
  few item names. :func:`customer_orders` lists the customer's orders with
  their lines (a bundle with the flavours picked into it), the address, the
  board state and the courier who delivered it.
* **Repeat one without the AI.** "Start order" reads the order out of the
  chat with a model call. :func:`order_from_invoice` builds the same order
  shape (``chat_order`` module docstring) from a past invoice instead, so the
  POS fills the cart through the path it already uses for chat orders
  (``ChatPrefillOrder`` -> ``applyChatOrder``). The lines are checked against
  TODAY's menu with :func:`chat_order.validate_order`: a flavour that has been
  paused or dropped is named in the warnings, never silently re-sold, and the
  cart is priced at today's prices by the POS, not the old invoice's.

Bundle rows on an invoice are a parent (``is_bundle_parent``, ``bundle_code``,
``qty`` = number of bundles) followed by its children (``is_bundle_child``,
``parent_bundle``, ``qty`` = per-bundle qty x bundle qty). A child belongs to
the nearest PRECEDING parent of its bundle, the rule ``amendment_cart`` uses
for an order that holds the same bundle twice (Woo 17748).
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import cint, flt

#: Most orders one call returns.
MAX_ORDERS = 50
DEFAULT_ORDERS = 20

_ITEM_FIELDS = (
	"parent",
	"idx",
	"item_code",
	"item_name",
	"qty",
	"amount",
	"is_bundle_parent",
	"bundle_code",
	"is_bundle_child",
	"parent_bundle",
	"is_free_item",
)

_INVOICE_FIELDS = (
	"name",
	"customer",
	"posting_date",
	"posting_time",
	"grand_total",
	"status",
	"docstatus",
	"territory",
	"shipping_address_name",
	"customer_address",
	"remarks",
	"woo_order_id",
	"custom_sales_invoice_state",
	"custom_payment_method",
	"custom_delivery_date",
	"custom_delivery_slot_label",
	"custom_courier_party_type",
	"custom_courier_party",
	"custom_return_status",
	"custom_kanban_profile",
	"custom_is_pickup",
	"is_pickup",
	"pickup",
	"custom_pickup",
)


def _flag(value: Any) -> bool:
	if value in (None, ""):
		return False
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes")
	return bool(cint(value))


def _text(value: Any) -> str:
	return str(value or "").strip()


def _existing(doctype: str, fields: tuple[str, ...]) -> list[str]:
	"""Only the fields this site has, so an unmigrated column never costs the call."""
	meta = frappe.get_meta(doctype)
	standard = {"name", "parent", "idx", "docstatus"}
	return [f for f in fields if f in standard or meta.has_field(f) or frappe.db.has_column(doctype, f)]


# ── pure ────────────────────────────────────────────────────────────────


def group_lines(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
	"""An invoice's item rows as display lines. Pure.

	``[{"kind": "item"|"bundle", "item_code", "item_name", "qty", "amount",
	"bundle_code", "free", "children": [{"item_code", "item_name", "qty"}]}]``.
	A bundle's ``qty`` is the number of bundles, each child's ``qty`` is per
	bundle, and the bundle's ``amount`` is what its children were billed (the
	parent row itself is discounted to 0).
	"""
	rows = sorted(rows or [], key=lambda r: cint(r.get("idx")))
	lines: list[dict[str, Any]] = []
	parents: list[tuple[str, dict[str, Any]]] = []  # (bundle identity, line)
	orphans: list[dict[str, Any]] = []
	for row in rows:
		code = _text(row.get("item_code"))
		name = _text(row.get("item_name")) or code
		is_child = _flag(row.get("is_bundle_child")) or bool(_text(row.get("parent_bundle")))
		is_parent = not is_child and (
			_flag(row.get("is_bundle_parent")) or bool(_text(row.get("bundle_code")))
		)
		if is_parent:
			line = {
				"kind": "bundle",
				"item_code": code,
				"item_name": name,
				"qty": max(flt(row.get("qty")), 1.0),
				"amount": flt(row.get("amount")),
				"bundle_code": _text(row.get("bundle_code")) or None,
				"free": False,
				"children": [],
			}
			lines.append(line)
			parents.append((_text(row.get("bundle_code")) or code, line))
			continue
		if is_child:
			owner = None
			wanted = _text(row.get("parent_bundle"))
			for identity, line in reversed(parents):
				if not wanted or identity == wanted or line["item_code"] == wanted:
					owner = line
					break
			if owner is None:
				orphans.append(row)
				continue
			per = flt(row.get("qty")) / (owner["qty"] or 1)
			owner["children"].append({"item_code": code, "item_name": name, "qty": round(per, 3)})
			owner["amount"] = flt(owner["amount"]) + flt(row.get("amount"))
			continue
		if not code:
			continue
		lines.append(
			{
				"kind": "item",
				"item_code": code,
				"item_name": name,
				"qty": flt(row.get("qty")),
				"amount": flt(row.get("amount")),
				"bundle_code": None,
				"free": _flag(row.get("is_free_item")),
				"children": [],
			}
		)
	# A child whose parent row is missing is still something the customer got.
	for row in orphans:
		code = _text(row.get("item_code"))
		lines.append(
			{
				"kind": "item",
				"item_code": code,
				"item_name": _text(row.get("item_name")) or code,
				"qty": flt(row.get("qty")),
				"amount": flt(row.get("amount")),
				"bundle_code": None,
				"free": False,
				"children": [],
			}
		)
	for line in lines:
		line["amount"] = round(flt(line["amount"]), 2)
	return lines


def raw_order_from_lines(lines: list[dict[str, Any]], bundle_ids: dict[str, str]) -> dict[str, Any]:
	"""The lines in the shape the AI reader returns, for ``validate_order``. Pure.

	Free (promo) items are left out: a reorder earns its own promos. A bundle
	bought N times becomes N bundle rows, because a chat-order bundle line is
	always one bundle. *bundle_ids* maps a Jarz Bundle name to its catalog code,
	for a parent row whose item code is no longer the bundle's.
	"""
	items = []
	bundles = []
	for line in lines or []:
		if line.get("kind") == "bundle":
			code = line.get("item_code")
			if line.get("bundle_code") and line["bundle_code"] in bundle_ids:
				code = bundle_ids[line["bundle_code"]]
			selections = [
				{"item_code": child["item_code"], "qty": child["qty"]}
				for child in line.get("children") or []
				if child.get("item_code") and flt(child.get("qty")) > 0
			]
			for _ in range(max(int(flt(line.get("qty")) or 1), 1)):
				bundles.append({"bundle_code": code, "selections": [dict(s) for s in selections]})
			continue
		if line.get("free"):
			continue
		qty = flt(line.get("qty"))
		if qty > 0 and line.get("item_code"):
			items.append({"item_code": line["item_code"], "qty": qty})
	return {"items": items, "bundles": bundles}


# ── reads ───────────────────────────────────────────────────────────────


def _items_by_invoice(names: list[str]) -> dict[str, list[dict[str, Any]]]:
	if not names:
		return {}
	rows = frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": ["in", names], "parenttype": "Sales Invoice"},
		fields=_existing("Sales Invoice Item", _ITEM_FIELDS),
		order_by="parent asc, idx asc",
		limit_page_length=0,
		ignore_permissions=True,
	)
	out: dict[str, list[dict[str, Any]]] = {}
	for row in rows:
		out.setdefault(row.parent, []).append(row)
	return out


def _order_summary(
	inv: Any,
	lines: list[dict[str, Any]],
	addresses: dict[str, str],
	couriers: dict[tuple[str, str], dict[str, str]],
) -> dict[str, Any]:
	from jarz_pos.api.kanban import _invoice_state, _is_pickup_invoice, normalize_woo_order_id
	from jarz_pos.services.courier_contact import courier_fields

	state, _key = _invoice_state(inv)
	address_name = inv.get("shipping_address_name") or inv.get("customer_address")
	courier = courier_fields(inv, couriers)
	pickup = _is_pickup_invoice(inv)
	return {
		"name": inv.name,
		"woo_order_id": normalize_woo_order_id(inv.get("woo_order_id")),
		"posting_date": str(inv.get("posting_date") or ""),
		"posting_time": str(inv.get("posting_time") or ""),
		"state": state,
		"status": inv.get("status"),
		"grand_total": flt(inv.get("grand_total")),
		"payment_method": inv.get("custom_payment_method") or None,
		"is_pickup": bool(pickup),
		"territory": inv.get("territory") or None,
		"address": (addresses.get(address_name) if address_name and not pickup else None) or None,
		"delivery_date": str(inv.get("custom_delivery_date")) if inv.get("custom_delivery_date") else None,
		"delivery_slot_label": inv.get("custom_delivery_slot_label") or None,
		"courier": courier["courier"],
		"courier_phone": courier["courier_phone"],
		"return_status": inv.get("custom_return_status") or None,
		"lines": lines,
		"can_reorder": any(not line.get("free") for line in lines),
	}


def customer_orders(customer: str, limit: Any = None) -> list[dict[str, Any]]:
	"""The customer's submitted orders, newest first (returns and cancelled ones left out)."""
	from jarz_pos.api.kanban import _get_address_details_map
	from jarz_pos.services.courier_contact import courier_contacts

	customer = _text(customer)
	if not customer:
		return []
	limit = cint(limit) or DEFAULT_ORDERS
	limit = max(1, min(limit, MAX_ORDERS))
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"customer": customer, "docstatus": 1, "is_return": 0},
		fields=_existing("Sales Invoice", _INVOICE_FIELDS),
		order_by="posting_date desc, posting_time desc, creation desc",
		limit_page_length=limit,
		ignore_permissions=True,
	)
	if not invoices:
		return []
	items = _items_by_invoice([inv.name for inv in invoices])
	try:
		addresses = _get_address_details_map(
			[inv.get("shipping_address_name") or inv.get("customer_address") for inv in invoices]
		)
	except Exception:
		addresses = {}
	couriers = courier_contacts(
		(inv.get("custom_courier_party_type"), inv.get("custom_courier_party")) for inv in invoices
	)
	return [
		_order_summary(inv, group_lines(items.get(inv.name, [])), addresses, couriers) for inv in invoices
	]


def order_from_invoice(invoice: str, profile: str | None) -> dict[str, Any]:
	"""``{"order": {...}, "order_error": None}`` repeating *invoice*, in the chat-order shape.

	No model call. The lines are validated against *profile*'s retail menu as
	it is now (``chat_order._catalog``); the address on file is kept, so the
	old order's address is only shown in the notes for staff to compare.
	"""
	from jarz_pos.api.kanban import _get_address_details_map, _is_pickup_invoice, normalize_woo_order_id
	from jarz_pos.services import chat_order

	inv = frappe.db.get_value(
		"Sales Invoice", invoice, _existing("Sales Invoice", _INVOICE_FIELDS), as_dict=True
	)
	if not inv:
		return {"order": None, "order_error": "Order not found"}
	profile = _text(profile) or _text(inv.get("custom_kanban_profile"))
	if not profile:
		return {"order": None, "order_error": "No POS profile is set in Jarz Chat Settings"}
	lines = group_lines(_items_by_invoice([inv.name]).get(inv.name, []))
	catalog = chat_order._catalog(profile)
	bundle_ids = {b["id"]: code for code, b in catalog["bundles"].items() if b.get("id")}
	order_lines, warnings = chat_order.validate_order(raw_order_from_lines(lines, bundle_ids), catalog)
	if not order_lines:
		warnings.append("None of this order's items are on the menu now: add them by hand")
	woo = normalize_woo_order_id(inv.get("woo_order_id"))
	label = f"#{woo}" if woo else inv.name
	notes = [f"Repeat of order {label} ({inv.get('posting_date')})"]
	pickup = bool(_is_pickup_invoice(inv))
	address_name = inv.get("shipping_address_name") or inv.get("customer_address")
	if address_name and not pickup:
		try:
			address = _get_address_details_map([address_name]).get(address_name)
		except Exception:
			address = None
		if address:
			notes.append(f"Delivered last time to: {address}")
	order = {
		"lines": order_lines,
		"address": None,
		"location": None,
		"promo_codes": [],
		"payment_method": None,
		"area": None,
		"phone": None,
		"contact_name": None,
		"pickup": pickup,
		"notes": "\n".join(notes)[:500],
		"warnings": warnings,
		"source_invoice": inv.name,
	}
	return {"order": order, "order_error": None, "_customer": inv.get("customer")}
