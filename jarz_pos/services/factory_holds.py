"""Keep or send: which jars of a booked factory order may go to the branches.

A booked factory order holds all its jars at the factory
(``factory_fulfilment.committed_factory_qty``), so Send to Branches never offers
them. Often that is wrong: the order leaves tomorrow, the same flavour is made
again before then, and the branches need today's jars. The owner cancelled a real
order twice to get round it (2026-12-29).

A row in ``Jarz Factory Hold Release`` lowers the hold for ONE flavour of ONE
order to ``keep_qty`` jars (0: none kept), for branch sends only. The order itself, the production plan and new
factory bookings still count those jars as sold, so they get made again.

The release ends by itself at the next batch: once a Manufacture posts more of
that flavour into the factory store, the new jars are held for the order again.
Every failure reads as "still held": the safe answer is never to give away a
customer's jars.
"""

from __future__ import annotations

import math
from typing import Any

import frappe
from frappe import _
from frappe.utils import now_datetime

from jarz_pos.services import factory_fulfilment as _ff

DOCTYPE = "Jarz Factory Hold Release"

#: Waiting factory orders: same population as ``committed_factory_qty``.
_WAITING_ORDERS = """
	FROM `tabSales Invoice Item` sii
	JOIN `tabSales Invoice` si ON si.name = sii.parent AND sii.parenttype = 'Sales Invoice'
	WHERE si.docstatus = 1
	  AND IFNULL(si.is_return, 0) = 0
	  AND si.custom_fulfilment_warehouse = %(warehouse)s
	  AND sii.warehouse = %(warehouse)s
	  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
	  AND NOT EXISTS (
	      SELECT 1 FROM `tabDelivery Note Item` dni
	      WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
	  )
"""

#: Jars still kept under a release no later batch of the same flavour has ended.
#: NULL: no live release, so the whole order is held.
_KEPT = """(
	SELECT MAX(hr.keep_qty) FROM `tabJarz Factory Hold Release` hr
	WHERE hr.sales_invoice = si.name AND hr.item_code = sii.item_code
	  AND NOT EXISTS (
	      SELECT 1 FROM `tabStock Ledger Entry` sle
	      JOIN `tabStock Entry` se ON se.name = sle.voucher_no
	      WHERE sle.item_code = hr.item_code AND sle.warehouse = %(warehouse)s
	        AND sle.voucher_type = 'Stock Entry' AND se.purpose = 'Manufacture'
	        AND sle.is_cancelled = 0 AND sle.actual_qty > 0
	        AND sle.creation > hr.released_at
	  )
)"""

_QTY = "COALESCE(NULLIF(sii.stock_qty, 0), sii.qty * COALESCE(NULLIF(sii.conversion_factor, 0), 1))"


def _params(warehouse: str) -> dict[str, Any]:
	return {"warehouse": warehouse, "closed": _ff._CLOSED_STATES}


def released_qty(item_codes, warehouse: str) -> dict[str, float]:
	"""Per item, the order jars the branches may take. ``{}`` on any failure: still held."""
	codes = tuple(sorted({str(c) for c in (item_codes or []) if c}))
	if not warehouse or not codes:
		return {}
	try:
		rows = frappe.db.sql(
			f"SELECT si.name, sii.item_code, SUM({_QTY}) AS qty, MAX({_KEPT}) AS kept {_WAITING_ORDERS} "
			"AND sii.item_code IN %(codes)s GROUP BY si.name, sii.item_code",
			{**_params(warehouse), "codes": codes},
			as_dict=True,
		)
		out: dict[str, float] = {}
		for row in rows or []:
			free = _ff._float(row["qty"]) - _held(row)
			if free > 0:
				out[str(row["item_code"])] = out.get(str(row["item_code"]), 0.0) + free
		return out
	except Exception:
		return {}


def _held(row) -> float:
	"""Jars of one order line kept at the factory: all of them unless released."""
	qty = _ff._float(row["qty"])
	if row.get("kept") is None:
		return qty
	return min(qty, max(0.0, _ff._float(row["kept"])))


def list_orders(item_codes) -> list[dict[str, Any]]:
	"""Waiting factory orders with, per flavour, how many it needs and how many are kept."""
	warehouse = _ff.get_factory_warehouse()
	codes = tuple(sorted({str(c) for c in (item_codes or []) if c}))
	if not warehouse or not codes:
		return []
	rows = frappe.db.sql(
		f"""SELECT si.name AS invoice, MAX(si.woo_order_id) AS order_ref,
			MAX(COALESCE(NULLIF(si.customer_name, ''), si.customer)) AS customer,
			MAX(si.custom_delivery_date) AS delivery_date,
			sii.item_code, MAX(sii.item_name) AS item_name, SUM({_QTY}) AS qty,
			MAX({_KEPT}) AS kept
		{_WAITING_ORDERS} AND sii.item_code IN %(codes)s
		GROUP BY si.name, sii.item_code
		ORDER BY si.custom_delivery_date, si.name, MIN(sii.idx)""",
		{**_params(warehouse), "codes": codes},
		as_dict=True,
	)
	from jarz_pos.services.stock_handover import factory_free_stock

	# Less the jars already promised to a branch, as the send guard counts them.
	stock = factory_free_stock(warehouse, [row["item_code"] for row in rows or []])
	orders: dict[str, dict[str, Any]] = {}
	for row in rows or []:
		order = orders.setdefault(
			row["invoice"],
			{
				"invoice": row["invoice"],
				"order_ref": str(row.get("order_ref") or row["invoice"]),
				"customer": row.get("customer") or "",
				"delivery_date": str(row["delivery_date"])[:10] if row.get("delivery_date") else None,
				"lines": [],
			},
		)
		order["lines"].append(
			{
				"item_code": row["item_code"],
				"item_name": row.get("item_name") or row["item_code"],
				"qty": _ff._float(row["qty"]),
				"at_factory": max(0.0, _ff._float(stock.get(row["item_code"]))),
				"keep_qty": _held(row),
				# For app versions that only know keep / send.
				"keep": _held(row) >= _ff._float(row["qty"]),
			}
		)
	return list(orders.values())


def set_keep(invoice: str, item_code: str, keep_qty: float | None, item_codes) -> None:
	"""Keep ``keep_qty`` jars of ``item_code`` for ``invoice``; ``None`` keeps them all."""
	line = next(
		(
			row
			for order in list_orders(item_codes)
			if order["invoice"] == invoice
			for row in order["lines"]
			if row["item_code"] == item_code
		),
		None,
	)
	if not line:
		frappe.throw(_("This order is no longer waiting at the factory. Refresh the page."))
	if keep_qty is not None and not math.isfinite(keep_qty):
		frappe.throw(_("Enter how many jars to keep."))
	qty = _ff._float(line["qty"])
	kept = qty if keep_qty is None else min(qty, max(0.0, keep_qty))
	if line["keep_qty"] == kept:
		return
	keep = kept >= qty
	frappe.db.delete(DOCTYPE, {"sales_invoice": invoice, "item_code": item_code})
	if not keep:
		frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"sales_invoice": invoice,
				"item_code": item_code,
				"keep_qty": kept,
				"released_by": frappe.session.user,
				"released_at": now_datetime(),
			}
		).insert(ignore_permissions=True)
	text = (
		_("{0}: kept at the factory for this order.")
		if keep
		else _("{0}: {1} of {2} kept for this order; the rest may go to the branches until the next batch.")
	).format(line["item_name"], _ff._fmt(kept), _ff._fmt(qty))
	frappe.get_doc("Sales Invoice", invoice).add_comment("Info", text)
