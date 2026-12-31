"""Branch replenishment — what the factory should send each branch today.

READ-ONLY.  This module computes a plan and nothing else.  The write already
exists: :func:`jarz_pos.api.transfer.submit_transfer` creates the Material
Transfer Stock Entry, and every ``send_now`` line in this payload is already in
the ``{"item_code": ..., "qty": ...}`` shape it expects.  A second write path
for the same movement is how two screens end up disagreeing about what a
transfer is, so there is deliberately not one here.

Why this endpoint exists.  There has never been a factory-to-branch transfer on
this site: branches have been selling jars that were never booked in to them,
which is why 26 branch bins are negative today.  The screen this feeds is the
first place anybody can see, per branch, "you sell 4.2 of these a day, you have
1 on the shelf, here are 58".

Query budget.  Two batched SQL reads carry the whole payload — one for stock
across every warehouse at once, one for sales grouped by warehouse and item.
Neither loops.  The three remaining reads (the jar catalogue, the warehouse
list, the POS Profile labels) are fixed-cost metadata lookups that do not grow
with the number of items or branches; there is no per-item or per-branch read
anywhere in this module.

Every read fails soft.  A failed query logs and returns empty, so a broken read
degrades the screen to "nothing to send" rather than a stack trace on a phone
in a van.  The one thing that is *not* soft is the permission gate.

The same module also serves :func:`get_production_round` — the step before a
delivery: how many batches of every jar to make, which bases/mixes first, and
which materials are short.  It reuses the resolvers above and adds a handful of
batched reads (weekly sales, the BOM tree one level per query pair, material
stock, item alternatives, item metadata); the maths lives in
``services/production_round_planning``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Optional

import frappe
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate

# THE definition of "which item groups are a sellable jar", shared with the
# daily plan and the bases screen.
from jarz_pos.api.daily_plan import FINISHED_GOODS_GROUPS

# The Production Board's read gate.  ``api/production`` imports nothing from
# this module, so a top-level import is cycle-free (``api/manufacturing`` does
# the same).
from jarz_pos.api.production import _ensure_production_view_access
from jarz_pos.services import factory_fulfilment as _factory_fulfilment
from jarz_pos.services import factory_holds as _factory_holds

# The gate on the transfer this plan feeds, imported rather than restated.  A
# plan the caller may read but not act on is a screen that ends in "Not
# permitted", and a second role set would drift from the first one silently.
from jarz_pos.api.transfer import _ensure_transfer_access
from jarz_pos.services import production_round_planning as round_plan
from jarz_pos.services import demand_rates as _demand
from jarz_pos.services import replenishment_planning as plan

# THE definition of "this warehouse's stock is not sellable" (WIP / Rejected),
# injected into the pure selector rather than copied into it.
from jarz_pos.services.production_planning import is_non_sellable_warehouse

#: Days of cover a branch is *needed* to hold (``suggested_qty`` / ``short_by``
#: and the receiver guard of the shop-to-shop moves).  Was 21 until 2026-12-21:
#: the chain makes ~163 jars a day against ~174 sold, so a 21-day target read
#: "short by ~2,700" forever and meant nothing; 7 days is a number production
#: can actually reach.  It never caps what a branch is sent: the factory is
#: always emptied.
DEFAULT_COVER_DAYS = 7
#: The rate window, in completed days (was 56).  The rate itself comes from
#: ``services/demand_rates`` (in-stock days, cafes split out); this is the
#: window it is read over.
DEFAULT_SALES_DAYS = 28

MIN_COVER_DAYS, MAX_COVER_DAYS = 1, 90
MIN_SALES_DAYS, MAX_SALES_DAYS = 1, 365

#: Name hints used only to *guess* the factory store when neither the caller
#: nor the Company's Default Finished Goods Warehouse names one.
SOURCE_WAREHOUSE_NAME_HINTS = ("finished goods", "finished good")


def _log_failure(title: str, message: str) -> None:
	"""Log a degraded read without ever masking the failure that caused it.

	``frappe.log_error`` reads System Settings *outside* its own try block, so
	it can raise from inside an ``except`` and replace the caller's real
	traceback with its own.  Same guard as
	``services/production_planning._log_failure``.
	"""
	title = (title or "JARZ Replenishment")[:140]
	try:
		frappe.log_error(title=title, message=message)
		return
	except Exception as logging_error:
		fallback = f"{title}: {message} (log_error itself failed: {logging_error})"

	try:
		frappe.logger().error(fallback)
	except Exception:
		return


def _traceback() -> str:
	try:
		return frappe.get_traceback()
	except Exception:
		return ""


# ── Resolvers ───────────────────────────────────────────────────────────
# Everything that touches the database sits behind one of these, so the tests
# patch a single symbol instead of the world — and so the fail-soft rule is
# stated once per read rather than once per caller.


def _resolve_company(company: str | None) -> str | None:
	"""The company this plan belongs to, or ``None`` when it is ambiguous.

	``None`` is a usable answer: it simply stops filtering warehouses by
	company, which on a single-company site is the same set.
	"""
	company = (company or "").strip()
	if company:
		return company
	try:
		default = frappe.db.get_single_value("Global Defaults", "default_company")
		if default:
			return str(default)
	except Exception:
		_log_failure("JARZ Replenishment - default company read failed", _traceback())
	try:
		names = frappe.get_all("Company", pluck="name", limit=2)
		if len(names) == 1:
			return str(names[0])
	except Exception:
		_log_failure("JARZ Replenishment - company list read failed", _traceback())
	return None


def _resolve_jar_items() -> list[dict[str, Any]]:
	"""Every finished jar: the ``Small``, ``Medium`` and ``Large`` item groups.

	Restricted to the jars on purpose — a replenishment plan that also offered
	to ship flour and cream to a shop would bury the jars nobody can sell
	without.
	"""
	try:
		rows = frappe.get_all(
			"Item",
			filters={
				"item_group": ["in", list(FINISHED_GOODS_GROUPS)],
				"disabled": 0,
				"has_variants": 0,
			},
			fields=["name as item_code", "item_name", "stock_uom", "item_group"],
			order_by="item_name asc",
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Replenishment - jar catalogue read failed", _traceback())
		return []
	return [
		{
			"item_code": str(row.get("item_code")),
			"item_name": str(row.get("item_name") or row.get("item_code")),
			"stock_uom": str(row.get("stock_uom") or ""),
			# The jar size (``Small`` / ``Medium`` / ``Large``); the production round
			# picks the batch size from it.
			"item_group": str(row.get("item_group") or ""),
		}
		for row in rows or []
		if row.get("item_code")
	]


def _resolve_warehouse_rows(company: str | None) -> list[dict[str, Any]]:
	"""Every leaf warehouse of the company, with the fields the selector needs."""
	filters: dict[str, Any] = {"is_group": 0, "disabled": 0}
	if company:
		filters["company"] = company
	try:
		rows = frappe.get_all(
			"Warehouse",
			filters=filters,
			fields=["name", "warehouse_type", "is_group", "disabled"],
			order_by="name asc",
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Replenishment - warehouse read failed", _traceback())
		return []
	return [dict(row) for row in rows or []]


def _resolve_branch_labels() -> dict[str, str]:
	"""``{warehouse: branch name}`` from the enabled POS Profiles.

	The POS Profile is this app's operational branch — the same mapping
	``api/manager._resolve_pos_profile_warehouse`` uses in the other direction.
	A warehouse with no profile still appears on the plan; it just falls back to
	its own name with the company abbreviation stripped.
	"""
	try:
		rows = frappe.get_all(
			"POS Profile",
			filters={"disabled": 0},
			fields=["name", "warehouse"],
			order_by="name asc",
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Replenishment - POS Profile read failed", _traceback())
		return {}

	labels: dict[str, str] = {}
	for row in rows or []:
		warehouse = str(row.get("warehouse") or "").strip()
		if warehouse and warehouse not in labels:
			labels[warehouse] = str(row.get("name") or warehouse)
	return labels


def _resolve_source_warehouse(
	source_warehouse: str | None,
	warehouse_rows: Sequence[Mapping[str, Any]],
	company: str | None = None,
) -> str | None:
	"""The factory store: the caller's choice, then the configured one, then a guess.

	"Configured" is the **Company's** ``default_fg_warehouse``, not Manufacturing
	Settings: v16's ``set_company_wise_warehouses`` patch moved the field, and
	``get_single_value`` *raises* on a field the meta no longer has, so the old
	read failed on every call and always fell through to the name guess. Same
	read as ``_get_mfg_defaults`` in ``api/manufacturing.py``.
	"""
	chosen = (source_warehouse or "").strip()
	if chosen:
		return chosen

	configured = None
	if company:
		try:
			configured = frappe.db.get_value("Company", company, "default_fg_warehouse")
		except Exception:
			_log_failure("JARZ Replenishment - FG warehouse read failed", _traceback())
	if configured:
		return str(configured)

	# Last resort, from warehouses already in hand — never an extra query.
	for row in warehouse_rows:
		name = str(row.get("name") or "")
		if any(hint in name.lower() for hint in SOURCE_WAREHOUSE_NAME_HINTS):
			return name
	return None


def _resolve_stock(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
) -> dict[tuple[str, str], float]:
	"""ONE query: on-hand per (warehouse, item) for every branch and the source.

	Quantities come back **raw**, negatives included.  The floor belongs to the
	arithmetic in ``services/replenishment_planning``, not to the read: this
	layer must be able to report that a bin is at -55, and a read that silently
	clamped it would hide the counting error the whole screen exists to surface.
	"""
	warehouses = sorted({str(w) for w in warehouses if w})
	item_codes = sorted({str(c) for c in item_codes if c})
	if not warehouses or not item_codes:
		return {}

	try:
		rows = frappe.db.sql(
			"""
            SELECT b.warehouse AS warehouse,
                   b.item_code AS item_code,
                   SUM(b.actual_qty) AS qty
            FROM `tabBin` b
            WHERE b.warehouse IN %(warehouses)s
              AND b.item_code IN %(codes)s
            GROUP BY b.warehouse, b.item_code
            """,
			{"warehouses": warehouses, "codes": item_codes},
			as_dict=True,
		)
	except Exception:
		_log_failure(
			"JARZ Replenishment - stock read failed",
			f"warehouses={warehouses}\n{_traceback()}",
		)
		return {}

	return {
		(str(row["warehouse"]), str(row["item_code"])): plan.to_float(row.get("qty"), 0.0)
		for row in rows or []
	}


def _resolve_sales(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	sales_days: int,
) -> dict[tuple[str, str], float]:
	"""ONE query: net quantity sold per (warehouse, item) over the window.

	``Sales Invoice Item.warehouse`` is where a sale is recorded, and it is the
	only per-branch demand signal on this site — which is the whole reason this
	plan can tell Nasr city (1,466 jars a month) apart from 6th of october
	(418) instead of averaging them into one useless number.

	Submitted invoices only.  Returns are **not** excluded: a return carries a
	negative ``qty`` on a submitted invoice, so summing nets it out, and jars
	that came back are not demand that has to be re-covered.

	The window is whole completed days, ending yesterday.  Dividing today's
	part-day by a whole day would drag every rate down as the morning wears on.
	"""
	warehouses = sorted({str(w) for w in warehouses if w})
	item_codes = sorted({str(c) for c in item_codes if c})
	if not warehouses or not item_codes or sales_days <= 0:
		return {}

	try:
		today = getdate(nowdate())
		to_date = add_days(today, -1)
		from_date = add_days(today, -sales_days)
		rows = frappe.db.sql(
			"""
            SELECT sii.warehouse AS warehouse,
                   sii.item_code AS item_code,
                   SUM(sii.stock_qty) AS qty
            FROM `tabSales Invoice Item` sii
            INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
            WHERE si.docstatus = 1
              AND si.posting_date BETWEEN %(from_date)s AND %(to_date)s
              AND sii.warehouse IN %(warehouses)s
              AND sii.item_code IN %(codes)s
            GROUP BY sii.warehouse, sii.item_code
            """,
			{
				"from_date": from_date,
				"to_date": to_date,
				"warehouses": warehouses,
				"codes": item_codes,
			},
			as_dict=True,
		)
	except Exception:
		_log_failure(
			"JARZ Replenishment - sales read failed",
			f"warehouses={warehouses} days={sales_days}\n{_traceback()}",
		)
		return {}

	return {
		(str(row["warehouse"]), str(row["item_code"])): plan.to_float(row.get("qty"), 0.0)
		for row in rows or []
	}


def _generated_on() -> str:
	try:
		return str(now_datetime())
	except Exception:
		return ""


# ── Endpoint ────────────────────────────────────────────────────────────


@frappe.whitelist()
def get_branch_replenishment(
	company: str | None = None,
	source_warehouse: str | None = None,
	cover_days: Any = DEFAULT_COVER_DAYS,
	sales_days: Any = DEFAULT_SALES_DAYS,
) -> dict[str, Any]:
	"""How many of each jar the factory should send to each branch today.

	Read-only.  Nothing here inserts, submits or commits; the resulting lines
	are handed to :func:`jarz_pos.api.transfer.submit_transfer` by the caller.

	Args:
	    company: optional; defaults to the global default company.
	    source_warehouse: the factory store; defaults to the company's
	        ``default_fg_warehouse``.
	    cover_days: days of cover each branch should hold (default 7).
	    sales_days: how many completed days of sales set the rate (default 28).
	        The rate is sales / in-stock days (see ``services/demand_rates``),
	        retail plus cafe, and ``sells_per_day`` carries that planning rate.

	Returns the payload documented in ``services.replenishment_planning.build_plan``.
	When the factory store cannot be resolved the payload is well-formed and
	empty with a ``notice`` explaining why, rather than an exception — the
	screen has to render something either way.
	"""
	_ensure_transfer_access()

	cover_days = plan.coerce_days(
		cover_days, default=DEFAULT_COVER_DAYS, minimum=MIN_COVER_DAYS, maximum=MAX_COVER_DAYS
	)
	sales_days = plan.coerce_days(
		sales_days, default=DEFAULT_SALES_DAYS, minimum=MIN_SALES_DAYS, maximum=MAX_SALES_DAYS
	)

	company = _resolve_company(company)
	warehouse_rows = _resolve_warehouse_rows(company)
	source = _resolve_source_warehouse(source_warehouse, warehouse_rows, company)

	empty: dict[str, Any] = {
		"generated_on": _generated_on(),
		"company": company,
		"source_warehouse": source,
		"cover_days": cover_days,
		"sales_days": sales_days,
		"items": [],
		"branches": [],
		"source_available": {},
		"on_hand": {},
		"sold": {},
	}

	if not source:
		return plan.build_plan(
			**empty,
			notice="No factory store is configured. Set Company "
			"> Default Finished Goods Warehouse, or pass source_warehouse.",
		)

	branches = plan.select_selling_warehouses(
		warehouse_rows,
		source_warehouse=source,
		also_excluded=is_non_sellable_warehouse,
		branch_labels=_resolve_branch_labels(),
	)
	items = _resolve_jar_items()
	if not branches or not items:
		# An empty screen always says why.  "Nothing to send" and "I could not
		# read the catalogue" look identical otherwise, and the second one is
		# the failure this endpoint is most likely to hit.
		if not items:
			notice = "No finished jars found in the Small, Medium or Large item groups."
		else:
			notice = (
				f"No selling branch warehouses were found besides {source}. "
				"A branch needs a non-group, enabled warehouse of its own."
			)
		return plan.build_plan(
			**{**empty, "branches": branches, "items": items},
			notice=notice,
		)

	item_codes = [item["item_code"] for item in items]
	branch_warehouses = [entry["warehouse"] for entry in branches]

	# The two batched reads that carry the payload.
	stock = _resolve_stock([source] + branch_warehouses, item_codes)
	rates = _demand.get_demand_rates(
		branch_warehouses, item_codes, window_days=sales_days
	)
	# The old plain rate is only the fallback for when the demand read failed.
	sold = {} if rates else _resolve_sales(branch_warehouses, item_codes, sales_days)

	source_available = {code: stock.get((source, code), 0.0) for code in item_codes}
	# Jars a ship-from-factory B2B order has booked but not yet taken are on the
	# shelf yet already sold: never offer them to a branch, unless a manager
	# released that flavour because the order takes the next batch.
	source_available = _factory_fulfilment.subtract_committed(
		source_available, source, for_branch_send=True
	)
	pending_moves = _resolve_pending_moves(branch_warehouses, item_codes, source=source)
	reserved = _resolve_reserved(branch_warehouses, item_codes)

	return plan.build_plan(
		generated_on=_generated_on(),
		company=company,
		source_warehouse=source,
		cover_days=cover_days,
		sales_days=sales_days,
		items=items,
		branches=branches,
		source_available=source_available,
		on_hand=stock,
		sold=sold,
		pending_moves=pending_moves,
		reserved=reserved,
		rates=rates or None,
	)


@frappe.whitelist()
def get_factory_order_holds() -> dict[str, Any]:
	"""Booked factory orders still waiting, and which flavours are kept for them."""
	_ensure_transfer_access()
	codes = [item["item_code"] for item in _resolve_jar_items()]
	return {"orders": _factory_holds.list_orders(codes)}


@frappe.whitelist(methods=["POST"])
def set_factory_order_hold(
	invoice: str, item_code: str, keep: Any = 1, keep_qty: Any = None
) -> dict[str, Any]:
	"""How many jars of one flavour stay at the factory for its order.

	``keep`` 1 holds them all. With ``keep`` 0, ``keep_qty`` stay (none when it is
	not sent, as older app versions do) and the branches may have the rest.
	"""
	_ensure_transfer_access()
	codes = [item["item_code"] for item in _resolve_jar_items()]
	kept = None if cint(keep) else flt(keep_qty)
	_factory_holds.set_keep(str(invoice), str(item_code), kept, codes)
	return {"orders": _factory_holds.list_orders(codes)}


# ── Send history ────────────────────────────────────────────────────────
# What left the factory for each branch, recently: handovers (any status) plus
# direct Material Transfers that no handover owns.  Pure shaping helpers sit at
# module level so they are unit-testable without a site.

DEFAULT_HISTORY_DAYS, MIN_HISTORY_DAYS, MAX_HISTORY_DAYS = 14, 1, 90
DEFAULT_HISTORY_LIMIT, MIN_HISTORY_LIMIT, MAX_HISTORY_LIMIT = 200, 1, 300

HANDOVER_STATUS_MAP = {
	"pending": "pending",
	"confirmed": "received",
	"rejected": "rejected",
	"cancelled": "cancelled",
}


def _clamp_int(value: Any, default: int, minimum: int, maximum: int) -> int:
	try:
		number = int(float(value))
	except (TypeError, ValueError):
		number = default
	return max(minimum, min(maximum, number))


def map_handover_status(status: Any) -> str:
	"""Pending/Confirmed/Rejected/Cancelled -> pending/received/rejected/cancelled."""
	key = str(status or "").strip().lower()
	return HANDOVER_STATUS_MAP.get(key, key or "pending")


def parse_carton_plan(raw: Any) -> dict[str, int]:
	"""``{"cartons", "large", "b2b"}`` from the carton_plan JSON; zeros when missing or invalid."""
	import json

	out = {"cartons": 0, "large": 0, "b2b": 0}
	if not raw:
		return out
	try:
		data = json.loads(raw) if isinstance(raw, str) else raw
	except (TypeError, ValueError):
		return out
	if not isinstance(data, Mapping):
		return out
	for key, source in (("cartons", "total_cartons"), ("large", "large"), ("b2b", "b2b")):
		try:
			out[key] = int(float(data.get(source) or 0))
		except (TypeError, ValueError):
			out[key] = 0
	return out


def _iso(value: Any) -> str | None:
	if value is None or value == "":
		return None
	if hasattr(value, "replace") and hasattr(value, "isoformat"):
		try:
			return value.replace(microsecond=0).isoformat()
		except TypeError:
			return value.isoformat()
	return str(value)


def _posting_datetime(posting_date: Any, posting_time: Any) -> str | None:
	"""``posting_date`` + ``posting_time`` (a timedelta, time or string) as ISO."""
	from datetime import datetime, time, timedelta

	if not posting_date:
		return None
	day = getdate(posting_date)
	moment = time(0, 0, 0)
	if isinstance(posting_time, timedelta):
		seconds = int(posting_time.total_seconds()) % 86400
		moment = time(seconds // 3600, (seconds % 3600) // 60, seconds % 60)
	elif isinstance(posting_time, time):
		moment = posting_time.replace(microsecond=0)
	elif posting_time:
		try:
			parts = [int(float(p)) for p in str(posting_time).split(".")[0].split(":")]
			parts += [0] * (3 - len(parts))
			moment = time(parts[0], parts[1], parts[2])
		except (TypeError, ValueError):
			pass
	return datetime.combine(day, moment).isoformat()


def _qty(value: Any) -> float:
	try:
		return float(value or 0)
	except (TypeError, ValueError):
		return 0.0


def shape_handover_send(
	row: Mapping[str, Any],
	lines: Sequence[Mapping[str, Any]],
	branch_labels: Mapping[str, str],
	user_names: Mapping[str, str],
) -> dict[str, Any]:
	"""One send row from a Jarz Stock Handover and its item lines."""
	status = map_handover_status(row.get("status"))
	received = status == "received"
	changed = bool(row.get("was_changed"))
	items = []
	total_sent = 0.0
	total_received = 0.0
	for line in lines:
		final = _qty(line.get("qty"))
		# Old rows have no declared_qty (0/None): the agreed qty is what was sent.
		sent = _qty(line.get("declared_qty")) or final
		if sent != final:
			changed = True
		total_sent += sent
		total_received += final
		items.append(
			{
				"item_code": line.get("item_code"),
				"item_name": line.get("item_name") or line.get("item_code"),
				"sent_qty": sent,
				"received_qty": final if received else None,
			}
		)
	items.sort(key=lambda i: str(i["item_name"] or "").lower())

	closed_at = closed_by = None
	if status == "received":
		closed_at, closed_by = row.get("confirmed_at"), row.get("confirmed_by")
	elif status == "rejected":
		closed_at, closed_by = row.get("rejected_at"), row.get("rejected_by")
	elif status == "cancelled":
		closed_at, closed_by = row.get("cancelled_at"), row.get("cancelled_by")

	to_wh = row.get("to_warehouse") or row.get("intended_to_warehouse")
	sent_by = row.get("declared_by")
	plan_counts = parse_carton_plan(row.get("carton_plan"))
	return {
		"name": row.get("name"),
		"kind": "handover",
		"status": status,
		"to_warehouse": to_wh,
		"branch_label": branch_labels.get(to_wh) or to_wh,
		"sent_at": _iso(row.get("declared_at")),
		"sent_by": sent_by,
		"sent_by_name": user_names.get(sent_by) or sent_by,
		"closed_at": _iso(closed_at),
		"closed_by": closed_by or None,
		"closed_by_name": (user_names.get(closed_by) or closed_by) if closed_by else None,
		"reject_reason": (row.get("reject_reason") or None) if status == "rejected" else None,
		"was_changed": changed,
		"total_sent": total_sent,
		"total_received": total_received if received else None,
		**plan_counts,
		"items": items,
	}


def shape_direct_send(
	entry: Mapping[str, Any],
	source: str,
	lines: Sequence[Mapping[str, Any]],
	branch_labels: Mapping[str, str],
	user_names: Mapping[str, str],
) -> dict[str, Any] | None:
	"""One send row from a direct Material Transfer, or ``None`` if it is not a send out of ``source``."""
	out_lines = [ln for ln in lines if ln.get("s_warehouse") == source]
	if not out_lines:
		return None
	# Header-less entries only count when every line leaves the source.
	if entry.get("from_warehouse") != source and len(out_lines) != len(lines):
		return None
	target = entry.get("to_warehouse")
	if not target:
		target = next((ln.get("t_warehouse") for ln in out_lines if ln.get("t_warehouse")), None)
	if not target or target == source:
		return None
	items = [
		{
			"item_code": ln.get("item_code"),
			"item_name": ln.get("item_name") or ln.get("item_code"),
			"sent_qty": _qty(ln.get("qty")),
			"received_qty": None,
		}
		for ln in out_lines
	]
	items.sort(key=lambda i: str(i["item_name"] or "").lower())
	owner = entry.get("owner")
	return {
		"name": entry.get("name"),
		"kind": "direct",
		"status": "direct",
		"to_warehouse": target,
		"branch_label": branch_labels.get(target) or target,
		"sent_at": _posting_datetime(entry.get("posting_date"), entry.get("posting_time"))
		or _iso(entry.get("creation")),
		"sent_by": owner,
		"sent_by_name": user_names.get(owner) or owner,
		"closed_at": None,
		"closed_by": None,
		"closed_by_name": None,
		"reject_reason": None,
		"was_changed": False,
		"total_sent": sum(i["sent_qty"] for i in items),
		"total_received": None,
		"cartons": 0,
		"large": 0,
		"b2b": 0,
		"items": items,
	}


def _resolve_history_handovers(source: str, since: Any) -> tuple[list[dict], dict[str, list[dict]]]:
	try:
		rows = frappe.get_all(
			"Jarz Stock Handover",
			filters={"from_warehouse": source, "declared_at": [">=", since]},
			fields=[
				"name", "status", "kind", "from_warehouse", "to_warehouse",
				"intended_to_warehouse", "declared_by", "declared_at", "confirmed_by",
				"confirmed_at", "rejected_by", "rejected_at", "reject_reason",
				"cancelled_by", "cancelled_at", "was_changed", "carton_plan",
				"stock_entry", "transit_entry",
			],
			order_by="declared_at desc",
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Send history - handover read failed", _traceback())
		return [], {}
	rows = [dict(r) for r in rows or []]
	by_parent: dict[str, list[dict]] = {}
	if rows:
		try:
			lines = frappe.get_all(
				"Jarz Stock Handover Item",
				filters={"parent": ["in", [r["name"] for r in rows]]},
				fields=["parent", "item_code", "item_name", "qty", "declared_qty"],
				parent_doctype="Jarz Stock Handover",
				limit_page_length=0,
			)
		except Exception:
			_log_failure("JARZ Send history - handover item read failed", _traceback())
			lines = []
		for line in lines or []:
			by_parent.setdefault(line.get("parent"), []).append(dict(line))
	return rows, by_parent


def _resolve_history_direct(
	source: str, since: Any, owned: set[str]
) -> tuple[list[dict], dict[str, list[dict]]]:
	try:
		parent_rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"s_warehouse": source, "docstatus": 1, "creation": [">=", since]},
			fields=["parent"],
			parent_doctype="Stock Entry",
			limit_page_length=0,
		)
		line_parents = sorted({r.get("parent") for r in parent_rows or [] if r.get("parent")})
		or_filters: list[Any] = [["from_warehouse", "=", source]]
		if line_parents:
			or_filters.append(["name", "in", line_parents])
		entries = frappe.get_all(
			"Stock Entry",
			filters={
				"docstatus": 1,
				"stock_entry_type": "Material Transfer",
				"creation": [">=", since],
			},
			or_filters=or_filters,
			fields=[
				"name", "owner", "creation", "posting_date", "posting_time",
				"from_warehouse", "to_warehouse",
			],
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Send history - stock entry read failed", _traceback())
		return [], {}
	entries = [dict(e) for e in entries or [] if e.get("name") not in owned]
	if entries:
		# A handover declared before the window but confirmed inside it owns an
		# entry the window's handover read never saw: look its owner up directly.
		names = [e["name"] for e in entries]
		try:
			owners = frappe.get_all(
				"Jarz Stock Handover",
				or_filters=[["stock_entry", "in", names], ["transit_entry", "in", names]],
				fields=["stock_entry", "transit_entry"],
				limit_page_length=0,
			)
		except Exception:
			_log_failure("JARZ Send history - handover owner read failed", _traceback())
			owners = []
		for row in owners or []:
			owned.update(v for v in (row.get("stock_entry"), row.get("transit_entry")) if v)
		entries = [e for e in entries if e["name"] not in owned]
	by_parent: dict[str, list[dict]] = {}
	if entries:
		try:
			lines = frappe.get_all(
				"Stock Entry Detail",
				filters={"parent": ["in", [e["name"] for e in entries]]},
				fields=["parent", "item_code", "item_name", "qty", "s_warehouse", "t_warehouse"],
				parent_doctype="Stock Entry",
				limit_page_length=0,
			)
		except Exception:
			_log_failure("JARZ Send history - stock entry line read failed", _traceback())
			lines = []
		for line in lines or []:
			by_parent.setdefault(line.get("parent"), []).append(dict(line))
	return entries, by_parent


def _resolve_user_names(users: Sequence[str]) -> dict[str, str]:
	users = sorted({u for u in users if u})
	if not users:
		return {}
	try:
		rows = frappe.get_all(
			"User",
			filters={"name": ["in", users]},
			fields=["name", "full_name"],
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Send history - user name read failed", _traceback())
		return {}
	return {r.get("name"): r.get("full_name") for r in rows or [] if r.get("full_name")}


@frappe.whitelist()
def get_send_history(
	company: str | None = None,
	source_warehouse: str | None = None,
	days: Any = DEFAULT_HISTORY_DAYS,
	limit: Any = DEFAULT_HISTORY_LIMIT,
) -> dict[str, Any]:
	"""What left the factory for each branch in the last ``days`` days, newest first.

	Read-only.  Handovers of any status, plus direct Material Transfers that no
	handover owns (its ``stock_entry`` / ``transit_entry``).  ``days`` is clamped
	to 1..90 and ``limit`` to 1..300.
	"""
	_ensure_transfer_access()

	days = _clamp_int(days, DEFAULT_HISTORY_DAYS, MIN_HISTORY_DAYS, MAX_HISTORY_DAYS)
	limit = _clamp_int(limit, DEFAULT_HISTORY_LIMIT, MIN_HISTORY_LIMIT, MAX_HISTORY_LIMIT)

	company = _resolve_company(company)
	warehouse_rows = _resolve_warehouse_rows(company)
	source = _resolve_source_warehouse(source_warehouse, warehouse_rows, company)
	if not source:
		return {"source_warehouse": None, "days": days, "sends": []}

	since = add_days(now_datetime(), -days)
	handovers, handover_lines = _resolve_history_handovers(source, since)
	owned: set[str] = set()
	for row in handovers:
		for key in ("stock_entry", "transit_entry"):
			if row.get(key):
				owned.add(row[key])
	entries, entry_lines = _resolve_history_direct(source, since, owned)

	users: list[str] = []
	for row in handovers:
		users += [
			row.get("declared_by"), row.get("confirmed_by"),
			row.get("rejected_by"), row.get("cancelled_by"),
		]
	users += [e.get("owner") for e in entries]
	user_names = _resolve_user_names(users)
	labels = _resolve_branch_labels()
	# Direct transfers count only when they went to a selling branch: the
	# factory also moves stock to its own stores, and that is not a send.
	branch_warehouses = {
		entry["warehouse"]
		for entry in plan.select_selling_warehouses(
			warehouse_rows,
			source_warehouse=source,
			also_excluded=is_non_sellable_warehouse,
			branch_labels=labels,
		)
	}

	sends = [
		shape_handover_send(r, handover_lines.get(r["name"], []), labels, user_names)
		for r in handovers
	]
	for entry in entries:
		shaped = shape_direct_send(entry, source, entry_lines.get(entry["name"], []), labels, user_names)
		if shaped and shaped["to_warehouse"] in branch_warehouses:
			sends.append(shaped)
	sends.sort(key=lambda s: s.get("sent_at") or "", reverse=True)
	return {"source_warehouse": source, "days": days, "sends": sends[:limit]}


#: How far back an invoice still waiting for its Delivery Note is counted as
#: holding jars.  Older ones are stuck paperwork, not a jar on the shelf.
RESERVED_LOOKBACK_DAYS = 30


def _resolve_reserved(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
) -> dict[tuple[str, str], float]:
	"""ONE query: jars sold but still in the Bin, per (warehouse, item).

	POS invoices here are ``update_stock=0``; the jar leaves the Bin only when
	the Delivery Note posts at dispatch.  Until then the Bin counts a jar that
	already belongs to a customer, so the plan read the branch as holding more
	than it can sell (2026-11-21: 39 jars at Nasr city, 38 at 6th of october).

	A line counts while its invoice is submitted, not a return, not cancelled
	on the Kanban, inside :data:`RESERVED_LOOKBACK_DAYS`, and no submitted
	Delivery Note line points at it (``si_detail``).  Fails soft to "nothing
	reserved", which is the old behaviour.
	"""
	warehouses = sorted({str(w) for w in warehouses if w})
	item_codes = sorted({str(c) for c in item_codes if c})
	if not warehouses or not item_codes:
		return {}

	try:
		state_clause = ""
		if frappe.db.has_column("Sales Invoice", "custom_sales_invoice_state"):
			state_clause = (
				"AND IFNULL(si.custom_sales_invoice_state, '') NOT IN ('Cancelled', 'Returned')"
			)
		rows = frappe.db.sql(
			f"""
            SELECT sii.warehouse AS warehouse,
                   sii.item_code AS item_code,
                   SUM(sii.stock_qty) AS qty
            FROM `tabSales Invoice Item` sii
            INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
            WHERE si.docstatus = 1
              AND si.is_return = 0
              AND IFNULL(si.update_stock, 0) = 0
              AND si.posting_date >= %(from_date)s
              AND sii.warehouse IN %(warehouses)s
              AND sii.item_code IN %(codes)s
              {state_clause}
              AND NOT EXISTS (
                  SELECT 1
                  FROM `tabDelivery Note Item` dni
                  INNER JOIN `tabDelivery Note` dn ON dn.name = dni.parent
                  WHERE dn.docstatus = 1 AND dni.si_detail = sii.name
              )
            GROUP BY sii.warehouse, sii.item_code
            """,
			{
				"from_date": add_days(getdate(nowdate()), -RESERVED_LOOKBACK_DAYS),
				"warehouses": warehouses,
				"codes": item_codes,
			},
			as_dict=True,
		)
	except Exception:
		_log_failure(
			"JARZ Replenishment - reserved read failed",
			f"warehouses={warehouses}\n{_traceback()}",
		)
		return {}

	return {
		(str(row["warehouse"]), str(row["item_code"])): plan.to_float(row.get("qty"), 0.0)
		for row in rows or []
		if plan.to_float(row.get("qty"), 0.0) > 0
	}


#: Stands in for the sender of a pending handover whose jars have already
#: left the sender's Bin (a receipt against a transit send): they must not come
#: off anyone's free stock again, but they are still on their way to the branch.
PENDING_IN_TRANSIT = "__in_transit__"
#: Stands in for the receiver of a pending send that names nobody yet (a legacy
#: Dispatch): it still holds the sender's Bin but is owed to no branch.
PENDING_UNASSIGNED = "__unassigned__"


def _resolve_pending_moves(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	source: str | None = None,
) -> dict[tuple[str, str, str], float]:
	"""ONE query: jars on pending handovers into, or out of, a branch or the factory.

	A pending Jarz Stock Handover moves no stock, so the Bins alone would keep
	suggesting a move that has already been asked for.  Covers branch-to-branch
	handovers and, when ``source`` is given, the factory's own sends: until a
	branch confirms (Dokki took ten hours on 2026-11-30) those jars still sit in
	the factory Bin, and without this the board offered them again.

	Which handover holds whose Bin is decided once, by
	``services.stock_handover.pending_promises`` -- the same reader
	``submit_transfer`` refuses an over-send with, so the board never pre-fills
	jars the server then refuses.  Keyed ``(from_warehouse, to_warehouse,
	item_code)``, with :data:`PENDING_IN_TRANSIT` / :data:`PENDING_UNASSIGNED`
	for a side that holds or is owed nothing.  A failed read degrades to
	"nothing pending" rather than hiding the whole screen.
	"""
	warehouses = sorted({str(w) for w in warehouses if w})
	item_codes = sorted({str(c) for c in item_codes if c})
	if not warehouses or not item_codes:
		return {}
	senders = sorted(set(warehouses) | ({str(source)} if source else set()))

	try:
		# Imported here: the service imports ``api.transfer``, which is fine,
		# but keeping the endpoint module importable without it is cheaper.
		from jarz_pos.services import stock_handover as handover_service

		promises = handover_service.pending_promises(senders, warehouses, item_codes)
	except Exception:
		_log_failure(
			"JARZ Replenishment - pending handover read failed",
			f"warehouses={warehouses}\n{_traceback()}",
		)
		return {}

	out: dict[tuple[str, str, str], float] = {}
	for promise in promises or []:
		key = (
			str(promise.get("from") or PENDING_IN_TRANSIT),
			str(promise.get("to") or PENDING_UNASSIGNED),
			str(promise.get("item_code")),
		)
		out[key] = out.get(key, 0.0) + plan.to_float(promise.get("qty"), 0.0)
	return out


# ── Production round resolvers ──────────────────────────────────────────
# Each takes a ``notices`` list and appends one plain-English line when its
# read fails, so a degraded round says what it could not see.

#: Guard on the BOM walk.  Real trees here are 2-3 levels deep.
MAX_BOM_LEVELS = 12


def _unique(values: Any) -> list[str]:
	return sorted({str(v) for v in values or [] if v})


def _resolve_weekly_sales(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	from_date: Any,
	to_date: Any,
	notices: list[str],
) -> dict[tuple[str, str], dict[int, float]]:
	"""ONE query: net qty sold per (warehouse, item, week) over the window.

	Week 0 is the 7 days ending ``to_date`` (yesterday).  Submitted invoices
	only, returns included so they net — same rule as :func:`_resolve_sales`.
	"""
	warehouses = _unique(warehouses)
	item_codes = _unique(item_codes)
	if not warehouses or not item_codes:
		return {}

	try:
		rows = frappe.db.sql(
			"""
            SELECT sii.warehouse AS warehouse,
                   sii.item_code AS item_code,
                   FLOOR(DATEDIFF(%(to_date)s, si.posting_date) / 7) AS week,
                   SUM(sii.stock_qty) AS qty
            FROM `tabSales Invoice Item` sii
            INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
            WHERE si.docstatus = 1
              AND si.posting_date BETWEEN %(from_date)s AND %(to_date)s
              AND sii.warehouse IN %(warehouses)s
              AND sii.item_code IN %(codes)s
            GROUP BY sii.warehouse, sii.item_code, week
            """,
			{
				"from_date": from_date,
				"to_date": to_date,
				"warehouses": warehouses,
				"codes": item_codes,
			},
			as_dict=True,
		)
	except Exception:
		_log_failure("JARZ Production Round - weekly sales read failed", _traceback())
		notices.append("Sales history could not be read; every jar shows as not selling.")
		return {}

	out: dict[tuple[str, str], dict[int, float]] = {}
	for row in rows or []:
		try:
			week = int(plan.to_float(row.get("week"), -1))
		except (TypeError, ValueError):
			continue
		key = (str(row.get("warehouse")), str(row.get("item_code")))
		bucket = out.setdefault(key, {})
		bucket[week] = bucket.get(week, 0.0) + plan.to_float(row.get("qty"), 0.0)
	return out


def _resolve_bom_tree(
	item_codes: Sequence[str],
	notices: list[str],
) -> dict[str, dict[str, Any]]:
	"""Every item's chosen BOM, walked down level by level.

	Two queries per level (headers, then lines) — never one per item.  The
	walk stops when a level finds no new item with a BOM.  Returns
	``{item_code: {"name", "quantity", "lines": [...]}}``.
	"""
	boms: dict[str, dict[str, Any]] = {}
	probed: set = set()
	frontier = set(_unique(item_codes))

	for _level in range(MAX_BOM_LEVELS):
		frontier -= probed
		if not frontier:
			break
		probed |= frontier
		try:
			header_rows = frappe.db.sql(
				"""
                SELECT b.name AS name, b.item AS item, b.quantity AS quantity,
                       b.is_default AS is_default, i.default_bom AS default_bom
                FROM `tabBOM` b
                INNER JOIN `tabItem` i ON i.name = b.item
                WHERE b.item IN %(codes)s
                  AND b.docstatus = 1
                  AND b.is_active = 1
                """,
				{"codes": sorted(frontier)},
				as_dict=True,
			)
			headers = round_plan.pick_default_boms(header_rows or [])
			if not headers:
				break
			line_rows = frappe.db.sql(
				"""
                SELECT bi.parent AS parent, bi.item_code AS item_code,
                       bi.stock_qty AS stock_qty, bi.stock_uom AS stock_uom,
                       bi.do_not_explode AS do_not_explode, bi.idx AS idx
                FROM `tabBOM Item` bi
                WHERE bi.parenttype = 'BOM'
                  AND bi.parent IN %(boms)s
                ORDER BY bi.parent, bi.idx
                """,
				{"boms": sorted({h["name"] for h in headers.values()})},
				as_dict=True,
			)
		except Exception:
			_log_failure("JARZ Production Round - BOM read failed", _traceback())
			notices.append("Some BOMs could not be read; materials and bases may be incomplete.")
			break

		lines_by_bom: dict[str, list[dict[str, Any]]] = {}
		for row in line_rows or []:
			lines_by_bom.setdefault(str(row.get("parent")), []).append(
				{
					"item_code": str(row.get("item_code") or ""),
					"stock_qty": plan.to_float(row.get("stock_qty"), 0.0),
					"stock_uom": str(row.get("stock_uom") or ""),
					"do_not_explode": int(plan.to_float(row.get("do_not_explode"), 0.0)),
				}
			)

		next_frontier: set = set()
		for item, header in headers.items():
			lines = lines_by_bom.get(header["name"], [])
			boms[item] = {"name": header["name"], "quantity": header["quantity"], "lines": lines}
			next_frontier.update(line["item_code"] for line in lines if line["item_code"])
		frontier = next_frontier
	else:
		if frontier - probed:
			notices.append(f"BOM tree deeper than {MAX_BOM_LEVELS} levels; the rest was not read.")

	return boms


def _resolve_item_alternatives(
	item_codes: Sequence[str],
	notices: list[str],
) -> list[dict[str, Any]]:
	"""ONE query: ``Item Alternative`` rows touching any of these items."""
	item_codes = _unique(item_codes)
	if not item_codes:
		return []
	try:
		rows = frappe.db.sql(
			"""
            SELECT ia.item_code AS item_code,
                   ia.alternative_item_code AS alternative_item_code,
                   ia.two_way AS two_way
            FROM `tabItem Alternative` ia
            WHERE ia.item_code IN %(codes)s
               OR (ia.two_way = 1 AND ia.alternative_item_code IN %(codes)s)
            """,
			{"codes": item_codes},
			as_dict=True,
		)
	except Exception:
		_log_failure("JARZ Production Round - item alternative read failed", _traceback())
		notices.append("Item alternatives could not be read; substitutes are not counted.")
		return []
	return [dict(row) for row in rows or []]


def _resolve_material_stock(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	notices: list[str],
) -> dict[str, float]:
	"""ONE query: on-hand per item summed over the given (factory-side) warehouses.

	Each bin is floored at zero BEFORE summing: a negative bin in one store is
	a counting error there, and summing it raw would cancel real stock in
	another store and invent a shortage.
	"""
	warehouses = _unique(warehouses)
	item_codes = _unique(item_codes)
	if not warehouses or not item_codes:
		return {}
	try:
		rows = frappe.db.sql(
			"""
            SELECT b.item_code AS item_code, SUM(GREATEST(b.actual_qty, 0)) AS qty
            FROM `tabBin` b
            WHERE b.warehouse IN %(warehouses)s
              AND b.item_code IN %(codes)s
            GROUP BY b.item_code
            """,
			{"warehouses": warehouses, "codes": item_codes},
			as_dict=True,
		)
	except Exception:
		_log_failure("JARZ Production Round - material stock read failed", _traceback())
		notices.append("Factory material stock could not be read; everything shows as missing.")
		return {}
	return {str(row["item_code"]): plan.to_float(row.get("qty"), 0.0) for row in rows or []}


def _resolve_item_meta(
	item_codes: Sequence[str],
	notices: list[str],
) -> dict[str, dict[str, Any]]:
	"""Name, group and stock unit for every component, plus whether that unit
	only comes whole (``UOM.must_be_whole_number``) — two fixed-cost reads."""
	item_codes = _unique(item_codes)
	if not item_codes:
		return {}
	try:
		rows = frappe.get_all(
			"Item",
			filters={"name": ["in", item_codes]},
			fields=["name", "item_name", "item_group", "stock_uom", "is_stock_item"],
			limit_page_length=0,
		)
	except Exception:
		_log_failure("JARZ Production Round - item read failed", _traceback())
		notices.append("Item names could not be read; codes are shown instead.")
		return {}
	whole: set = set()
	try:
		whole = set(
			frappe.get_all("UOM", filters={"must_be_whole_number": 1}, pluck="name", limit_page_length=0)
			or []
		)
	except Exception:
		_log_failure("JARZ Production Round - UOM read failed", _traceback())
	return {
		str(row.get("name")): {
			"item_name": str(row.get("item_name") or row.get("name")),
			"item_group": str(row.get("item_group") or ""),
			"stock_uom": str(row.get("stock_uom") or ""),
			"whole_number": str(row.get("stock_uom") or "") in whole,
			"is_stock_item": bool(int(plan.to_float(row.get("is_stock_item"), 1.0))),
		}
		for row in rows or []
		if row.get("name")
	}


# ── Production round endpoint ───────────────────────────────────────────


@frappe.whitelist()
def get_production_round(
	company: str | None = None,
	cycle_days: Any = round_plan.DEFAULT_CYCLE_DAYS,
	backup_days: Any = round_plan.DEFAULT_BACKUP_DAYS,
	sales_weeks: Any = round_plan.DEFAULT_SALES_WEEKS,
	batch_medium: Any = round_plan.DEFAULT_BATCH_MEDIUM,
	batch_large: Any = round_plan.DEFAULT_BATCH_LARGE,
	# Last, not first, so a caller passing the older arguments positionally
	# still lands them on the right parameter.
	batch_small: Any = round_plan.DEFAULT_BATCH_SMALL,
) -> dict[str, Any]:
	"""How many batches of every jar to make now, and what that needs.

	Read-only.  Each branch holds ``cycle_days + backup_days`` of its own
	weekly sales (more for a volatile jar); the factory makes, in quarter
	batches, what the branches need beyond what the factory store holds.  The
	BOM explosion then lists the bases/mixes to make first and the raw
	materials and packaging that are short.

	Payload documented in ``services.production_round_planning.build_production_round``
	and ``.scratch/production-round/CONTRACT.md``.
	"""
	_ensure_production_view_access()

	params = round_plan.coerce_parameters(
		cycle_days=cycle_days,
		backup_days=backup_days,
		sales_weeks=sales_weeks,
		batch_medium=batch_medium,
		batch_large=batch_large,
		batch_small=batch_small,
	)
	notices: list[str] = []

	company = _resolve_company(company)
	warehouse_rows = _resolve_warehouse_rows(company)
	source = _resolve_source_warehouse(None, warehouse_rows, company)
	if not source:
		notices.append(
			"No factory store is configured (Company > Default Finished Goods "
			"Warehouse); factory jar stock is counted as zero."
		)

	branches = plan.select_selling_warehouses(
		warehouse_rows,
		source_warehouse=source,
		also_excluded=is_non_sellable_warehouse,
		branch_labels=_resolve_branch_labels(),
	)
	items = _resolve_jar_items()
	if not items:
		notices.append("No finished jars found in the Small, Medium or Large item groups.")
	if not branches:
		notices.append("No selling branch warehouses were found; nothing sells, so nothing is made.")

	today = getdate(nowdate())
	sales_from, sales_to = round_plan.sales_window(today, params["sales_weeks"])

	item_codes = [item["item_code"] for item in items]
	branch_warehouses = [entry["warehouse"] for entry in branches]

	stock = _resolve_stock(([source] if source else []) + branch_warehouses, item_codes)
	# Per-branch planning rates (in-stock days, cafes split, one-offs out); the
	# weekly series is only read when that read fails.
	rates = _demand.get_demand_rates(branch_warehouses, item_codes)
	if rates:
		weekly = {}
	else:
		notices.append("Demand rates could not be read; using the 8-week sales average.")
		weekly = _resolve_weekly_sales(branch_warehouses, item_codes, sales_from, sales_to, notices)
	factory_stock = {code: stock.get((source, code), 0.0) for code in item_codes} if source else {}
	# Booked ship-from-factory orders hold part of that shelf already; the round
	# must make enough to cover them AND the branches.
	factory_stock = _factory_fulfilment.subtract_committed(factory_stock, source)

	boms = _resolve_bom_tree(item_codes, notices)
	components = set(boms)
	for bom in boms.values():
		components.update(line["item_code"] for line in bom.get("lines") or [] if line.get("item_code"))
	alternatives = round_plan.alternatives_map(_resolve_item_alternatives(sorted(components), notices))
	stock_codes = set(components)
	for alts in alternatives.values():
		stock_codes.update(alts)

	# Material stock: every factory-side warehouse — not the selling branches,
	# not WIP / Rejected (already inside a Work Order or scrapped).
	branch_set = set(branch_warehouses)
	material_warehouses = [
		str(row.get("name"))
		for row in warehouse_rows
		if row.get("name")
		and str(row.get("name")) not in branch_set
		and not is_non_sellable_warehouse(row.get("name"), row.get("warehouse_type"))
	]
	material_stock = _resolve_material_stock(material_warehouses, sorted(stock_codes), notices)
	item_meta = _resolve_item_meta(sorted(stock_codes), notices)

	return round_plan.build_production_round(
		generated_on=_generated_on()[:19],
		company=company,
		source_warehouse=source,
		cycle_days=params["cycle_days"],
		backup_days=params["backup_days"],
		sales_weeks=params["sales_weeks"],
		sales_from=sales_from.isoformat(),
		sales_to=sales_to.isoformat(),
		batch_sizes={
			"Small": params["batch_small"],
			"Medium": params["batch_medium"],
			"Large": params["batch_large"],
		},
		items=items,
		branches=branches,
		weekly_sales=weekly,
		demand_rates=rates,
		branch_stock=stock,
		factory_stock=factory_stock,
		boms=boms,
		material_stock=material_stock,
		alternatives=alternatives,
		item_meta=item_meta,
		notices=notices,
	)
