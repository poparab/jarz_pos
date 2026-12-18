"""Shift-close gates: what a branch must clear before its shift can close.

Three jobs live here, all about the same five kinds of "open item":

``negative_stock``    a Bin in the branch warehouse below zero (packaging in
                      ``BRANCH_STOCK.NON_BLOCKING_GROUPS`` only reminds, never
                      blocks; ``BRANCH_STOCK.UNTRACKED_ITEMS`` are ignored)
``stock_movements``   a Jarz Stock Handover still Pending for the branch warehouse
``drawer_expenses``   a Jarz Expense Request still waiting for approval
``payment_receipts``  a POS Payment Receipt still Unconfirmed
``online_payments``   a submitted invoice still "Awaiting Payment"

1. :func:`collect_close_blockers` -- the single source of truth. Called by
   ``api.shift`` (summary screen, ``end_shift``, ``force_close_shift``) and by the
   reminder job, so it is a handful of indexed queries and never loads a document.
2. Recipients and pushes for the four events this feature raises (a dispatch that
   went out against negative stock, a force-close over open items, the hourly
   negative-stock nudge, the pre-close countdown).
3. :func:`run_reminders` -- scheduler entry (every 10 minutes), never raises.

One carve-out (Dokki, 2026-12-09): an online order (InstaPay / Wallet) that went
Out for Delivery DURING the shift being closed and is still "Awaiting Payment"
does not hold that close. Its money can only be confirmed by the customer's
screenshot plus a manager checking the bank -- nothing the closer can do at
01:00 with the courier on the road. It is listed under ``carried`` instead,
recorded on the shift, and pushed to the managers. It carries ONCE: the next
shift did not dispatch it, so it blocks that shift's close like any other item.

A manager can also ALLOW one open shift to close over its open items (Shift
Monitor, :func:`grant_close_allowance`). The allowance is a snapshot of the items
open at that moment, stored on the POS Opening Entry; the opener then closes as
usual. Anything that opens after the snapshot still blocks.

The emergency switch is ``Jarz POS Settings.disable_shift_close_gates``. It is read
through ``single_flag`` so that "never written" means blocking ON: a Single ignores
the default of a Check field added after the row was created.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime

from jarz_pos.constants import BRANCH_STOCK, ROLES, STATUS, TIMING_MODES
from jarz_pos.utils.settings_utils import single_flag

SETTINGS = "Jarz POS Settings"
SWITCH_FIELD = "disable_shift_close_gates"
OWNER_TABLE = "Jarz Weekly Count Approver"
OWNER_FIELD = "owner_alert_recipients"

#: Hard cap per category so one runaway backlog cannot make the summary screen heavy.
ITEM_LIMIT = 100

CATEGORY_KEYS = (
	"negative_stock",
	"stock_movements",
	"drawer_expenses",
	"payment_receipts",
	"online_payments",
	"undelivered_orders",
)

#: English label (for the refusal text and the audit comment) and Arabic (for pushes).
CATEGORY_LABELS = {
	"negative_stock": ("Negative stock", "مخزون سالب"),
	"stock_movements": ("Stock movements", "حركات مخزون"),
	"drawer_expenses": ("Drawer expenses", "مصروفات الدرج"),
	"payment_receipts": ("Payment receipts", "إيصالات الدفع"),
	"online_payments": ("Online payments", "مدفوعات إلكترونية"),
	"undelivered_orders": ("Undelivered orders", "طلبات لم تُسلَّم"),
}

SHORTAGE_CAUSES = ("received_not_entered", "count_wrong", "other")
SHORTAGE_CAUSE_LEGACY = "legacy"
_CAUSE_LABELS_AR = {
	"received_not_entered": "وصل المخزون ولم يُسجَّل بعد",
	"count_wrong": "الجرد في النظام غير صحيح",
	"other": "أخرى",
	SHORTAGE_CAUSE_LEGACY: "غير محدد",
}

NEG_REMINDER_TTL_SECONDS = 3600
CLOSE_REMINDER_TTL_SECONDS = 36 * 3600
CACHE_PREFIX = "jarz_shift_close_gates"

PRE_CLOSE_EARLY = timedelta(hours=2)
PRE_CLOSE_FINAL = timedelta(minutes=30)

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _safe_log(title: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), title, defer_insert=True)
	except Exception:
		pass


def _iso(value: Any) -> str | None:
	if value in (None, ""):
		return None
	try:
		if isinstance(value, datetime):
			return value.isoformat()
		if isinstance(value, date):
			return datetime.combine(value, time.min).isoformat()
		return get_datetime(value).isoformat()
	except Exception:
		return None


def _item(
	ref: Any,
	label: Any,
	detail: Any,
	since: Any = None,
	invoice: str | None = None,
) -> dict[str, Any]:
	return {
		"ref": str(ref or ""),
		"label": str(label or ""),
		"detail": str(detail or ""),
		"since": _iso(since),
		"invoice": invoice or None,
	}


def _fmt_qty(value: Any) -> str:
	qty = flt(value)
	if abs(qty - round(qty)) < 0.0001:
		return str(int(round(qty)))
	return f"{qty:.3f}".rstrip("0").rstrip(".")


def _fmt_amount(value: Any) -> str:
	return f"{flt(value):.2f}"


def gates_enabled() -> bool:
	"""True unless the emergency switch is ticked. Unset (never written) means ON."""
	try:
		return not single_flag(SETTINGS, SWITCH_FIELD, False)
	except Exception:
		return True


def _branch_warehouse(pos_profile: str) -> str | None:
	try:
		return frappe.db.get_value("POS Profile", pos_profile, "warehouse") or None
	except Exception:
		return None


# ---------------------------------------------------------------------------
# Close blockers
# ---------------------------------------------------------------------------


def _negative_since(warehouse: str, item_codes: list[str]) -> dict[str, Any]:
	"""First ledger entry of each item's CURRENT negative run. Best effort: {} on any error."""
	if not item_codes:
		return {}
	try:
		rows = frappe.db.sql(
			"""
			SELECT sle.item_code, MIN(TIMESTAMP(sle.posting_date, sle.posting_time)) AS since
			FROM `tabStock Ledger Entry` sle
			WHERE sle.warehouse = %(warehouse)s
			  AND sle.item_code IN %(items)s
			  AND sle.is_cancelled = 0
			  AND sle.qty_after_transaction < 0
			  AND TIMESTAMP(sle.posting_date, sle.posting_time) > COALESCE((
					SELECT MAX(TIMESTAMP(x.posting_date, x.posting_time))
					FROM `tabStock Ledger Entry` x
					WHERE x.warehouse = sle.warehouse AND x.item_code = sle.item_code
					  AND x.is_cancelled = 0 AND x.qty_after_transaction >= 0
			  ), '1970-01-01')
			GROUP BY sle.item_code
			""",
			{"warehouse": warehouse, "items": tuple(item_codes)},
			as_dict=True,
		)
		return {r["item_code"]: r["since"] for r in rows or []}
	except Exception:
		return {}


def collect_negative_stock(pos_profile: str, *, blocking_only: bool = True) -> list[dict[str, Any]]:
	"""Negative Bins in the branch warehouse.

	Items in ``BRANCH_STOCK.UNTRACKED_ITEMS`` are never listed. With
	*blocking_only* (the close gate) the ``BRANCH_STOCK.NON_BLOCKING_GROUPS``
	packaging is left out too; the hourly reminder passes ``False`` so line
	managers still hear about it (owner, 2026-12-19).
	"""
	warehouse = _branch_warehouse(pos_profile)
	if not warehouse:
		return []
	filters: dict[str, Any] = {"warehouse": warehouse, "actual_qty": ["<", 0]}
	if BRANCH_STOCK.UNTRACKED_ITEMS:
		filters["item_code"] = ["not in", list(BRANCH_STOCK.UNTRACKED_ITEMS)]
	bins = frappe.get_all(
		"Bin",
		filters=filters,
		fields=["item_code", "actual_qty"],
		order_by="actual_qty asc",
		limit_page_length=ITEM_LIMIT,
	)
	if not bins:
		return []
	codes = [b["item_code"] for b in bins]
	item_rows = (
		frappe.get_all(
			"Item",
			filters={"name": ["in", codes]},
			fields=["name", "item_name", "item_group"],
			limit_page_length=ITEM_LIMIT,
		)
		or []
	)
	names = {r["name"]: r.get("item_name") for r in item_rows}
	if blocking_only:
		skip = {r["name"] for r in item_rows if r.get("item_group") in BRANCH_STOCK.NON_BLOCKING_GROUPS}
		bins = [b for b in bins if b["item_code"] not in skip]
		if not bins:
			return []
		codes = [b["item_code"] for b in bins]
	since = _negative_since(warehouse, codes)
	return [
		_item(
			b["item_code"],
			names.get(b["item_code"]) or b["item_code"],
			_fmt_qty(b["actual_qty"]),
			since.get(b["item_code"]),
		)
		for b in bins
	]


def _handover_has_intended_column() -> bool:
	try:
		return bool(frappe.db.has_column("Jarz Stock Handover", "intended_to_warehouse"))
	except Exception:
		return False


def collect_stock_movements(pos_profile: str) -> list[dict[str, Any]]:
	warehouse = _branch_warehouse(pos_profile)
	if not warehouse:
		return []
	or_filters: list[Any] = [
		["Jarz Stock Handover", "from_warehouse", "=", warehouse],
		["Jarz Stock Handover", "to_warehouse", "=", warehouse],
	]
	if _handover_has_intended_column():
		or_filters.append(["Jarz Stock Handover", "intended_to_warehouse", "=", warehouse])
	rows = frappe.get_all(
		"Jarz Stock Handover",
		filters={"status": "Pending"},
		or_filters=or_filters,
		fields=["name", "from_warehouse", "to_warehouse", "kind", "awaiting_side", "creation"],
		order_by="creation asc",
		limit_page_length=ITEM_LIMIT,
	)
	return [
		_item(
			r["name"],
			f"{r.get('from_warehouse') or '?'} → {r.get('to_warehouse') or '?'}",
			f"{r.get('kind') or ''} · {r.get('awaiting_side') or ''}".strip(" ·"),
			r.get("creation"),
		)
		for r in rows or []
	]


def collect_drawer_expenses(pos_profile: str) -> list[dict[str, Any]]:
	rows = frappe.get_all(
		"Jarz Expense Request",
		filters={"docstatus": 0, "status": STATUS.PENDING_APPROVAL, "pos_profile": pos_profile},
		fields=["name", "reason_label", "remarks", "amount", "creation"],
		order_by="creation asc",
		limit_page_length=ITEM_LIMIT,
	)
	return [
		_item(
			r["name"],
			r.get("reason_label") or r.get("remarks") or r["name"],
			_fmt_amount(r.get("amount")),
			r.get("creation"),
		)
		for r in rows or []
	]


def collect_payment_receipts(pos_profile: str) -> list[dict[str, Any]]:
	rows = frappe.get_all(
		"POS Payment Receipt",
		filters={"status": "Unconfirmed", "pos_profile": pos_profile},
		fields=["name", "sales_invoice", "payment_method", "amount", "creation"],
		order_by="creation asc",
		limit_page_length=ITEM_LIMIT,
	)
	if not rows:
		return []
	invoices = sorted({r["sales_invoice"] for r in rows if r.get("sales_invoice")})
	customers: dict[str, str] = {}
	if invoices:
		customers = {
			r["name"]: r.get("customer_name") or r.get("customer") or ""
			for r in frappe.get_all(
				"Sales Invoice",
				filters={"name": ["in", invoices]},
				fields=["name", "customer_name", "customer"],
				limit_page_length=len(invoices),
			)
			or []
		}
	return [
		_item(
			r["name"],
			customers.get(r.get("sales_invoice") or "") or r.get("sales_invoice") or r["name"],
			f"{_fmt_amount(r.get('amount'))} · {r.get('payment_method') or ''}".strip(" ·"),
			r.get("creation"),
			invoice=r.get("sales_invoice"),
		)
		for r in rows
	]


#: The branch day runs ~13:00 -> 01:00, so before this hour "today" is still yesterday's
#: business day (same convention as services/branch_access.EXPIRY_HOUR).
BUSINESS_DAY_ROLLOVER_HOURS = 3

#: Invoice states that can never collect the money they are "awaiting": a returned or
#: cancelled order has nothing left to confirm. Prod 2026-12-05 held 5 such rows (incl.
#: is_return credit notes at -280/-300/-480) that would have locked a branch out forever.
_DEAD_INVOICE_STATES = ("Returned", "Cancelled")


def _business_date() -> date:
	try:
		now = now_datetime()
	except Exception:
		now = datetime.now()
	return (now - timedelta(hours=BUSINESS_DAY_ROLLOVER_HOURS)).date()


def collect_online_payments(pos_profile: str) -> list[dict[str, Any]]:
	"""Submitted orders still "Awaiting Payment" that the branch is answerable for.

	Excluded: return invoices and returned/cancelled orders (nothing can ever confirm
	them); orders with an Unconfirmed POS Payment Receipt (already listed under
	``payment_receipts`` -- the same money must not count twice); and pre-orders for a
	later business day that have not been dispatched yet (not due tonight).
	"""
	rows = frappe.db.sql(
		"""
		SELECT si.name, si.customer_name, si.grand_total, si.custom_payment_method,
		       si.posting_date, si.posting_time
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1
		  AND IFNULL(si.is_return, 0) = 0
		  AND si.custom_payment_confirmation_status = 'Awaiting Payment'
		  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(dead)s
		  AND (si.custom_kanban_profile = %(profile)s
		       OR (IFNULL(si.custom_kanban_profile, '') = '' AND si.pos_profile = %(profile)s))
		  AND (si.custom_delivery_date IS NULL
		       OR si.custom_delivery_date <= %(business_date)s
		       OR si.custom_sales_invoice_state IN ('Out for Delivery', 'Delivered'))
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabPOS Payment Receipt` r
		      WHERE r.sales_invoice = si.name AND r.status = 'Unconfirmed'
		  )
		ORDER BY si.posting_date ASC, si.posting_time ASC
		LIMIT %(limit)s
		""",
		{
			"profile": pos_profile,
			"limit": ITEM_LIMIT,
			"dead": _DEAD_INVOICE_STATES,
			"business_date": _business_date(),
		},
		as_dict=True,
	)
	out = []
	for r in rows or []:
		since = None
		if r.get("posting_date"):
			try:
				since = datetime.combine(getdate(r["posting_date"]), time.min)
				posted = r.get("posting_time")
				if isinstance(posted, timedelta):
					since += posted
			except Exception:
				since = r.get("posting_date")
		out.append(
			_item(
				r["name"],
				r.get("customer_name") or r["name"],
				f"{_fmt_amount(r.get('grand_total'))} · {r.get('custom_payment_method') or ''}".strip(" ·"),
				since,
				invoice=r["name"],
			)
		)
	return out


#: Invoice states that are no longer operationally open.
_CLOSED_INVOICE_STATES = ("", "Delivered", "Cancelled", "Returned")


def _combine_date_and_time(day_val: Any, time_val: Any) -> datetime | None:
	if not day_val:
		return None
	try:
		dt = datetime.combine(getdate(day_val), time.min)
		if isinstance(time_val, timedelta):
			dt += time_val
		elif isinstance(time_val, time):
			dt = datetime.combine(getdate(day_val), time_val)
		elif isinstance(time_val, str) and time_val.strip():
			td = _to_timedelta(time_val.strip())
			if td is not None:
				dt += td
		return dt
	except Exception:
		return None


def collect_undelivered_orders(pos_profile: str) -> list[dict[str, Any]]:
	"""Submitted branch orders that are still open/delayed and not yet delivered.

	Includes any order currently ``Out for Delivery`` as well as ``Recieved`` /
	``In Progress`` / ``Ready`` orders that have no delivery date or whose
	business-day-adjusted delivery slot falls on or before today's business day.
	Pre-orders for a future business day are excluded until their business day
	arrives.
	"""
	rows = frappe.db.sql(
		"""
		SELECT si.name, si.woo_order_id, si.customer_name, si.custom_sales_invoice_state,
		       si.custom_delivery_date, si.custom_delivery_time_from,
		       si.posting_date, si.posting_time
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1
		  AND IFNULL(si.is_return, 0) = 0
		  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
		  AND (si.custom_kanban_profile = %(profile)s
		       OR (IFNULL(si.custom_kanban_profile, '') = '' AND si.pos_profile = %(profile)s))
		  AND (
		       si.custom_sales_invoice_state = 'Out for Delivery'
		       OR si.custom_delivery_date IS NULL
		       OR DATE(
		           DATE_SUB(
		               TIMESTAMP(si.custom_delivery_date, IFNULL(si.custom_delivery_time_from, '00:00:00')),
		               INTERVAL %(rollover_hours)s HOUR
		           )
		       ) <= %(business_date)s
		  )
		ORDER BY COALESCE(si.custom_delivery_date, si.posting_date) ASC, si.posting_time ASC
		LIMIT %(limit)s
		""",
		{
			"profile": pos_profile,
			"limit": ITEM_LIMIT,
			"closed": _CLOSED_INVOICE_STATES,
			"business_date": _business_date(),
			"rollover_hours": BUSINESS_DAY_ROLLOVER_HOURS,
		},
		as_dict=True,
	)
	out = []
	for r in rows or []:
		woo = cint(r.get("woo_order_id"))
		customer = str(r.get("customer_name") or r["name"]).strip()
		label = f"#{woo} · {customer}" if woo else customer
		state = str(r.get("custom_sales_invoice_state") or "").strip()
		slot_dt = _combine_date_and_time(r.get("custom_delivery_date"), r.get("custom_delivery_time_from"))
		posting_dt = _combine_date_and_time(r.get("posting_date"), r.get("posting_time"))
		since = slot_dt or posting_dt or r.get("custom_delivery_date") or r.get("posting_date")
		slot_str = slot_dt.strftime("%Y-%m-%d %H:%M") if slot_dt else ""
		detail = f"{state} · {slot_str}".strip(" ·")
		out.append(
			_item(
				r["name"],
				label,
				detail,
				since,
				invoice=r["name"],
			)
		)
	return out


#: Categories an in-flight online order can appear under (one or the other, never
#: both: ``collect_online_payments`` skips an order with an Unconfirmed receipt).
CARRYABLE_CATEGORIES = ("payment_receipts", "online_payments")


ALLOWANCE_ITEMS_FIELD = "custom_close_allowed_items"
ALLOWANCE_FIELDS = (
	"custom_close_allowed_by",
	"custom_close_allowed_at",
	"custom_close_allowed_reason",
	ALLOWANCE_ITEMS_FIELD,
)


def allowance_columns_available() -> bool:
	"""The allowance fields exist (False in CI and in the deploy window before migrate)."""
	try:
		return bool(frappe.db.has_column("POS Opening Entry", ALLOWANCE_ITEMS_FIELD))
	except Exception:
		return False


def _open_shift_row(pos_profile: str) -> dict[str, Any] | None:
	"""The branch's open shift: ``period_start_date`` plus the allowance fields when present."""
	fields = ["name", "period_start_date"]
	if allowance_columns_available():
		fields += list(ALLOWANCE_FIELDS)
	try:
		rows = frappe.get_all(
			"POS Opening Entry",
			filters={"pos_profile": pos_profile, "status": "Open", "docstatus": 1},
			fields=fields,
			order_by="period_start_date desc",
			limit_page_length=1,
		)
	except Exception:
		return None
	return rows[0] if rows else None


def _field(source: Any, fieldname: str) -> Any:
	if source is None:
		return None
	if isinstance(source, dict):
		return source.get(fieldname)
	return getattr(source, fieldname, None)


#: Online money moves between these two lists (a screenshot uploaded -> receipt
#: Unconfirmed; a receipt rejected -> back to awaiting), so an allowance on it is
#: matched by INVOICE, not by the row's ref, or staff doing the right thing would
#: undo the manager's allowance.
_PAYMENT_CATEGORIES = ("payment_receipts", "online_payments")
_ALLOWER_ROLES = ROLES.ADMIN | ROLES.LINE_MANAGER_TIER


def _identity(key: str, item: dict[str, Any]) -> tuple[str, str]:
	if key in _PAYMENT_CATEGORIES and item.get("invoice"):
		return ("payment", str(item["invoice"]))
	return (str(key), str(item.get("ref") or ""))


def _can_allow(user: Any) -> bool:
	"""*user* holds a role that may allow a close (same tier as Shift Monitor)."""
	if not isinstance(user, str) or not user:
		return False
	try:
		return bool(set(frappe.get_roles(user) or []) & _ALLOWER_ROLES)
	except Exception:
		return False


def snapshot_entry(key: str, item: dict[str, Any]) -> dict[str, Any] | None:
	"""What a grant stores for one open item. A negative bin also stores its qty."""
	if item.get("ref") in (None, ""):
		return None
	entry: dict[str, Any] = {"key": key, "ref": str(item["ref"])}
	if item.get("invoice"):
		entry["invoice"] = str(item["invoice"])
	if key == "negative_stock":
		entry["qty"] = flt(item.get("detail"))
	return entry


def read_allowance(source: Any) -> dict[str, Any] | None:
	"""The close allowance stored on a POS Opening Entry (doc or row), or None.

	Fails closed: anything unreadable, an allower without a manager role, or an
	allowance stamped before this shift started means "no allowance". The fields
	are permlevel 1 and not allow-on-submit, so staff cannot write them; this is
	the second lock on the same door.
	"""
	raw = _field(source, ALLOWANCE_ITEMS_FIELD)
	if not isinstance(raw, str) or not raw.strip():
		return None
	try:
		parsed = json.loads(raw)
	except Exception:
		return None
	keys: dict[tuple[str, str], float | None] = {}
	for entry in parsed if isinstance(parsed, list) else []:
		if not (isinstance(entry, dict) and entry.get("key") and entry.get("ref") not in (None, "")):
			continue
		ident = _identity(str(entry["key"]), entry)
		keys[ident] = flt(entry["qty"]) if entry.get("qty") is not None else None
	if not keys:
		return None
	by = _field(source, "custom_close_allowed_by")
	if not _can_allow(by):
		return None
	at = _field(source, "custom_close_allowed_at")
	start = _field(source, "period_start_date")
	try:
		if not at or (start and get_datetime(at) < get_datetime(start)):
			return None
	except Exception:
		return None
	return {
		"keys": keys,
		"by": by,
		"at": _iso(at),
		"reason": str(_field(source, "custom_close_allowed_reason") or ""),
	}


def _empty_allowed() -> dict[str, Any]:
	return {"count": 0, "items": [], "by": None, "by_name": None, "at": None, "reason": None}


def _covered(key: str, item: dict[str, Any], keys: dict[tuple[str, str], float | None]) -> bool:
	ident = _identity(key, item)
	if ident not in keys:
		return False
	floor = keys[ident]
	# A bin allowed at -1 that has since gone to -40 is new shortage: it blocks again.
	if key == "negative_stock" and floor is not None:
		return flt(item.get("detail")) >= floor - 0.0001
	return True


def apply_allowance(blockers: dict[str, Any], allowance: dict[str, Any] | None) -> dict[str, Any]:
	"""Move the items *allowance* covers out of the blocking categories, in place.

	A category that hit ``ITEM_LIMIT`` is left alone: items past the cap were never
	seen, so "everything here was allowed" cannot be proven -- it keeps blocking.
	"""
	blockers["allowed"] = _empty_allowed()
	if not allowance or not allowance.get("keys"):
		return blockers
	keys = allowance["keys"]
	allowed: list[dict[str, Any]] = []
	total = 0
	for cat in blockers.get("categories") or []:
		items = list(cat.get("items") or [])
		if len(items) >= ITEM_LIMIT:
			total += len(items)
			continue
		kept = []
		for it in items:
			if _covered(cat["key"], it, keys):
				allowed.append({**it, "key": cat["key"]})
			else:
				kept.append(it)
		cat["items"] = kept
		cat["count"] = len(kept)
		total += len(kept)
	by = allowance.get("by")
	by_name = None
	if by:
		try:
			by_name = frappe.db.get_value("User", by, "full_name") or by
		except Exception:
			by_name = by
	blockers["allowed"] = {
		"count": len(allowed),
		"items": allowed,
		"by": by,
		"by_name": by_name,
		"at": allowance.get("at"),
		"reason": allowance.get("reason"),
	}
	blockers["total"] = total
	blockers["blocked"] = bool(blockers.get("enabled") and total > 0)
	return blockers


def online_dispatched_since(pos_profile: str, shift_start: Any) -> set[str]:
	"""Awaiting-Payment orders of *pos_profile* dispatched at or after *shift_start*.

	``custom_ofd_unconfirmed_since`` is stamped by the one code path that marks an
	order Awaiting Payment (the unpaid online dispatch), at the moment it goes out.
	An order without it is not carried: when in doubt, it blocks.
	"""
	if not pos_profile or not shift_start:
		return set()
	rows = frappe.db.sql(
		"""
		SELECT si.name
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1
		  AND IFNULL(si.is_return, 0) = 0
		  AND si.custom_payment_confirmation_status = 'Awaiting Payment'
		  AND si.custom_ofd_unconfirmed_since >= %(shift_start)s
		  AND (si.custom_kanban_profile = %(carry_profile)s
		       OR (IFNULL(si.custom_kanban_profile, '') = '' AND si.pos_profile = %(carry_profile)s))
		LIMIT %(limit)s
		""",
		{"carry_profile": pos_profile, "shift_start": get_datetime(shift_start), "limit": ITEM_LIMIT},
		as_dict=True,
	)
	return {r["name"] for r in rows or [] if r.get("name")}


def collect_close_blockers(
	pos_profile: str, shift_start: Any = None, *, allowance: dict[str, Any] | None = None
) -> dict[str, Any]:
	"""Everything open on *pos_profile* that stops its shift from closing.

	*shift_start* is the open shift's ``period_start_date``; *allowance* is
	:func:`read_allowance` of that shift. When *shift_start* is not given both are
	looked up from the branch's open shift. Online orders dispatched since the
	start and still awaiting payment move into ``carried``; items a manager
	allowed move into ``allowed`` -- see the module doc.

	A failing category query is logged and counted as empty: a broken query must
	not lock every branch out of closing -- that is what the emergency switch is
	for, and it should not be needed because of a typo.
	"""
	collectors = (
		("negative_stock", collect_negative_stock),
		("stock_movements", collect_stock_movements),
		("drawer_expenses", collect_drawer_expenses),
		("payment_receipts", collect_payment_receipts),
		("online_payments", collect_online_payments),
		("undelivered_orders", collect_undelivered_orders),
	)
	enabled = gates_enabled()
	in_flight: set[str] = set()
	start = shift_start
	if not start:
		row = _open_shift_row(pos_profile)
		if row:
			start = row.get("period_start_date")
			if allowance is None:
				allowance = read_allowance(row)
	try:
		in_flight = online_dispatched_since(pos_profile, start) if start else set()
	except Exception:
		_safe_log("shift_close_gates_carry_failed")
		in_flight = set()
	categories: list[dict[str, Any]] = []
	carried: list[dict[str, Any]] = []
	carried_invoices: set[str] = set()
	total = 0
	for key, collector in collectors:
		try:
			items = list(collector(pos_profile) or [])
		except Exception:
			_safe_log(f"shift_close_gates_{key}_failed")
			items = []
		if in_flight and key in CARRYABLE_CATEGORIES:
			kept = []
			for it in items:
				invoice = it.get("invoice")
				if invoice and invoice in in_flight:
					if invoice not in carried_invoices:
						carried_invoices.add(invoice)
						carried.append(it)
				else:
					kept.append(it)
			items = kept
		total += len(items)
		categories.append({"key": key, "count": len(items), "items": items})
	blockers = {
		"enabled": enabled,
		"blocked": bool(enabled and total > 0),
		"total": total,
		"categories": categories,
		"carried": {"count": len(carried), "items": carried},
	}
	try:
		return apply_allowance(blockers, allowance)
	except Exception:
		_safe_log("shift_close_gates_allowance_failed")
		blockers["allowed"] = _empty_allowed()
		return blockers


def counts_of(blockers: dict[str, Any]) -> dict[str, int]:
	return {c["key"]: int(c.get("count") or 0) for c in (blockers.get("categories") or [])}


def safe_close_blockers(
	pos_profile: str, shift_start: Any = None, *, allowance: dict[str, Any] | None = None
) -> dict[str, Any]:
	"""``collect_close_blockers`` for read-only screens: never raises."""
	try:
		return collect_close_blockers(pos_profile, shift_start, allowance=allowance)
	except Exception:
		_safe_log("shift_close_gates_collect_failed")
		return {
			"enabled": False,
			"blocked": False,
			"total": 0,
			"categories": [{"key": k, "count": 0, "items": []} for k in CATEGORY_KEYS],
			"carried": {"count": 0, "items": []},
			"allowed": _empty_allowed(),
		}


def _counts_text(blockers: dict[str, Any], *, arabic: bool = False) -> str:
	parts = []
	for cat in blockers.get("categories") or []:
		if int(cat.get("count") or 0) > 0:
			labels = CATEGORY_LABELS.get(cat["key"], (cat["key"], cat["key"]))
			parts.append(f"{labels[1] if arabic else labels[0]}: {cat['count']}")
	return "، ".join(parts) if arabic else ", ".join(parts)


def throw_if_blocked(blockers: dict[str, Any]) -> None:
	"""Refuse the close when *blockers* says blocked."""
	if not blockers.get("blocked"):
		return
	frappe.throw(
		_("This shift cannot be closed: {0} open item(s). {1}. Clear them first, or ask a manager.").format(
			blockers.get("total"), _counts_text(blockers)
		),
		title=_("Shift Close Blocked"),
	)


def audit_message(blockers: dict[str, Any], actor: str, reason: str | None) -> str:
	actor_name = frappe.db.get_value("User", actor, "full_name") or actor
	lines = [
		f"{actor_name} ({actor}) closed this shift with {blockers.get('total')} open item(s).",
		f"Reason: {reason or 'not provided'}",
	]
	for cat in blockers.get("categories") or []:
		if not cat.get("count"):
			continue
		label = CATEGORY_LABELS.get(cat["key"], (cat["key"],))[0]
		lines.append(f"<b>{label} ({cat['count']})</b>")
		for it in cat.get("items") or []:
			lines.append(f"- {it.get('ref')} · {it.get('label')} · {it.get('detail')}")
	return "<br>".join(lines)


def _test_run_suppresses(context: str) -> bool:
	"""Test-run guard, checked BEFORE queueing a push.

	``send_push_to_users`` checks it too, but only inside the background worker,
	which is no longer in the test run: a test that queued the push still rang
	every staging phone (INV-201 / ITEM-001, 2026-12-05). Fails closed to "send".
	"""
	try:
		from jarz_pos.api.notifications import outbound_alerts_suppressed

		return bool(outbound_alerts_suppressed(context))
	except Exception:
		return False


def record_forced_close(
	*, opening, closing, blockers: dict[str, Any], actor: str, reason: str | None
) -> None:
	"""A manager closed over open items: leave the trail and tell the owner. Never raises."""
	try:
		message = audit_message(blockers, actor, reason)
		for doc in (opening, closing):
			try:
				doc.add_comment("Comment", message)
			except Exception:
				continue
	except Exception:
		_safe_log("shift_close_gates_audit_failed")
	try:
		if _test_run_suppresses("shift_force_closed"):
			return
		frappe.enqueue(
			"jarz_pos.services.shift_close_gates.send_force_closed_alert",
			queue="short",
			enqueue_after_commit=True,
			pos_profile=opening.pos_profile,
			opening_entry=opening.name,
			actor=actor,
			reason=reason or "",
			counts=counts_of(blockers),
		)
	except Exception:
		_safe_log("shift_close_gates_enqueue_failed")


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------


def _enabled_only(users: list[str]) -> list[str]:
	users = sorted({u for u in users if u})
	if not users:
		return []
	return sorted(frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="name") or [])


def _role_holders(roles: list[str]) -> list[str]:
	rows = frappe.get_all(
		"Has Role", filters={"role": ["in", sorted(roles)], "parenttype": "User"}, pluck="parent"
	)
	return _enabled_only([r for r in rows or [] if r and r != "Guest"])


def branch_line_managers(pos_profile: str) -> list[str]:
	"""Enabled holders of a line-manager-tier role who belong to *pos_profile* (not Administrator)."""
	holders = [u for u in _role_holders(list(ROLES.LINE_MANAGER_TIER)) if u != ROLES.ADMINISTRATOR]
	if not holders or not pos_profile:
		return []
	members = frappe.get_all(
		"POS Profile User", filters={"parent": pos_profile, "user": ["in", holders]}, pluck="user"
	)
	return sorted({u for u in members or [] if u})


def branch_staff(pos_profile: str) -> list[str]:
	"""Enabled users on *pos_profile*'s POS Profile User list (not Administrator).

	They are the people who clear the open items, so the closing countdown must
	reach them, not only the managers above them.
	"""
	if not pos_profile:
		return []
	members = frappe.get_all("POS Profile User", filters={"parent": pos_profile}, pluck="user")
	return [u for u in _enabled_only(list(members or [])) if u != ROLES.ADMINISTRATOR]


def jarz_managers() -> list[str]:
	return _role_holders([ROLES.JARZ_MANAGER])


def owner_recipients() -> list[str]:
	"""The Jarz POS Settings owner list; empty list falls back to System Managers (no Administrator)."""
	listed: list[str] = []
	try:
		listed = [
			u
			for u in frappe.get_all(
				OWNER_TABLE,
				filters={"parenttype": SETTINGS, "parentfield": OWNER_FIELD},
				pluck="user",
			)
			or []
			if u
		]
	except Exception:
		_safe_log("shift_close_gates_owner_list_failed")
	if listed:
		enabled = _enabled_only(listed)
		if enabled:
			return enabled
	return [u for u in _role_holders([ROLES.SYSTEM_MANAGER]) if u != ROLES.ADMINISTRATOR]


def resolve_recipients(
	pos_profile: str,
	*,
	line_managers: bool = False,
	managers: bool = False,
	owner: bool = False,
	staff: bool = False,
	exclude: str | None = None,
) -> list[str]:
	"""Union of the requested groups, de-duplicated, minus the acting user."""
	users: set[str] = set()
	if staff:
		users.update(branch_staff(pos_profile))
	if line_managers:
		users.update(branch_line_managers(pos_profile))
	if managers:
		users.update(jarz_managers())
	if owner:
		users.update(owner_recipients())
	if exclude:
		users.discard(exclude)
	return sorted(users)


# ---------------------------------------------------------------------------
# Out-for-delivery shortage: validation + alert
# ---------------------------------------------------------------------------


def evaluate_shortage_cause(
	approved: bool, cause: str | None, reason: str | None
) -> tuple[bool, str | None, str | None]:
	"""Decide whether a shortage approval is complete.

	Returns ``(satisfied, cause_to_store, error_message)``.

	* no approval -> not satisfied, no specific error (the caller's generic "approval required" applies);
	* no cause (an old client) -> stored as ``legacy`` and needs a non-empty note, exactly the old rule;
	* ``received_not_entered`` / ``count_wrong`` -> satisfied, the note is optional;
	* ``other`` -> needs a note of at least 3 characters;
	* anything else is refused.
	"""
	if not approved:
		return False, None, None
	cause = str(cause or "").strip().lower() or None
	note = str(reason or "").strip()
	if cause is None:
		return bool(note), SHORTAGE_CAUSE_LEGACY, None
	if cause not in SHORTAGE_CAUSES:
		return False, None, _("Unknown stock shortage cause: {0}").format(cause)
	if cause == "other" and len(note) < 3:
		return False, None, _("Describe the reason (at least 3 characters) when the cause is Other.")
	return True, cause, None


def enqueue_ofd_negative_stock_alert(
	inv: Any, shortages: list[dict[str, Any]], cause: str | None, reason: str | None
) -> None:
	"""Queue the "dispatched against negative stock" push (after commit). Never raises."""
	try:
		if not shortages:
			return
		if _test_run_suppresses("ofd_negative_stock"):
			return
		branch = (
			(inv.get("custom_kanban_profile") or inv.get("pos_profile") or "") if hasattr(inv, "get") else ""
		)
		woo_id = cint(inv.get("woo_order_id")) if hasattr(inv, "get") else 0
		frappe.enqueue(
			"jarz_pos.services.shift_close_gates.send_ofd_negative_stock_alert",
			queue="short",
			enqueue_after_commit=True,
			invoice_name=str(getattr(inv, "name", "") or ""),
			order_label=str(woo_id) if woo_id else str(getattr(inv, "name", "") or ""),
			branch=str(branch or ""),
			shortages=[
				{
					"item_name": s.get("item_name") or s.get("item_code"),
					"available_qty": s.get("available_qty"),
					"required_qty": s.get("required_qty"),
				}
				for s in shortages
			],
			cause=cause or SHORTAGE_CAUSE_LEGACY,
			reason=reason or "",
			actor=frappe.session.user,
		)
	except Exception:
		_safe_log("ofd_negative_stock_enqueue_failed")


def send_ofd_negative_stock_alert(
	invoice_name: str,
	order_label: str,
	branch: str,
	shortages: list[dict[str, Any]],
	cause: str,
	reason: str,
	actor: str,
) -> dict[str, Any]:
	"""Worker: push the shortage dispatch to line managers + owner + managers, minus the dispatcher."""
	try:
		from jarz_pos.api.notifications import OFD_NEGATIVE_STOCK_NOTIFICATION_TYPE, send_push_to_users

		recipients = resolve_recipients(branch, line_managers=True, managers=True, owner=True, exclude=actor)
		actor_name = frappe.db.get_value("User", actor, "full_name") or actor
		lines = [
			f"{s.get('item_name')}: كان المتاح {_fmt_qty(s.get('available_qty'))}، أُرسل {_fmt_qty(s.get('required_qty'))}"
			for s in shortages or []
		]
		cause_text = _CAUSE_LABELS_AR.get(cause, cause)
		if reason:
			cause_text = f"{cause_text} ({reason})"
		body = "\n".join(
			[f"{branch} · طلب {order_label}", *lines, f"السبب: {cause_text}", f"بواسطة: {actor_name}"]
		)
		return send_push_to_users(
			recipients,
			msg_type=OFD_NEGATIVE_STOCK_NOTIFICATION_TYPE,
			title="صرف طلب من مخزون ناقص",
			body=body,
			notification_id=f"ofd_negative_stock:{invoice_name}",
			context="ofd_negative_stock",
			extra={"invoice_id": invoice_name, "pos_profile": branch, "cause": cause},
		)
	except Exception:
		_safe_log("ofd_negative_stock_alert_failed")
		return {"ok": False, "status": "failed_exception"}


def send_force_closed_alert(
	pos_profile: str,
	opening_entry: str,
	actor: str,
	reason: str,
	counts: dict[str, int],
) -> dict[str, Any]:
	"""Worker: tell the owner and the managers a shift was closed over open items."""
	try:
		from jarz_pos.api.notifications import SHIFT_FORCE_CLOSED_NOTIFICATION_TYPE, send_push_to_users

		recipients = resolve_recipients(pos_profile, managers=True, owner=True, exclude=actor)
		actor_name = frappe.db.get_value("User", actor, "full_name") or actor
		summary = "، ".join(
			f"{CATEGORY_LABELS[k][1]}: {n}" for k, n in (counts or {}).items() if k in CATEGORY_LABELS and n
		)
		body = f"{pos_profile} · أغلقها {actor_name} · {summary}"
		if reason:
			body += f" · السبب: {reason}"
		return send_push_to_users(
			recipients,
			msg_type=SHIFT_FORCE_CLOSED_NOTIFICATION_TYPE,
			title="تم إغلاق وردية وبها بنود مفتوحة",
			body=body,
			notification_id=f"shift_force_closed:{opening_entry}",
			context="shift_force_closed",
			extra={"pos_profile": pos_profile, "opening_entry": opening_entry},
		)
	except Exception:
		_safe_log("shift_force_closed_alert_failed")
		return {"ok": False, "status": "failed_exception"}


def record_online_carry(*, opening, closing, blockers: dict[str, Any], actor: str) -> None:
	"""The shift closed with in-flight online orders unconfirmed: note it and tell the managers.

	Never raises -- the shift is already closed when this runs.
	"""
	items = list(((blockers or {}).get("carried") or {}).get("items") or [])
	if not items:
		return
	try:
		actor_name = frappe.db.get_value("User", actor, "full_name") or actor
		lines = [
			f"{actor_name} ({actor}) closed this shift with {len(items)} online order(s) "
			"out for delivery and not yet confirmed. They carry to the next shift, "
			"which cannot close until each one is confirmed.",
		]
		for it in items:
			lines.append(f"- {it.get('invoice') or it.get('ref')} · {it.get('label')} · {it.get('detail')}")
		message = "<br>".join(lines)
		for doc in (opening, closing):
			try:
				doc.add_comment("Comment", message)
			except Exception:
				continue
	except Exception:
		_safe_log("shift_online_carry_audit_failed")
	try:
		if _test_run_suppresses("shift_online_carried"):
			return
		frappe.enqueue(
			"jarz_pos.services.shift_close_gates.send_online_carry_alert",
			queue="short",
			enqueue_after_commit=True,
			pos_profile=opening.pos_profile,
			opening_entry=opening.name,
			actor=actor,
			items=[
				{"invoice": it.get("invoice"), "label": it.get("label"), "detail": it.get("detail")}
				for it in items
			],
		)
	except Exception:
		_safe_log("shift_online_carry_enqueue_failed")


def send_online_carry_alert(
	pos_profile: str,
	opening_entry: str,
	actor: str,
	items: list[dict[str, Any]],
) -> dict[str, Any]:
	"""Worker: line managers, managers and the owner must confirm these transfers."""
	try:
		from jarz_pos.api.notifications import SHIFT_ONLINE_CARRIED_NOTIFICATION_TYPE, send_push_to_users

		recipients = resolve_recipients(
			pos_profile, line_managers=True, managers=True, owner=True, exclude=actor
		)
		invoices = [i.get("invoice") for i in items or [] if i.get("invoice")]
		woo_ids: dict[str, Any] = {}
		if invoices:
			woo_ids = {
				r["name"]: r.get("woo_order_id")
				for r in frappe.get_all(
					"Sales Invoice",
					filters={"name": ["in", invoices]},
					fields=["name", "woo_order_id"],
					limit_page_length=len(invoices),
				)
				or []
			}
		lines = [f"{pos_profile} · أُغلقت الوردية و{len(items or [])} طلب أونلاين لم يُؤكَّد دفعه بعد"]
		for it in items or []:
			inv = it.get("invoice") or ""
			woo = cint(woo_ids.get(inv))
			lines.append(f"طلب {woo or inv}: {it.get('label')} ({it.get('detail')})")
		lines.append("أكّدوا التحويل قبل إغلاق الوردية القادمة")
		return send_push_to_users(
			recipients,
			msg_type=SHIFT_ONLINE_CARRIED_NOTIFICATION_TYPE,
			title="مدفوعات إلكترونية تنتظر التأكيد",
			body="\n".join(lines),
			notification_id=f"shift_online_carried:{opening_entry}",
			context="shift_online_carried",
			extra={"pos_profile": pos_profile, "opening_entry": opening_entry},
		)
	except Exception:
		_safe_log("shift_online_carry_alert_failed")
		return {"ok": False, "status": "failed_exception"}


def grant_close_allowance(*, opening, blockers: dict[str, Any], actor: str, reason: str) -> int:
	"""Store a manager's "allow close" for *opening*: a snapshot of every item open now.

	*blockers* must be collected WITHOUT any allowance, so a second grant covers
	whatever the first one did plus anything opened since. Returns the count.
	"""
	snapshot = [
		entry
		for cat in blockers.get("categories") or []
		for it in cat.get("items") or []
		if (entry := snapshot_entry(cat["key"], it))
	]
	now = now_datetime()
	frappe.db.set_value(
		"POS Opening Entry",
		opening.name,
		{
			"custom_close_allowed_by": actor,
			"custom_close_allowed_at": now,
			"custom_close_allowed_reason": reason,
			ALLOWANCE_ITEMS_FIELD: json.dumps(snapshot, ensure_ascii=False),
		},
		update_modified=False,
	)
	try:
		actor_name = frappe.db.get_value("User", actor, "full_name") or actor
		lines = [
			f"{actor_name} ({actor}) allowed this shift to close with {len(snapshot)} open item(s).",
			f"Reason: {reason}",
		]
		for cat in blockers.get("categories") or []:
			if not cat.get("count"):
				continue
			label = CATEGORY_LABELS.get(cat["key"], (cat["key"],))[0]
			lines.append(f"<b>{label} ({cat['count']})</b>")
			for it in cat.get("items") or []:
				lines.append(f"- {it.get('ref')} · {it.get('label')} · {it.get('detail')}")
		opening.add_comment("Comment", "<br>".join(lines))
	except Exception:
		_safe_log("shift_close_allowance_audit_failed")
	try:
		if not _test_run_suppresses("shift_close_allowed"):
			frappe.enqueue(
				"jarz_pos.services.shift_close_gates.send_close_allowed_alert",
				queue="short",
				enqueue_after_commit=True,
				pos_profile=opening.pos_profile,
				opening_entry=opening.name,
				opener=opening.user,
				actor=actor,
				reason=reason,
				counts=counts_of(blockers),
			)
	except Exception:
		_safe_log("shift_close_allowance_enqueue_failed")
	return len(snapshot)


def send_close_allowed_alert(
	pos_profile: str,
	opening_entry: str,
	opener: str,
	actor: str,
	reason: str,
	counts: dict[str, int],
) -> dict[str, Any]:
	"""Worker: tell the opener they can close now, and the owner + managers who allowed it."""
	try:
		from jarz_pos.api.notifications import SHIFT_CLOSE_ALLOWED_NOTIFICATION_TYPE, send_push_to_users

		recipients = set(resolve_recipients(pos_profile, managers=True, owner=True, exclude=actor))
		if opener and opener != actor:
			recipients.add(opener)
		actor_name = frappe.db.get_value("User", actor, "full_name") or actor
		summary = "، ".join(
			f"{CATEGORY_LABELS[k][1]}: {n}" for k, n in (counts or {}).items() if k in CATEGORY_LABELS and n
		)
		body = f"{pos_profile} · سمح {actor_name} بإغلاق الوردية رغم البنود المفتوحة · {summary}"
		if reason:
			body += f" · السبب: {reason}"
		return send_push_to_users(
			sorted(recipients),
			msg_type=SHIFT_CLOSE_ALLOWED_NOTIFICATION_TYPE,
			title="مسموح بإغلاق الوردية",
			body=body,
			notification_id=f"shift_close_allowed:{opening_entry}",
			context="shift_close_allowed",
			extra={"pos_profile": pos_profile, "opening_entry": opening_entry},
		)
	except Exception:
		_safe_log("shift_close_allowed_alert_failed")
		return {"ok": False, "status": "failed_exception"}


def record_allowed_close(*, closing, blockers: dict[str, Any]) -> None:
	"""The opener closed under a manager's allowance: note it on the closing entry. Never raises."""
	allowed = (blockers or {}).get("allowed") or {}
	items = allowed.get("items") or []
	if not items:
		return
	try:
		lines = [
			f"Closed with {len(items)} open item(s) allowed by "
			f"{allowed.get('by_name') or allowed.get('by')} at {allowed.get('at')}.",
			f"Reason: {allowed.get('reason') or ''}",
		]
		for it in items:
			label = CATEGORY_LABELS.get(it.get("key"), (it.get("key"),))[0]
			lines.append(f"- {label}: {it.get('ref')} · {it.get('label')} · {it.get('detail')}")
		closing.add_comment("Comment", "<br>".join(lines))
	except Exception:
		_safe_log("shift_close_allowed_record_failed")


# ---------------------------------------------------------------------------
# Branch business window (POS Profile Timetable)
# ---------------------------------------------------------------------------


def _to_timedelta(value: Any) -> timedelta | None:
	"""Frappe hands Time fields back as ``timedelta``; tolerate ``time`` and "HH:MM[:SS]" too."""
	if value in (None, ""):
		return None
	if isinstance(value, timedelta):
		return value
	if isinstance(value, datetime):
		value = value.time()
	if isinstance(value, time):
		return timedelta(hours=value.hour, minutes=value.minute, seconds=value.second)
	try:
		parts = [int(float(p)) for p in str(value).split(":")]
		parts += [0] * (3 - len(parts))
		return timedelta(hours=parts[0], minutes=parts[1], seconds=parts[2])
	except Exception:
		return None


def window_for_date(timings: dict[str, dict[str, Any]], day: date) -> dict[str, Any] | None:
	"""The business window that STARTS on *day*, or None when the branch is closed that weekday."""
	row = timings.get(WEEKDAYS[day.weekday()])
	if not row:
		return None
	opening = _to_timedelta(row.get("opening_time"))
	closing = _to_timedelta(row.get("closing_time"))
	if opening is None or closing is None:
		return None
	base = datetime.combine(day, time.min)
	start = base + opening
	end = base + closing
	# "Same Day" with a closing at or before the opening can only mean past midnight.
	if str(row.get("same_day") or "").strip() == TIMING_MODES.NEXT_DAY or closing <= opening:
		end += timedelta(days=1)
	return {"business_date": day, "start": start, "end": end}


def current_window(timings: dict[str, dict[str, Any]], now: datetime) -> dict[str, Any] | None:
	"""The business window *now* falls inside, or None.

	Yesterday's is tried first: at 00:30 a 13:00 -> 01:00 branch is still on
	yesterday's business day, and today's window has not started.
	"""
	today = now.date()
	for day in (today - timedelta(days=1), today):
		window = window_for_date(timings, day)
		if window and window["start"] <= now < window["end"]:
			return window
	return None


def load_timings(profiles: list[str] | None = None) -> dict[str, dict[str, dict[str, Any]]]:
	"""``{pos_profile: {weekday: {opening_time, closing_time, same_day}}}`` in two queries."""
	filters: dict[str, Any] = {}
	if profiles:
		filters["pos_profile"] = ["in", profiles]
	tables = frappe.get_all(
		"POS Profile Timetable", filters=filters, fields=["name", "pos_profile"], limit_page_length=0
	)
	if not tables:
		return {}
	by_table = {t["name"]: t["pos_profile"] for t in tables if t.get("pos_profile")}
	rows = frappe.get_all(
		"POS Profile Day Timing",
		filters={"parent": ["in", sorted(by_table)], "parenttype": "POS Profile Timetable"},
		fields=["parent", "day", "opening_time", "closing_time", "same_day"],
		limit_page_length=0,
	)
	out: dict[str, dict[str, dict[str, Any]]] = {}
	for r in rows or []:
		profile = by_table.get(r["parent"])
		if profile and r.get("day"):
			out.setdefault(profile, {})[r["day"]] = r
	return out


# ---------------------------------------------------------------------------
# Reminders (scheduler, every 10 minutes)
# ---------------------------------------------------------------------------


def claim(key: str, ttl_seconds: int) -> bool:
	"""Atomic once-per-TTL guard (Redis SET NX EX). No cache -> False: silent beats a storm."""
	try:
		cache = frappe.cache()
		return bool(cache.set(cache.make_key(f"{CACHE_PREFIX}:{key}"), 1, ex=ttl_seconds, nx=True))
	except Exception:
		return False


def pre_close_stage(now: datetime, end: datetime) -> str | None:
	"""``"early"`` from closing - 2h, ``"final"`` from closing - 30 min, None otherwise."""
	if end - PRE_CLOSE_FINAL <= now < end:
		return "final"
	if end - PRE_CLOSE_EARLY <= now < end - PRE_CLOSE_FINAL:
		return "early"
	return None


def _open_shift_profiles() -> set[str]:
	rows = frappe.get_all(
		"POS Opening Entry",
		filters={"status": "Open", "docstatus": 1},
		pluck="pos_profile",
		limit_page_length=0,
	)
	return {r for r in rows or [] if r}


def _send_negative_stock_reminder(profile: str, items: list[dict[str, Any]]) -> None:
	from jarz_pos.api.notifications import NEGATIVE_STOCK_REMINDER_NOTIFICATION_TYPE, send_push_to_users

	recipients = resolve_recipients(profile, line_managers=True)
	listed = "، ".join(f"{i['label']} ({i['detail']})" for i in items[:5])
	more = f" +{len(items) - 5}" if len(items) > 5 else ""
	send_push_to_users(
		recipients,
		msg_type=NEGATIVE_STOCK_REMINDER_NOTIFICATION_TYPE,
		title="تذكير: مخزون سالب في الفرع",
		body=f"{profile} · {len(items)} صنف: {listed}{more}",
		notification_id=f"negative_stock_reminder:{profile}",
		context="negative_stock_reminder",
		extra={"pos_profile": profile},
	)


def _send_close_reminder(profile: str, stage: str, blockers: dict[str, Any]) -> None:
	from jarz_pos.api.notifications import SHIFT_CLOSE_REMINDER_NOTIFICATION_TYPE, send_push_to_users

	# The branch team clears the items; managers, line managers and the owner follow up.
	recipients = resolve_recipients(profile, staff=True, line_managers=True, managers=True, owner=True)
	final = stage == "final"
	send_push_to_users(
		recipients,
		msg_type=SHIFT_CLOSE_REMINDER_NOTIFICATION_TYPE,
		title="آخر تنبيه: نصف ساعة على إغلاق الفرع"
		if final
		else "تنبيه: ساعتان على إغلاق الفرع — صفّوا البنود المفتوحة",
		body=close_reminder_body(profile, blockers),
		notification_id=f"shift_close_reminder:{profile}:{stage}",
		context="shift_close_reminder",
		extra={"pos_profile": profile, "stage": stage},
	)


REMINDER_ITEMS_PER_CATEGORY = 3


def close_reminder_body(profile: str, blockers: dict[str, Any]) -> str:
	"""One header line, then one line per blocking category naming its first items."""
	lines = [f"{profile} · {blockers.get('total')} بند مفتوح يمنع إغلاق الوردية"]
	for cat in blockers.get("categories") or []:
		count = int(cat.get("count") or 0)
		if count <= 0:
			continue
		label = CATEGORY_LABELS.get(cat.get("key"), (cat.get("key"), cat.get("key")))[1]
		shown = []
		for item in (cat.get("items") or [])[:REMINDER_ITEMS_PER_CATEGORY]:
			text = str(item.get("label") or item.get("ref") or "").strip()
			detail = str(item.get("detail") or "").strip()
			if text:
				shown.append(f"{text} ({detail})" if detail else text)
		more = count - len(shown)
		tail = f" +{more}" if shown and more > 0 else ""
		lines.append(f"{label} ({count}): {'، '.join(shown)}{tail}" if shown else f"{label}: {count}")
	return "\n".join(lines)


def run_reminders(now: datetime | None = None) -> dict[str, int]:
	"""Scheduler entry point. Never raises."""
	summary = {"branches": 0, "negative_stock_reminder": 0, "shift_close_reminder": 0}
	try:
		now = now or now_datetime()
		timings = load_timings()
		if not timings:
			return summary
		memo: dict[str, set[str]] = {}

		def open_profiles() -> set[str]:
			if "rows" not in memo:
				memo["rows"] = _open_shift_profiles()
			return memo["rows"]

		from jarz_pos.utils.branches import is_factory_desk

		for profile, days in sorted(timings.items()):
			try:
				# The Factory Desk has no shift to close (feature factory-desk). It
				# is created without a timetable; this keeps a timetable added by
				# hand from waking anyone about a desk "closing".
				if is_factory_desk(profile):
					continue
				window = current_window(days, now)
				if not window:
					continue
				summary["branches"] += 1
				_remind_branch(profile, window, now, summary, open_profiles)
			except Exception:
				_safe_log("shift_close_reminder_branch_failed")
	except Exception:
		_safe_log("shift_close_reminders_failed")
	return summary


def _remind_branch(
	profile: str,
	window: dict[str, Any],
	now: datetime,
	summary: dict[str, int],
	open_profiles,
) -> None:
	# 1. Negative stock while the branch is trading: at most once an hour.
	try:
		negative = collect_negative_stock(profile, blocking_only=False)
	except Exception:
		_safe_log("shift_close_reminder_negative_failed")
		negative = []
	if negative and claim(f"neg:{profile}", NEG_REMINDER_TTL_SECONDS):
		_send_negative_stock_reminder(profile, negative)
		summary["negative_stock_reminder"] += 1

	# 2. The closing countdown: only a branch with an open shift and open items.
	stage = pre_close_stage(now, window["end"])
	if not stage or not gates_enabled() or profile not in open_profiles():
		return
	blockers = collect_close_blockers(profile)
	if not blockers["blocked"]:
		return
	day_key = window["business_date"].isoformat()
	early_key = f"close:{profile}:{day_key}:early"
	if stage == "early":
		if not claim(early_key, CLOSE_REMINDER_TTL_SECONDS):
			return
	else:
		# A first run inside the final half hour must not fire the 2h call after it.
		claim(early_key, CLOSE_REMINDER_TTL_SECONDS)
		if not claim(f"close:{profile}:{day_key}:final", CLOSE_REMINDER_TTL_SECONDS):
			return
	_send_close_reminder(profile, stage, blockers)
	summary["shift_close_reminder"] += 1
