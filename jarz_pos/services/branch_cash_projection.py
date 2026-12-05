"""Cash a branch can still expect from TODAY's orders that have not gone out yet.

Owner 2026-12-05, Revenue dashboard -> "Cash in branches": "if today's orders go out with
the payment method already on the order, how much cash will each branch have at the end of
the day?"

The card already shows the drawer balance and the cash still out with couriers (unsettled
Courier Transactions, net of the courier's fee). This adds the orders that are not in either
yet: delivery date today, submitted, not returned, not yet Out for Delivery / Delivered /
Returned / Cancelled, and with no Courier Transaction. For each of those:

* paid **Cash** -> the outstanding amount comes into the drawer (from the counter for a
  pickup, from the courier's settlement for a delivery);
* any other method (Instapay, Kashier, wallet, Credit, blank) -> no cash;
* delivered by a courier -> the courier's fee is paid OUT of the drawer at settlement, the
  same ``custom_shipping_expense`` / territory rate the settlement itself uses. A prepaid
  delivery therefore lowers the branch's cash.

``expected = drawer + with couriers + today's net``, assuming every courier settles today.
"""

from __future__ import annotations

from typing import Any, Iterable

import frappe
from frappe.utils import flt, nowdate

CASH_METHOD = "Cash"
#: States in which the order is already counted elsewhere (courier balance or drawer) or gone.
GONE_OUT_STATES = ("Out for Delivery", "Delivered", "Returned", "Cancelled")


def _branch_expr() -> str:
	from jarz_pos.services.courier_carry import _courier_profile_expr

	return _courier_profile_expr()


def courier_fee(row: dict[str, Any]) -> float:
	"""What the courier will be paid for this order, 0 for a pickup / no-courier order."""
	stored = flt(row.get("custom_shipping_expense"))
	if stored > 0 and not row.get("custom_is_pickup"):
		return stored
	try:
		from jarz_pos.services.delivery_handling import _get_delivery_expense_amount

		return flt(_get_delivery_expense_amount(frappe._dict(row)) or 0)
	except Exception:
		return 0.0


def order_projection(row: dict[str, Any]) -> dict[str, float]:
	"""Cash in, courier fee out, and net for one pending order."""
	method = str(row.get("custom_payment_method") or "").strip()
	cash_in = flt(row.get("outstanding_amount")) if method == CASH_METHOD else 0.0
	if cash_in < 0:
		cash_in = 0.0
	fee = courier_fee(row)
	return {"cash_in": cash_in, "courier_fee": fee, "net": flt(cash_in - fee)}


def _pending_rows(profiles: list[str], day: str) -> list[dict[str, Any]]:
	branch = _branch_expr()
	placeholders = ", ".join(["%s"] * len(profiles))
	states = ", ".join(["%s"] * len(GONE_OUT_STATES))
	return frappe.db.sql(
		f"""
		SELECT si.name, {branch} AS branch, si.outstanding_amount, si.custom_payment_method,
			si.custom_shipping_expense, si.custom_is_pickup, si.territory, si.customer, si.remarks,
			si.custom_shipping_override_status, si.custom_shipping_override, si.custom_sub_territory
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1 AND si.is_return = 0
			AND si.custom_delivery_date = %s
			AND IFNULL(si.custom_sales_invoice_state, '') NOT IN ({states})
			AND {branch} IN ({placeholders})
			AND NOT EXISTS (
				SELECT 1 FROM `tabCourier Transaction` ct
				WHERE ct.reference_invoice = si.name AND ct.docstatus < 2
			)
		""",
		[day, *GONE_OUT_STATES, *profiles],
		as_dict=True,
	)


def project_today_cash(profiles: Iterable[str], day: str | None = None) -> dict[str, dict[str, Any]]:
	"""``{branch: {orders, cash_orders, cash_in, courier_fees, net}}`` for today's pending orders."""
	profiles = [p for p in (profiles or []) if p]
	out: dict[str, dict[str, Any]] = {
		p: {"orders": 0, "cash_orders": 0, "cash_in": 0.0, "courier_fees": 0.0, "net": 0.0} for p in profiles
	}
	if not profiles:
		return out
	for row in _pending_rows(profiles, day or nowdate()):
		bucket = out.get(row.get("branch"))
		if bucket is None:
			continue
		proj = order_projection(row)
		bucket["orders"] += 1
		if proj["cash_in"] > 0:
			bucket["cash_orders"] += 1
		bucket["cash_in"] = flt(bucket["cash_in"] + proj["cash_in"])
		bucket["courier_fees"] = flt(bucket["courier_fees"] + proj["courier_fee"])
		bucket["net"] = flt(bucket["net"] + proj["net"])
	return out
