"""
Reports API for the Jarz POS mobile app.

Provides stock-level reports grouped by item group, with warehouse
breakdowns and totals.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate, nowdate

from jarz_pos.constants import ROLES

# Pure maths shared with the branch replenishment plan, so "sells per day" and
# "days of cover" mean the same thing on the stock report as on the plan.
from jarz_pos.services.replenishment_planning import days_of_cover, sells_per_day

#: Days-of-cover on the Final Products report. The rate is net jars sold per
#: day over the last ``_COVER_SALES_DAYS`` whole days (ending yesterday); the
#: app colours a quantity cell red when it is <= 0 or covers fewer than
#: ``_COVER_RED_BELOW`` days, yellow from there up to ``_COVER_GREEN_ABOVE``
#: days, and green above it. ``None`` cover (no recent sales) is not coloured.
_COVER_SALES_DAYS = 14
_COVER_RED_BELOW = 3
_COVER_GREEN_ABOVE = 7


def _cover_meta() -> dict[str, int]:
	return {
		"sales_days": _COVER_SALES_DAYS,
		"red_below": _COVER_RED_BELOW,
		"green_above": _COVER_GREEN_ABOVE,
	}


def _ensure_jarz_manager():
	"""Raise if the current user is not a JARZ Manager."""
	roles = set(frappe.get_roles(frappe.session.user))
	if ROLES.JARZ_MANAGER not in roles and ROLES.ADMINISTRATOR not in roles:
		frappe.throw(_("Only JARZ Manager can access reports"), frappe.PermissionError)


def _ensure_materials_report_access():
	"""Materials & Consumables — the line-manager tier (line manager and above)."""
	roles = set(frappe.get_roles(frappe.session.user))
	if not roles.intersection(ROLES.LINE_MANAGER_TIER):
		frappe.throw(_("You are not permitted to access this report"), frappe.PermissionError)


#: Item groups each bucket of the Materials & Consumables report covers.
#:
#: Every name is expanded to its descendants before filtering, so moving these
#: under a parent group — or splitting packaging and labels out of Raw Material —
#: does not silently empty a bucket. A name that does not exist on a given site
#: is skipped rather than raising, which keeps the roots list safe to extend
#: ahead of the data.
_MATERIAL_ROOTS = ("Raw Material", "Packaging", "Labels")
_SUB_ASSEMBLY_ROOTS = ("Sub Assemblies",)
_CONSUMABLE_ROOTS = ("Consumable",)


def _finished_goods_warehouses() -> list[str]:
	"""The finished-goods store, so the Final Products tables always show it.

	The column set used to be "whatever warehouses happen to hold one of these
	items", which moves under the report. On production 2026-09-18 that meant
	the Large table had no ``Finished Goods`` column at all — no Large size was
	sitting in the store that day — while the Medium table grew a ``Raw
	Material`` column off a single stray Bin row. A stock report whose columns
	come and go cannot be read side by side, so the store is pinned here and
	everything else is added on top.

	Read off the **Company**, not Manufacturing Settings: v16's
	``set_company_wise_warehouses`` patch moved the setting, and
	``get_single_value`` *raises* on a field the meta no longer has. Production
	still answers the old address from a stale ``tabSingles`` row left by v15,
	so the old spelling looks fine there and throws on a site without it —
	``_get_mfg_defaults`` in ``api/manufacturing.py`` reads the Company the
	same way.
	"""
	try:
		rows = frappe.get_all("Company", fields=["default_fg_warehouse"])
	except Exception:
		return []

	names: list[str] = []
	for row in rows:
		warehouse = row.get("default_fg_warehouse")
		if not warehouse or warehouse in names:
			continue
		try:
			if frappe.db.get_value("Warehouse", warehouse, "is_group"):
				continue
		except Exception:
			pass
		names.append(warehouse)
	return names


def _expand_item_groups(roots: tuple) -> list[str]:
	"""Each named group plus every group beneath it in the Item Group tree."""
	names: list[str] = []
	for root in roots:
		bounds = frappe.db.get_value("Item Group", root, ["lft", "rgt"], as_dict=True)
		if not bounds:
			continue
		names.extend(
			row["name"]
			for row in frappe.get_all(
				"Item Group",
				filters={"lft": [">=", bounds["lft"]], "rgt": ["<=", bounds["rgt"]]},
				fields=["name"],
			)
		)
	return names


def branch_warehouse(branch: str | None) -> str | None:
	"""The stock warehouse of a branch (POS Profile), or None when no branch.

	Raises a clear ValidationError when the branch has no warehouse, rather than
	silently reporting company-wide stock under a branch's name.
	"""
	branch = (branch or "").strip()
	if not branch:
		return None
	warehouse = (frappe.db.get_value("POS Profile", branch, "warehouse") or "").strip()
	if not warehouse:
		frappe.throw(
			_("Branch {0} has no stock warehouse configured on its POS Profile.").format(branch),
			frappe.ValidationError,
		)
	return warehouse


def _bin_maps(item_codes: list[str], warehouse: str | None):
	"""``(qty_map, value_map)``: item → {warehouse: qty} and item → {warehouse: value}."""
	filters: dict[str, Any] = {"item_code": ["in", item_codes], "actual_qty": ["!=", 0]}
	if warehouse:
		filters["warehouse"] = warehouse
	bins = frappe.get_all(
		"Bin",
		filters=filters,
		fields=["item_code", "warehouse", "actual_qty", "stock_value"],
	)
	qty_map: dict[str, dict[str, float]] = {}
	value_map: dict[str, dict[str, float]] = {}
	for b in bins:
		qty_map.setdefault(b["item_code"], {})[b["warehouse"]] = float(b["actual_qty"])
		value_map.setdefault(b["item_code"], {})[b["warehouse"]] = float(b.get("stock_value") or 0)
	return qty_map, value_map


def _log_degraded_read(title: str, message: str) -> None:
	"""Log a degraded read without letting the logger itself break the report.

	``frappe.log_error`` reads System Settings outside its own try block, so it
	can raise from inside an ``except`` — same guard as
	``api/replenishment._log_failure``.
	"""
	title = (title or "JARZ Reports")[:140]
	try:
		frappe.log_error(title=title, message=message)
		return
	except Exception as logging_error:
		fallback = f"{title}: {message} (log_error itself failed: {logging_error})"
	try:
		frappe.logger().error(fallback)
	except Exception:
		return


def _jar_sales_by_warehouse(
	item_codes: list[str],
	warehouse: str | None,
	sales_days: int,
) -> dict[tuple[str, str], float]:
	"""Net quantity sold per ``(warehouse, item_code)`` over the cover window.

	Same shape as ``api/replenishment._resolve_sales``: submitted Sales
	Invoices only, keyed on ``Sales Invoice Item.warehouse``, ``SUM(stock_qty)``
	so returns (negative qty) net themselves out, and the window is whole
	completed days ending yesterday so the rate does not sag through the
	morning.

	With ``warehouse`` it reads that warehouse only. Without it, it reads EVERY
	warehouse — not just the report's columns — because the totals and the
	finished-goods column need company-wide demand. Rows with no warehouse are
	skipped (they cannot be keyed).

	Fail-soft: any failure is logged and ``{}`` is returned, which leaves every
	cover ``None``. The stock report must never break because the sales read did.
	"""
	codes = sorted({str(c) for c in item_codes or [] if c})
	if not codes or sales_days <= 0:
		return {}

	try:
		today = getdate(nowdate())
		params: dict[str, Any] = {
			"from_date": add_days(today, -sales_days),
			"to_date": add_days(today, -1),
			"codes": codes,
		}
		warehouse_clause = "AND IFNULL(sii.warehouse, '') != ''"
		if warehouse:
			warehouse_clause = "AND sii.warehouse = %(warehouse)s"
			params["warehouse"] = warehouse
		rows = frappe.db.sql(
			f"""
			SELECT sii.warehouse AS warehouse,
			       sii.item_code AS item_code,
			       SUM(sii.stock_qty) AS qty
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE si.docstatus = 1
			  AND si.posting_date BETWEEN %(from_date)s AND %(to_date)s
			  AND sii.item_code IN %(codes)s
			  {warehouse_clause}
			GROUP BY sii.warehouse, sii.item_code
			""",
			params,
			as_dict=True,
		)
		return {
			(str(row["warehouse"]), str(row["item_code"])): float(row.get("qty") or 0)
			for row in rows or []
		}
	except Exception:
		try:
			tb = frappe.get_traceback()
		except Exception:
			tb = ""
		_log_degraded_read(
			"JARZ Reports - final products sales read failed",
			f"warehouse={warehouse} days={sales_days}\n{tb}",
		)
		return {}


def _sales_rates(
	sales: dict[tuple[str, str], float], sales_days: int
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
	"""``(rate_map, company_rate)``: item → {warehouse: rate}, item → summed rate.

	Each warehouse's rate goes through ``sells_per_day`` on its own (so a
	warehouse that took back more than it sold contributes 0, not a negative);
	the item's company-wide rate is the sum of those per-warehouse rates.
	"""
	rate_map: dict[str, dict[str, float]] = {}
	company_rate: dict[str, float] = {}
	for (wh, item_code), qty in sales.items():
		rate = sells_per_day(qty_sold=qty, sales_days=sales_days)
		rate_map.setdefault(item_code, {})[wh] = rate
		company_rate[item_code] = company_rate.get(item_code, 0.0) + rate
	return rate_map, {code: round(rate, 3) for code, rate in company_rate.items()}


def _totals(rows: list[dict[str, Any]]) -> dict[str, float]:
	return {
		"qty": round(sum(float(r.get("total_qty") or 0) for r in rows), 3),
		"stock_value": round(sum(float(r.get("stock_value") or 0) for r in rows), 2),
	}


def _final_products_totals(rows: list[dict[str, Any]]) -> dict[str, float]:
	"""``_totals`` plus the jars held by open orders (Final Products only).

	Kept apart from ``_totals`` because the materials report shares that helper
	and has no notion of a reservation.
	"""
	totals = _totals(rows)
	totals["reserved_qty"] = round(sum(float(r.get("total_reserved_qty") or 0) for r in rows), 3)
	return totals


# Order states whose jars are still on the shelf. Production spells the first one
# "Recieved" (sic); "Received" is matched too so a spelling fix cannot silently
# empty the report. The payload echoes the production spelling.
_RESERVING_STATES = ("Recieved", "Received", "In Progress")
_RESERVING_STATES_ECHO = ["Recieved", "In Progress"]


def _iso(value: Any) -> str | None:
	"""ISO date string, or None for a missing date."""
	if not value:
		return None
	return str(getdate(value))


def _open_order_reservations(
	item_codes: list[str],
	warehouse: str | None,
) -> tuple[dict[tuple[str, str], float], list[dict[str, Any]], bool]:
	"""Jars held by open orders: ``(qty_map, orders, failed)``.

	POS Sales Invoices are submitted with ``update_stock = 0``; a jar leaves its
	warehouse only when the Delivery Note is made at "Out for Delivery". Between
	submit and that note the jar is still counted in the bin but already promised.
	``Sales Invoice Item.delivered_qty`` cannot tell us (legacy Delivery Notes
	never stamped ``si_detail``, so ~48k jars on delivered invoices read as
	undelivered); the order state plus "no submitted Delivery Note" is the test.

	``qty_map`` is ``{(warehouse, item_code): qty}``; ``orders`` has one entry per
	``(invoice, warehouse)`` sorted most urgent first (``COALESCE(delivery_date,
	posting_date)``, then invoice), each flagged ``overdue`` when its delivery date
	(or, lacking one, its posting date) is before today.

	With ``warehouse`` only that warehouse's lines count. One query; grouping is
	done here, not per order.

	Fail-soft: any failure is logged and ``({}, [], True)`` is returned, so the
	stock figures still render and the app can say the held count is unknown.
	"""
	codes = sorted({str(c) for c in item_codes or [] if c})
	if not codes:
		return {}, [], False

	try:
		params: dict[str, Any] = {"codes": codes, "states": list(_RESERVING_STATES)}
		warehouse_clause = "AND IFNULL(sii.warehouse, '') != ''"
		if warehouse:
			warehouse_clause = "AND sii.warehouse = %(warehouse)s"
			params["warehouse"] = warehouse
		rows = frappe.db.sql(
			f"""
			SELECT si.name AS invoice,
			       si.woo_order_id AS woo_order_id,
			       si.customer AS customer,
			       si.customer_name AS customer_name,
			       si.custom_sales_invoice_state AS state,
			       si.posting_date AS posting_date,
			       si.custom_delivery_date AS delivery_date,
			       si.custom_delivery_slot_label AS delivery_slot_label,
			       sii.warehouse AS warehouse,
			       sii.item_code AS item_code,
			       sii.item_name AS item_name,
			       SUM(sii.stock_qty) AS qty
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE si.docstatus = 1
			  AND IFNULL(si.is_return, 0) = 0
			  AND si.custom_sales_invoice_state IN %(states)s
			  AND NOT EXISTS (
			        SELECT 1
			        FROM `tabDelivery Note Item` dni
			        INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
			        WHERE dni.against_sales_invoice = si.name
			          AND dn.docstatus = 1
			  )
			  AND sii.item_code IN %(codes)s
			  {warehouse_clause}
			GROUP BY si.name, si.woo_order_id, si.customer, si.customer_name,
			         si.custom_sales_invoice_state, si.posting_date,
			         si.custom_delivery_date, si.custom_delivery_slot_label,
			         sii.warehouse, sii.item_code, sii.item_name
			""",
			params,
			as_dict=True,
		)

		today = getdate(nowdate())
		qty_map: dict[tuple[str, str], float] = {}
		by_order: dict[tuple[str, str], dict[str, Any]] = {}
		for row in rows or []:
			qty = float(row.get("qty") or 0)
			wh = str(row["warehouse"])
			code = str(row["item_code"])
			qty_map[(wh, code)] = qty_map.get((wh, code), 0.0) + qty

			order = by_order.get((str(row["invoice"]), wh))
			if order is None:
				delivery = row.get("delivery_date")
				posting = row.get("posting_date")
				due = getdate(delivery) if delivery else (getdate(posting) if posting else None)
				order = {
					"invoice": row["invoice"],
					"woo_order_id": row.get("woo_order_id") or None,
					"customer": row.get("customer"),
					"customer_name": row.get("customer_name"),
					"state": row.get("state"),
					"posting_date": _iso(posting),
					"delivery_date": _iso(delivery),
					"delivery_slot_label": row.get("delivery_slot_label") or None,
					"warehouse": wh,
					"qty": 0.0,
					"overdue": bool(due and due < today),
					"items": [],
					"_sort": str(due or ""),
				}
				by_order[(str(row["invoice"]), wh)] = order
			order["qty"] += qty
			order["items"].append({"item_code": code, "item_name": row.get("item_name"), "qty": qty})

		orders = sorted(by_order.values(), key=lambda o: (o["_sort"], str(o["invoice"])))
		for order in orders:
			order.pop("_sort", None)
			order["qty"] = round(order["qty"], 3)
		return qty_map, orders, False
	except Exception:
		try:
			tb = frappe.get_traceback()
		except Exception:
			tb = ""
		_log_degraded_read(
			"JARZ Reports - final products reservation read failed",
			f"warehouse={warehouse}\n{tb}",
		)
		return {}, [], True


def _reserved_payload(orders: list[dict[str, Any]], failed: bool) -> dict[str, Any]:
	"""The top-level ``reserved`` block."""
	return {
		"qty": round(sum(o["qty"] for o in orders), 3),
		"order_count": len({o["invoice"] for o in orders}),
		"overdue_count": len({o["invoice"] for o in orders if o["overdue"]}),
		"failed": failed,
		"states": list(_RESERVING_STATES_ECHO),
		"orders": orders,
	}


def _cover_for_warehouse(
	wh: str,
	on_hand: float,
	own_rates: dict[str, float],
	company_rate: float,
	fg_warehouses: set,
) -> float | None:
	"""Days of cover for one warehouse cell, shared by stock and available qty.

	Own rate > 0 → against that rate. A finished-goods store feeds every branch,
	so with no rate of its own it is measured against company-wide demand.
	Anything else has nothing to measure against: ``None``.
	"""
	own_rate = own_rates.get(wh, 0.0)
	if own_rate > 0:
		return days_of_cover(on_hand=on_hand, rate=own_rate)
	if wh in fg_warehouses:
		return days_of_cover(on_hand=on_hand, rate=company_rate)
	return None


@frappe.whitelist()
def get_final_products_report(branch: str | None = None) -> dict[str, Any]:
	"""
	Return stock balances for items in the "Small", "Medium" and "Large" item
	groups, pivoted by warehouse.

	``branch`` (optional POS Profile): only that branch's warehouse is read and
	it is the only column. Each item row carries ``stock_value`` (sum of
	``Bin.stock_value`` over the columns shown) and ``warehouse_value``; each
	group carries ``totals: {"qty", "stock_value"}`` and so does the response.

	Every table carries the *same* warehouse columns — see
	``_finished_goods_warehouses`` — and every active size gets a row whether or
	not it has stock, because "we are out of Carrot cake" is the line a stock
	count exists to show and the old "skip items with no Bin row" rule hid it.

	Days of cover (so the app can colour each quantity cell). The rate is net
	jars sold per day over the last ``cover.sales_days`` (14) whole days ending
	yesterday, read off submitted Sales Invoices by ``Sales Invoice Item.warehouse``.
	Per item row:

	* ``sells_per_day``: ``{wh: rate}`` — one entry for EVERY warehouse column,
	  that warehouse's own rate; ``0.0`` when it sold none (never omitted).
	* ``days_cover``: ``{wh: float | None}`` — one entry for EVERY column. Own
	  rate > 0 → ``qty / own rate``. Otherwise, a finished-goods store (it feeds
	  every branch) → ``qty / company-wide rate``. Otherwise ``None``. Stock at
	  or below zero with a rate covers ``0.0``, never a negative number.
	* ``total_sells_per_day``: the item's rate summed over every warehouse it
	  sold from (company-wide, not only the columns). Branch view: that
	  branch's own rate.
	* ``total_days_cover``: ``total_qty / total_sells_per_day``, same rules.

	Colour: qty <= 0 or cover < ``red_below`` (3) = red; 3..7 = yellow;
	> ``green_above`` (7) = green; ``None`` = no recent sales, no colour. The
	thresholds travel in the top-level ``cover`` block. If the sales read fails
	every cover is ``None`` and every rate ``0.0``; the stock figures are untouched.

	Reserved jars. POS invoices do not move stock until the Delivery Note at "Out
	for Delivery", so a jar on an open order is still in the bin but promised —
	see ``_open_order_reservations`` for the exact rule. Per item row, one entry
	for EVERY warehouse column (``0.0`` when none):

	* ``reserved_qty``: ``{wh: float}`` held by open orders.
	* ``available_qty``: ``{wh: float}`` = stock - reserved (may go negative).
	* ``available_days_cover``: ``{wh: float | None}``, the ``days_cover`` rules
	  applied to the available qty.
	* ``total_reserved_qty``, ``total_available_qty``,
	  ``total_available_days_cover`` (same rule as ``total_days_cover``).

	A warehouse holding a reservation joins the columns even with no bin. Group
	and top-level ``totals`` gain ``reserved_qty``. The top-level ``reserved``
	block is ``{"qty", "order_count", "overdue_count", "failed", "states",
	"orders": [{"invoice", "woo_order_id", "customer", "customer_name", "state",
	"posting_date", "delivery_date", "delivery_slot_label", "warehouse", "qty",
	"overdue", "items": [{"item_code", "item_name", "qty"}]}]}``; dates are ISO
	strings or null. If the reservation read fails, ``failed`` is true, nothing
	is reserved, and the stock figures are untouched.

	Response shape:
	{
	    "groups": [
	        {
	            "group_name": "Medium",
	            "warehouses": ["WH-A", "WH-B", ...],
	            "items": [
	                {
	                    "item_code": "ITEM-001",
	                    "item_name": "...",
	                    "item_group": "Medium",
	                    "stock_uom": "Nos",
	                    "warehouse_qty": {"WH-A": 10.0, "WH-B": 5.0},
	                    "total_qty": 15.0,
	                    "warehouse_value": {"WH-A": 300.0, "WH-B": 150.0},
	                    "stock_value": 450.0,
	                    "sells_per_day": {"WH-A": 2.0, "WH-B": 0.0},
	                    "days_cover": {"WH-A": 5.0, "WH-B": None},
	                    "total_sells_per_day": 2.0,
	                    "total_days_cover": 7.5,
	                    "reserved_qty": {"WH-A": 3.0, "WH-B": 0.0},
	                    "available_qty": {"WH-A": 7.0, "WH-B": 5.0},
	                    "available_days_cover": {"WH-A": 3.5, "WH-B": None},
	                    "total_reserved_qty": 3.0,
	                    "total_available_qty": 12.0,
	                    "total_available_days_cover": 6.0
	                },
	                ...
	            ],
	            "totals": {"qty": 15.0, "stock_value": 450.0, "reserved_qty": 3.0}
	        },
	        ...
	    ],
	    "totals": {"qty": ..., "stock_value": ..., "reserved_qty": ...},
	    "filters": {"branch": None, "warehouse": None},
	    "cover": {"sales_days": 14, "red_below": 3, "green_above": 7},
	    "reserved": {"qty": 3.0, "order_count": 1, "overdue_count": 0, "failed": False,
	                 "states": ["Recieved", "In Progress"], "orders": [...]}
	}
	"""
	# Line-manager tier, not JARZ Manager only (owner, 2026-12-19): the branch
	# manager reads branch stock before and after open orders.
	_ensure_materials_report_access()
	branch = (branch or "").strip() or None
	warehouse = branch_warehouse(branch)
	filters_echo = {"branch": branch, "warehouse": warehouse}

	group_aliases = {
		"Small": {"Small"},
		"Medium": {"Medium", "Meduim"},
		"Large": {"Large"},
	}
	target_groups = sorted({group for aliases in group_aliases.values() for group in aliases})

	# Get all non-disabled items in the target groups
	items = frappe.get_all(
		"Item",
		filters={"item_group": ["in", target_groups], "disabled": 0, "has_variants": 0},
		fields=["name as item_code", "item_name", "item_group", "stock_uom"],
		order_by="item_group asc, item_name asc",
	)

	if not items:
		return {
			"groups": [],
			"totals": {"qty": 0.0, "stock_value": 0.0, "reserved_qty": 0.0},
			"filters": filters_echo,
			"cover": _cover_meta(),
			"reserved": _reserved_payload([], False),
		}

	item_codes = [it["item_code"] for it in items]

	# Every non-zero balance, negatives included. The filter used to be
	# ``> 0``, which dropped a branch's oversold bin and so read the total
	# HIGH: on production Chocolate Hazelnut Medium showed 74 while the ledger
	# said 70, because Dokki's -4 was simply not fetched.
	item_wh_map, item_value_map = _bin_maps(item_codes, warehouse)

	# Demand for days-of-cover. Branch view: that warehouse only. Otherwise
	# every warehouse, so totals and the finished-goods column see company-wide
	# demand. Fail-soft: {} leaves every cover None.
	rate_map, company_rate = _sales_rates(
		_jar_sales_by_warehouse(item_codes, warehouse, _COVER_SALES_DAYS),
		_COVER_SALES_DAYS,
	)

	# Jars held by open orders. Fail-soft: failed=True and nothing reserved.
	reserved_map, reserved_orders, reserved_failed = _open_order_reservations(item_codes, warehouse)

	# One column set for the whole report. What this guarantees is that the
	# Company's FG warehouse is ALWAYS a column, and that Small, Medium and
	# Large always carry identical columns so the tables line up.
	#
	# It does NOT freeze the column list: warehouse_set is the union of the
	# pinned FG warehouse and every warehouse holding a non-zero bin, so a
	# stray Bin row elsewhere still grows a column (and since the filter above
	# counts negatives, an oversold bin now grows one too). The report that
	# sprouted a "Raw Material" column was cured by repairing the phantom bins,
	# not by this line.
	if warehouse:
		# A branch view shows that branch's store and nothing else. Its sales
		# read is that warehouse only, so the company-wide fallback for a
		# finished-goods column would equal its own rate anyway.
		warehouses = [warehouse]
		fg_warehouses: set = set()
	else:
		fg_warehouses = set(_finished_goods_warehouses())
		warehouse_set: set = set(fg_warehouses)
		for wh_qty in item_wh_map.values():
			warehouse_set.update(wh_qty.keys())
		# A warehouse holding a reservation is a column even with no bin, so a
		# held jar is never invisible.
		warehouse_set.update(wh for wh, _code in reserved_map)
		warehouses = sorted(warehouse_set)

	# Build separate tables per group: Medium, Large, then Small at the bottom
	# (the owner asked for the small jars last, 2026-10-20).
	groups_order = ["Medium", "Large", "Small"]
	result_groups = []

	for group_name in groups_order:
		group_items = [it for it in items if it["item_group"] in group_aliases[group_name]]
		if not group_items:
			continue

		group_result_items = []
		for it in group_items:
			wh_qty = item_wh_map.get(it["item_code"], {})
			wh_value = item_value_map.get(it["item_code"], {})
			total = sum(wh_qty.values())

			own_rates = rate_map.get(it["item_code"], {})
			item_company_rate = company_rate.get(it["item_code"], 0.0)
			wh_rates: dict[str, float] = {}
			wh_cover: dict[str, float | None] = {}
			wh_reserved: dict[str, float] = {}
			wh_available: dict[str, float] = {}
			wh_available_cover: dict[str, float | None] = {}
			for wh in warehouses:
				wh_rates[wh] = own_rates.get(wh, 0.0)
				on_hand = wh_qty.get(wh, 0.0)
				held = round(reserved_map.get((wh, it["item_code"]), 0.0), 3)
				wh_reserved[wh] = held
				wh_available[wh] = round(on_hand - held, 3)
				wh_cover[wh] = _cover_for_warehouse(wh, on_hand, own_rates, item_company_rate, fg_warehouses)
				wh_available_cover[wh] = _cover_for_warehouse(
					wh, wh_available[wh], own_rates, item_company_rate, fg_warehouses
				)
			total_reserved = round(sum(wh_reserved.values()), 3)
			total_available = round(total - total_reserved, 3)

			group_result_items.append(
				{
					"item_code": it["item_code"],
					"item_name": it["item_name"],
					"item_group": group_name,
					"stock_uom": it["stock_uom"],
					"warehouse_qty": wh_qty,
					"total_qty": total,
					"warehouse_value": {wh: round(v, 2) for wh, v in wh_value.items()},
					"stock_value": round(sum(wh_value.values()), 2),
					"sells_per_day": wh_rates,
					"days_cover": wh_cover,
					"total_sells_per_day": item_company_rate,
					"total_days_cover": days_of_cover(on_hand=total, rate=item_company_rate),
					"reserved_qty": wh_reserved,
					"available_qty": wh_available,
					"available_days_cover": wh_available_cover,
					"total_reserved_qty": total_reserved,
					"total_available_qty": total_available,
					"total_available_days_cover": days_of_cover(
						on_hand=total_available, rate=item_company_rate
					),
				}
			)

		result_groups.append(
			{
				"group_name": group_name,
				"warehouses": warehouses,
				"items": group_result_items,
				"totals": _final_products_totals(group_result_items),
			}
		)

	all_rows = [row for group in result_groups for row in group["items"]]
	return {
		"groups": result_groups,
		"totals": _final_products_totals(all_rows),
		"filters": filters_echo,
		"cover": _cover_meta(),
		"reserved": _reserved_payload(reserved_orders, reserved_failed),
	}


# ── Materials & Consumables ─────────────────────────────────────────────

#: The categories the report is cut into, in display order: each root Item
#: Group with everything beneath it, and the legacy bucket it still feeds (an
#: older app reads only the three buckets).
_MATERIAL_CATEGORIES = (
	("Raw Material", "raw_materials"),
	("Packaging", "raw_materials"),
	("Labels", "raw_materials"),
	("Sub Assemblies", "sub_assemblies"),
	("Consumable", "consumables"),
)

#: Usage per day reads the stock that went OUT over the last
#: ``_USAGE_DAYS`` whole days (ending yesterday). A row whose stock covers
#: fewer than ``_USAGE_LOW_DAYS`` days at that rate is "running low".
_USAGE_DAYS = 30
_USAGE_LOW_DAYS = 7

#: Stock Entry purposes that only MOVE stock between stores. Company-wide they
#: are not usage (the stock is still ours, one shelf over); for a single store
#: they are exactly how it drains, so they count there.
_TRANSFER_PURPOSES = (
	"Material Transfer",
	"Material Transfer for Manufacture",
	"Send to Subcontractor",
)


def _truthy(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_materials_warehouse(branch: str | None, warehouse: str | None) -> str | None:
	"""The one store the report reads, or None for every store.

	``warehouse`` is any stock warehouse (factory store, consumables store, a
	branch); ``branch`` is the older POS Profile filter. Both may be sent only
	when they name the same store.
	"""
	warehouse = (warehouse or "").strip() or None
	branch_wh = branch_warehouse(branch)
	if not warehouse:
		return branch_wh
	row = frappe.db.get_value("Warehouse", warehouse, ["name", "is_group"], as_dict=True)
	if not row:
		frappe.throw(_("Warehouse {0} does not exist.").format(warehouse), frappe.ValidationError)
	if row.get("is_group"):
		frappe.throw(
			_("Warehouse {0} is a group; pick one of the stores under it.").format(warehouse),
			frappe.ValidationError,
		)
	if branch_wh and branch_wh != warehouse:
		frappe.throw(
			_("Branch {0} and warehouse {1} name different stores.").format(branch, warehouse),
			frappe.ValidationError,
		)
	return warehouse


def _material_usage(item_codes: list[str], warehouse: str | None, days: int) -> dict[str, float] | None:
	"""Quantity of each item that went OUT over the last ``days`` whole days.

	Counted: Stock Entries (manufacture, material issue, ...), Sales Invoices
	and Delivery Notes. Not counted: count corrections (Stock Reconciliation)
	and purchase returns. Company-wide, transfers between our own stores are
	skipped too; for one store they are its outflow and count.

	Fail-soft: ``None`` when the read fails, so the report still loads and the
	app shows usage as unknown rather than as zero.
	"""
	codes = sorted({str(c) for c in item_codes or [] if c})
	if not codes or days <= 0:
		return {}
	try:
		today = getdate(nowdate())
		params: dict[str, Any] = {
			"from_date": add_days(today, -days),
			"to_date": add_days(today, -1),
			"codes": tuple(codes),
			"transfers": _TRANSFER_PURPOSES,
		}
		if warehouse:
			scope = "AND sle.warehouse = %(warehouse)s"
			params["warehouse"] = warehouse
		else:
			scope = "AND (sle.voucher_type != 'Stock Entry' OR IFNULL(se.purpose, '') NOT IN %(transfers)s)"
		rows = frappe.db.sql(
			f"""
			SELECT sle.item_code AS item_code, SUM(-sle.actual_qty) AS qty
			FROM `tabStock Ledger Entry` sle
			LEFT JOIN `tabStock Entry` se
			  ON sle.voucher_type = 'Stock Entry' AND se.name = sle.voucher_no
			WHERE COALESCE(sle.is_cancelled, 0) = 0
			  AND sle.actual_qty < 0
			  AND sle.voucher_type IN ('Stock Entry', 'Sales Invoice', 'Delivery Note')
			  AND sle.posting_date BETWEEN %(from_date)s AND %(to_date)s
			  AND sle.item_code IN %(codes)s
			  {scope}
			GROUP BY sle.item_code
			""",
			params,
			as_dict=True,
		)
		return {str(r["item_code"]): float(r.get("qty") or 0) for r in rows or []}
	except Exception:
		try:
			tb = frappe.get_traceback()
		except Exception:
			tb = ""
		_log_degraded_read(
			"JARZ Reports - materials usage read failed",
			f"warehouse={warehouse} days={days}\n{tb}",
		)
		return None


def _material_locations(item_codes: list[str], selected: str | None, scoped_qty, scoped_value):
	"""Every store holding any of these items: ``[{warehouse, branch, item_count, stock_value}]``.

	Always company-wide, whichever store is selected, so the app can offer the
	full list as the location filter. Branch stores carry their POS Profile
	name. Fail-soft: on a failed read the list holds only the selected store.
	"""
	try:
		if selected:
			qty_map, value_map = _bin_maps(item_codes, None)
		else:
			qty_map, value_map = scoped_qty, scoped_value
		by_wh: dict[str, dict[str, Any]] = {}
		for code, wh_qty in qty_map.items():
			for wh in wh_qty:
				entry = by_wh.setdefault(wh, {"warehouse": wh, "item_count": 0, "stock_value": 0.0})
				entry["item_count"] += 1
				entry["stock_value"] += float(value_map.get(code, {}).get(wh, 0.0))
		branches: dict[str, str] = {}
		try:
			from jarz_pos.utils.branches import exclude_desks

			# The Factory Desk's warehouse is the factory store: it keeps its own
			# warehouse name here, never the label of a branch (feature factory-desk).
			for p in exclude_desks(
				frappe.get_all("POS Profile", filters={"disabled": 0}, fields=["name", "warehouse"])
			):
				if p.get("warehouse") and p["warehouse"] not in branches:
					branches[p["warehouse"]] = p["name"]
		except Exception:
			_log_degraded_read("JARZ Reports - materials branch names read failed", frappe.get_traceback())
		if selected and selected not in by_wh:
			by_wh[selected] = {"warehouse": selected, "item_count": 0, "stock_value": 0.0}
		rows = sorted(by_wh.values(), key=lambda e: (-e["stock_value"], e["warehouse"]))
		for e in rows:
			e["stock_value"] = round(e["stock_value"], 2)
			e["branch"] = branches.get(e["warehouse"])
		return rows
	except Exception:
		_log_degraded_read("JARZ Reports - materials locations read failed", frappe.get_traceback())
		if selected:
			return [{"warehouse": selected, "branch": None, "item_count": 0, "stock_value": 0.0}]
		return []


def _category_summary(rows: list[dict[str, Any]], order: list[str]) -> list[dict[str, Any]]:
	"""Per category: item count, qty, value, and how many rows are low or out."""
	summary = []
	for key in order:
		in_cat = [r for r in rows if r.get("category") == key]
		if not in_cat:
			continue
		totals = _totals(in_cat)
		summary.append(
			{
				"key": key,
				"item_count": len(in_cat),
				"qty": totals["qty"],
				"stock_value": totals["stock_value"],
				"low_count": sum(1 for r in in_cat if r.get("status") == "low"),
				"out_count": sum(1 for r in in_cat if r.get("status") == "out"),
			}
		)
	return summary


def _materials_payload(
	raw_materials,
	sub_assemblies,
	consumables,
	filters_echo,
	*,
	categories=None,
	locations=None,
	usage_failed: bool = False,
) -> dict[str, Any]:
	bucket_totals = {
		"raw_materials": _totals(raw_materials),
		"sub_assemblies": _totals(sub_assemblies),
		"consumables": _totals(consumables),
	}
	return {
		"raw_materials": raw_materials,
		"sub_assemblies": sub_assemblies,
		"consumables": consumables,
		"bucket_totals": bucket_totals,
		"totals": _totals(raw_materials + sub_assemblies + consumables),
		"filters": filters_echo,
		"categories": categories or [],
		"locations": locations or [],
		"usage": {"days": _USAGE_DAYS, "low_days": _USAGE_LOW_DAYS, "failed": usage_failed},
	}


@frappe.whitelist()
def get_materials_report(
	branch: str | None = None,
	warehouse: str | None = None,
	include_zero: Any = None,
) -> dict[str, Any]:
	"""
	Stock of the material, sub-assembly and consumable item groups — each
	expanded to its descendants, so the report follows the Item Group tree
	rather than a fixed list of leaf names.

	Filters (all optional):
	- ``warehouse``: any stock warehouse (factory store, consumables store, a
	  branch store...). ``branch`` (a POS Profile) is the older spelling of the
	  same filter and still works.
	- ``include_zero``: also list stock items with nothing on the shelf —
	  every catalogue item company-wide, or for one store the items whose
	  default store it is or that it used this month — so "what are we out
	  of" can be answered.

	Each row carries ``category`` (its root group: Raw Material, Packaging,
	Labels, Sub Assemblies, Consumable), ``stock_value``, ``valuation_rate``,
	``usage_per_day`` and ``days_left`` (from the stock that went out over the
	last ``usage.days`` days; None when nothing went out or the read failed)
	and ``status``: ``out`` (<= 0), ``low`` (covers < ``usage.low_days``) or
	``ok``.

	``categories`` summarises each category; ``locations`` lists every store
	holding these items, company-wide, for the location filter. The three
	legacy buckets (``raw_materials`` holds Raw Material + Packaging + Labels)
	and their totals are unchanged for older apps.
	"""
	_ensure_materials_report_access()
	branch = (branch or "").strip() or None
	warehouse = _resolve_materials_warehouse(branch, warehouse)
	include_zero = _truthy(include_zero)
	filters_echo = {"branch": branch, "warehouse": warehouse, "include_zero": include_zero}

	# Previously a literal ["Raw Material", "Sub Assembly", "Consumable"]. The
	# middle name never matched anything — the group is "Sub Assemblies", plural
	# — so the sub-assemblies bucket was empty on every site since this shipped.
	group_category: dict[str, str] = {}
	group_bucket: dict[str, str] = {}
	category_order: list[str] = []
	for root, bucket in _MATERIAL_CATEGORIES:
		for name in _expand_item_groups((root,)):
			if name in group_category:
				continue
			group_category[name] = root
			group_bucket[name] = bucket
			if root not in category_order:
				category_order.append(root)
	target_groups = list(group_category)
	if not target_groups:
		return _materials_payload([], [], [], filters_echo)

	items = frappe.get_all(
		"Item",
		filters={"item_group": ["in", target_groups], "disabled": 0, "has_variants": 0},
		fields=["name as item_code", "item_name", "item_group", "stock_uom", "is_stock_item"],
		order_by="item_group asc, item_name asc",
	)

	if not items:
		return _materials_payload([], [], [], filters_echo)

	item_codes = [it["item_code"] for it in items]

	# Every non-zero balance, negatives included -- the same rule as
	# get_final_products_report, and for the same reason. > 0 dropped a
	# branch's oversold bin, so the total read HIGH: a raw material at 70 in
	# the factory store and -4 at Dokki reported 70, not 66. The two halves of
	# this screen disagreeing was worse than either rule on its own, because
	# the same item in the same condition read differently depending on which
	# tab you opened.
	item_wh_map, item_value_map = _bin_maps(item_codes, warehouse)

	usage = _material_usage(item_codes, warehouse, _USAGE_DAYS)
	usage_failed = usage is None
	usage = usage or {}

	# For one store, an empty shelf is only news for an item that lives there
	# (its Item Default store) or that it used this month: a branch is not
	# "out of" a factory-only raw material, and an old empty Bin left behind
	# when consumables moved to their own store is history, not a shortage.
	home_here: set[str] = set()
	if include_zero and warehouse:
		try:
			home_here = {
				str(r[0])
				for r in frappe.db.sql(
					"""
					SELECT DISTINCT parent FROM `tabItem Default`
					WHERE parenttype = 'Item' AND default_warehouse = %(warehouse)s
					  AND parent IN %(codes)s
					""",
					{"warehouse": warehouse, "codes": tuple(item_codes)},
				)
			}
		except Exception:
			# Logged, because an empty set silently hides every empty item
			# this store is home to and "out of stock" would look clean.
			_log_degraded_read(
				"JARZ Reports - materials item defaults read failed",
				f"warehouse={warehouse}: {frappe.get_traceback()}",
			)
			home_here = set()

	raw_materials = []
	sub_assemblies = []
	consumables = []
	all_rows = []

	for it in items:
		code = it["item_code"]
		wh_qty = item_wh_map.get(code, {})
		used = round(usage.get(code, 0.0), 3)
		if not wh_qty:
			# Non-stock items (water from the tap...) never have a shelf.
			if not include_zero or not cint(it.get("is_stock_item", 1)):
				continue
			if warehouse and code not in home_here and used <= 0:
				continue
		total = sum(wh_qty.values())
		wh_value = item_value_map.get(code, {})
		stock_value = round(sum(wh_value.values()), 2)
		# Days left from the unrounded rate: a slow item (0.02 kg a month)
		# would otherwise lose a third of its cover to the rounding.
		raw_rate = None if usage_failed else used / _USAGE_DAYS
		rate = None if raw_rate is None else round(raw_rate, 3)
		days_left = days_of_cover(on_hand=total, rate=raw_rate) if raw_rate else None
		if total <= 0:
			status = "out"
		elif days_left is not None and days_left < _USAGE_LOW_DAYS:
			status = "low"
		else:
			status = "ok"
		entry = {
			"item_code": code,
			"item_name": it["item_name"],
			"item_group": it["item_group"],
			"category": group_category.get(it["item_group"], it["item_group"]),
			"stock_uom": it["stock_uom"],
			"warehouse_qty": wh_qty,
			"total_qty": total,
			"warehouse_count": len(wh_qty),
			"warehouse_value": {wh: round(v, 2) for wh, v in wh_value.items()},
			"stock_value": stock_value,
			"valuation_rate": round(stock_value / total, 4) if total > 0 else None,
			"usage_qty": None if usage_failed else used,
			"usage_per_day": rate,
			"days_left": days_left,
			"status": status,
		}
		all_rows.append(entry)
		bucket = group_bucket.get(it["item_group"], "raw_materials")
		if bucket == "sub_assemblies":
			sub_assemblies.append(entry)
		elif bucket == "consumables":
			consumables.append(entry)
		else:
			raw_materials.append(entry)

	# Sort consumables: items in more warehouses first
	consumables.sort(key=lambda x: (-x["warehouse_count"], x["item_name"]))

	return _materials_payload(
		raw_materials,
		sub_assemblies,
		consumables,
		filters_echo,
		categories=_category_summary(all_rows, category_order),
		locations=_material_locations(item_codes, warehouse, item_wh_map, item_value_map),
		usage_failed=usage_failed,
	)
