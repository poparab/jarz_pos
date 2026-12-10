"""B2B customer label stock tracking, reorder forecasting and alerts.

Most B2B customers sell JARZ product under their own branding, and JARZ prints
those jar labels for them. Printing is outsourced: a batch takes a couple of
*working* days (the print house is closed on the weekly rest day, Friday here),
so running out is never a same-day problem -- it stalls the customer's next order
for the better part of a week. This module is the ledger and the early warning.

Model
-----
``Jarz Customer Label``     one stock of one label: (customer, flavour item,
                            storage location). A customer filled by two branches
                            has a separate stock of each flavour at each branch,
                            and an invoice draws from the branch that filled it.
                            JARZ prints every label, so ``we_print`` is always 1
                            (kept only so older app builds still parse it).
``Jarz Label Movement``     the ledger. On hand is ALWAYS ``SUM(qty)`` over this
                            table -- never a stored counter, which would drift the
                            first time a movement was deleted.
``Jarz Label Print Order``  a print job in flight. An open order suppresses the
                            reorder alert so the same shortage is not announced
                            every morning until the batch lands.

Guarantees mirrored from ``services/consumable_deduction`` and ``crm/*``:

* Imports cleanly with NO top-level ``frappe`` calls.
* Never raises into a document hook or the scheduler -- every public entry point
  is wrapped, and failures are logged with ``log_error`` (not ``logger().info``,
  which is invisible on staging and production).
* Every write is a per-field ``frappe.db.set_value(..., update_modified=False)``
  or a fresh document insert; nothing does a full save of a Single.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Optional

try:
	import frappe
except Exception:  # pragma: no cover - import-time safety, mirrors sibling services
	frappe = None  # type: ignore

LABEL_DOCTYPE = "Jarz Customer Label"
MOVEMENT_DOCTYPE = "Jarz Label Movement"
PRINT_ORDER_DOCTYPE = "Jarz Label Print Order"
SETTINGS_DOCTYPE = "Jarz POS Settings"
SWAP_DOCTYPE = "Jarz Label Swap"
#: Item group that holds OUR printed labels AND other cards (e.g. "Molten
#: Instruction Card 212") that stay in the jar whichever label goes on.
LABEL_ITEM_GROUP = "Labels"


def is_our_jar_label(item_group: Any, item_name: Any) -> bool:
	"""True only for OUR printed jar label: group "Labels" AND name has "jar label".

	Names are inconsistent ("Pistachio Jar Label 212", "Jar label", "Mango  Jar
	Label 330"), so the name is compared lower-cased with whitespace removed.
	"""
	if (item_group or "") != LABEL_ITEM_GROUP:
		return False
	return "jarlabel" in "".join(str(item_name or "").lower().split())

#: Movement types whose sign is fixed. ``Adjustment`` and ``Opening`` are
#: deliberately absent: a stock count corrects in either direction.
_POSITIVE_TYPES = {"Print Received"}
_NEGATIVE_TYPES = {"Consumed", "Scrapped"}

#: Print-order statuses that mean "a batch is already on its way".
OPEN_PRINT_STATUSES = ("Requested", "Printing", "Ready")

#: Status values, most urgent first. Kept in step with the Select options on
#: ``Jarz Customer Label.status`` and with ``LabelStatus`` in the Flutter app.
STATUS_OUT_OF_STOCK = "Out of Stock"
STATUS_REORDER_NOW = "Reorder Now"
STATUS_REORDER_SOON = "Reorder Soon"
STATUS_ON_ORDER = "On Order"
STATUS_OK = "OK"
STATUS_NOT_TRACKED = "Not Tracked"

#: The statuses that put a label on the alert list.
ALERT_STATUSES = (STATUS_OUT_OF_STOCK, STATUS_REORDER_NOW, STATUS_REORDER_SOON)

# Python's ``date.weekday()``: Mon=0 ... Fri=4, Sat=5, Sun=6.
_REST_DAY_SETS: dict[str, set[int]] = {
	"none": set(),
	"friday": {4},
	"friday & saturday": {4, 5},
	"saturday": {5},
	"sunday": {6},
}

#: Defaults applied when the settings field has never been written. ``Jarz POS
#: Settings`` is a Single -- its values live in ``tabSingles``, so a newly added
#: field has no row at all and its DocType default never lands on the existing
#: document. Reading through these fallbacks is the only thing that makes a new
#: field behave the way its form description claims.
DEFAULT_LEAD_DAYS_MIN = 2
DEFAULT_LEAD_DAYS_MAX = 3
DEFAULT_REST_DAY = "Friday"
DEFAULT_BUFFER_DAYS = 3
DEFAULT_USAGE_WINDOW_DAYS = 60
#: Sheet geometry: what the print house fits on one sheet, by jar size.
DEFAULT_SHEET_SMALL = 21
DEFAULT_SHEET_MEDIUM = 18
DEFAULT_SHEET_LARGE = 14
DEFAULT_PRINT_SHEETS = 2
#: Item groups that read as "Small" / "Large" for sheet-size purposes;
#: everything else (including the known "Meduim" typo group) uses the Medium
#: sheet.
_SMALL_GROUPS = {"Small"}
_LARGE_GROUPS = {"Large"}
#: Never divide the usage window by fewer days than this -- a label created
#: yesterday that shipped 400 units would otherwise forecast 400/day.
_MIN_USAGE_DIVISOR_DAYS = 7


# ---------------------------------------------------------------------------
# Small guarded helpers
# ---------------------------------------------------------------------------
def _doctype_exists(name: str) -> bool:
	try:
		return bool(frappe.db.exists("DocType", name))
	except Exception:
		return False


def _int(value: Any, default: int = 0) -> int:
	try:
		if value in (None, ""):
			return default
		return int(float(value))
	except (TypeError, ValueError):
		return default


def _float(value: Any, default: float = 0.0) -> float:
	try:
		if value in (None, ""):
			return default
		return float(value)
	except (TypeError, ValueError):
		return default


def _single_value(fieldname: str) -> Any:
	"""Raw stored value for a settings field, or None when it was never written.

	Deliberately NOT ``frappe.db.get_single_value``. That helper ends with
	``cast_fieldtype(df.fieldtype, val)``, which for ``Int`` and ``Check`` is
	``cint(value)`` — so a field with **no row at all** in ``tabSingles`` comes
	back as ``0``, indistinguishable from an operator who deliberately set 0.

	That is not hypothetical. This module shipped reading through
	``get_single_value``, and the first staging deploy came up with
	``auto_consume=False``, ``alerts_enabled=False`` and ``buffer_days=0`` on a
	site where nobody had touched a thing: the whole feature was dark, quietly,
	while every endpoint answered 200. Only ``label_print_rest_day`` survived,
	because ``Select`` casts through ``cstr(None)`` to ``""`` — which the
	fallbacks below do treat as unset.

	Reading ``tabSingles`` directly is the only way to tell "never configured"
	from "configured to zero", and every default in ``get_label_settings``
	depends on that distinction.
	"""
	try:
		rows = frappe.db.sql(
			"select `value` from `tabSingles` where `doctype`=%s and `field`=%s limit 1",
			(SETTINGS_DOCTYPE, fieldname),
		)
	except Exception:
		return None
	if not rows:
		return None
	value = rows[0][0]
	return None if value is None else value


def _today():
	from frappe.utils import getdate, today

	return getdate(today())


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def get_label_settings() -> dict[str, Any]:
	"""Effective label-printing settings, with defaults for never-written fields.

	Never raises: a site whose ``Jarz POS Settings`` does not yet carry these
	fields gets the documented defaults (2-3 working days, Friday closed, 3 days
	of buffer).
	"""
	lead_min = _int(_single_value("label_print_lead_days_min"), DEFAULT_LEAD_DAYS_MIN)
	lead_max = _int(_single_value("label_print_lead_days_max"), DEFAULT_LEAD_DAYS_MAX)
	if lead_min <= 0:
		lead_min = DEFAULT_LEAD_DAYS_MIN
	if lead_max <= 0:
		lead_max = DEFAULT_LEAD_DAYS_MAX
	if lead_max < lead_min:
		lead_max = lead_min

	rest_raw = _single_value("label_print_rest_day")
	rest_label = str(rest_raw or DEFAULT_REST_DAY).strip() or DEFAULT_REST_DAY
	rest_days = _REST_DAY_SETS.get(rest_label.lower())
	if rest_days is None:
		rest_days = _REST_DAY_SETS[DEFAULT_REST_DAY.lower()]
		rest_label = DEFAULT_REST_DAY

	buffer_days = _int(_single_value("label_reorder_buffer_days"), DEFAULT_BUFFER_DAYS)
	if buffer_days < 0:
		buffer_days = DEFAULT_BUFFER_DAYS

	auto_raw = _single_value("label_auto_consume_on_invoice")
	alerts_raw = _single_value("label_alerts_enabled")

	return {
		"lead_days_min": lead_min,
		"lead_days_max": lead_max,
		"rest_day": rest_label,
		"rest_weekdays": set(rest_days),
		"buffer_days": buffer_days,
		# Both default ON when never written. That is safe because the feature is
		# inert until somebody creates a Jarz Customer Label: a site with no
		# labels consumes nothing and alerts on nothing, so there is no dark flag
		# anyone has to remember to switch on later.
		"auto_consume": True if auto_raw in (None, "") else bool(_int(auto_raw, 1)),
		"alerts_enabled": True if alerts_raw in (None, "") else bool(_int(alerts_raw, 1)),
		"usage_window_days": DEFAULT_USAGE_WINDOW_DAYS,
		"sheet_small": _int(_single_value("labels_per_sheet_small"), DEFAULT_SHEET_SMALL)
		or DEFAULT_SHEET_SMALL,
		"sheet_medium": _int(_single_value("labels_per_sheet_medium"), DEFAULT_SHEET_MEDIUM)
		or DEFAULT_SHEET_MEDIUM,
		"sheet_large": _int(_single_value("labels_per_sheet_large"), DEFAULT_SHEET_LARGE)
		or DEFAULT_SHEET_LARGE,
		"default_print_sheets": _int(_single_value("label_default_print_sheets"), DEFAULT_PRINT_SHEETS)
		or DEFAULT_PRINT_SHEETS,
		# COGS journal posting defaults ON, same never-written logic as the
		# other two flags (safe: no GL is touched until a movement has value).
		"post_cogs": True
		if (cogs_raw := _single_value("label_post_cogs_journal")) in (None, "")
		else bool(_int(cogs_raw, 1)),
		"inventory_account": str(_single_value("label_inventory_account") or "").strip(),
		"cogs_account": str(_single_value("label_cogs_account") or "").strip(),
		"printing_item": str(_single_value("label_printing_item") or "").strip(),
	}


def labels_per_sheet_for(label_row: dict[str, Any], *, settings: dict[str, Any] | None = None) -> int:
	"""Labels on one printed sheet for this design.

	The per-label override wins; otherwise the size decides — the print house
	fits 21 Small, 18 Medium or 14 Large labels on a sheet. Size comes from the
	flavour item's group; Small and Large use their own sheet counts, and
	anything that is neither is treated as Medium (which also covers the known
	"Meduim" typo group).
	"""
	settings = settings or get_label_settings()
	override = _int(label_row.get("labels_per_sheet"))
	if override > 0:
		return override
	size = str(label_row.get("size") or "").strip()
	if size in _SMALL_GROUPS:
		return _int(settings.get("sheet_small"), DEFAULT_SHEET_SMALL) or DEFAULT_SHEET_SMALL
	if size in _LARGE_GROUPS:
		return _int(settings.get("sheet_large"), DEFAULT_SHEET_LARGE) or DEFAULT_SHEET_LARGE
	return _int(settings.get("sheet_medium"), DEFAULT_SHEET_MEDIUM) or DEFAULT_SHEET_MEDIUM


# ---------------------------------------------------------------------------
# Working-day date maths
# ---------------------------------------------------------------------------
def add_working_days(start_date: Any, days: int, rest_weekdays: Iterable[int] | None = None):
	"""Return *start_date* advanced by *days*, skipping the weekly rest day(s).

	``add_working_days("2026-08-19", 3, {4})`` -- Wednesday plus three printing
	days with Friday closed -- is Sunday 2026-08-23, not Saturday the 22nd.

	A rest-day set covering the whole week would loop forever, so the walk is
	bounded; in that (misconfigured) case it degrades to a plain calendar add.
	"""
	from frappe.utils import add_days, getdate

	current = getdate(start_date)
	remaining = _int(days, 0)
	if remaining <= 0:
		return current

	rest = {int(d) for d in (rest_weekdays or set())}
	if not rest or len(rest) >= 7:
		return getdate(add_days(current, remaining))

	guard = remaining * 7 + 14  # generous, but bounded
	while remaining > 0 and guard > 0:
		guard -= 1
		current = getdate(add_days(current, 1))
		if current.weekday() not in rest:
			remaining -= 1
	return current


def expected_ready_date(requested_on: Any = None, *, settings: dict[str, Any] | None = None):
	"""Date a batch requested on *requested_on* is expected to be ready.

	Uses the slower end of the lead time on purpose: the date a planner needs to
	promise against is the late one, not the optimistic one.
	"""
	settings = settings or get_label_settings()
	from frappe.utils import getdate

	start = getdate(requested_on) if requested_on else _today()
	return add_working_days(start, settings["lead_days_max"], settings["rest_weekdays"])


def lead_time_calendar_days(from_date: Any = None, *, settings: dict[str, Any] | None = None) -> int:
	"""Lead time expressed in *calendar* days from *from_date*.

	Days of cover are calendar days -- the customer keeps ordering through the
	rest day -- so the reorder threshold has to be calendar days too. Ordering on
	a Wednesday with Friday closed puts a three-working-day batch four calendar
	days out, and that extra day is exactly what this converts.
	"""
	from frappe.utils import date_diff, getdate

	settings = settings or get_label_settings()
	start = getdate(from_date) if from_date else _today()
	ready = add_working_days(start, settings["lead_days_max"], settings["rest_weekdays"])
	try:
		return max(_int(date_diff(ready, start), settings["lead_days_max"]), 0)
	except Exception:
		return settings["lead_days_max"]


# ---------------------------------------------------------------------------
# Ledger reads
# ---------------------------------------------------------------------------
def get_position(label_name: str) -> dict[str, Any]:
	"""On-hand count AND value for one label, both summed over the ledger.

	``avg_cost`` is the weighted average of what is left: total value over total
	quantity. It is what a consumption movement prices at, so the Labels
	Inventory account drains at exactly the rate stock was booked in at, and a
	fully-consumed label leaves the account at zero rather than a residue.
	"""
	empty = {"on_hand": 0, "value": 0.0, "avg_cost": 0.0}
	if not label_name or not _doctype_exists(MOVEMENT_DOCTYPE):
		return empty
	try:
		rows = frappe.get_all(
			MOVEMENT_DOCTYPE,
			filters={"label": label_name},
			fields=["qty", "value"],
			limit_page_length=0,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"label_stock: position read failed for {label_name}")
		return empty
	on_hand = sum(_int(r.get("qty")) for r in rows or [])
	value = round(sum(_float(r.get("value")) for r in rows or []), 2)
	avg = round(value / on_hand, 4) if on_hand > 0 and value > 0 else 0.0
	return {"on_hand": on_hand, "value": value, "avg_cost": avg}


def get_on_hand(label_name: str) -> int:
	"""Current on-hand count for one label: ``SUM(qty)`` over its movements."""
	return get_position(label_name)["on_hand"]


def get_usage_stats(label_name: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
	"""Consumption rate for one label over the trailing usage window.

	The divisor is the *observed* span rather than the full window, floored at a
	week, so a label that started shipping three days ago does not forecast its
	first order as a daily rate.
	"""
	settings = settings or get_label_settings()
	empty = {
		"consumed": 0,
		"window_days": 0,
		"avg_daily_usage": 0.0,
		"first_movement_on": None,
		"last_movement_on": None,
	}
	if not label_name or not _doctype_exists(MOVEMENT_DOCTYPE):
		return empty

	from frappe.utils import add_days, date_diff, getdate

	today = _today()
	window = _int(settings.get("usage_window_days"), DEFAULT_USAGE_WINDOW_DAYS)
	window_start = getdate(add_days(today, -window))

	try:
		rows = frappe.get_all(
			MOVEMENT_DOCTYPE,
			filters={
				"label": label_name,
				"movement_type": "Consumed",
				"posting_date": [">=", window_start],
			},
			fields=["qty", "posting_date"],
			limit_page_length=0,
		)
		latest = frappe.get_all(
			MOVEMENT_DOCTYPE,
			filters={"label": label_name},
			fields=["posting_date"],
			order_by="posting_date desc",
			limit_page_length=1,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"label_stock: usage read failed for {label_name}")
		return empty

	consumed = sum(abs(_int(r.get("qty"))) for r in rows or [])
	dates = [getdate(r.get("posting_date")) for r in rows or [] if r.get("posting_date")]
	first = min(dates) if dates else None

	if first:
		try:
			span = _int(date_diff(today, first), 0) + 1
		except Exception:
			span = _MIN_USAGE_DIVISOR_DAYS
	else:
		span = 0

	divisor = max(span, _MIN_USAGE_DIVISOR_DAYS)
	avg = round(consumed / divisor, 4) if consumed else 0.0

	return {
		"consumed": consumed,
		"window_days": span,
		"avg_daily_usage": avg,
		"first_movement_on": str(first) if first else None,
		"last_movement_on": str(latest[0].get("posting_date")) if latest else None,
	}


def get_open_print_orders(label_name: str) -> list[dict[str, Any]]:
	"""Print orders for *label_name* that have not landed or been cancelled."""
	if not label_name or not _doctype_exists(PRINT_ORDER_DOCTYPE):
		return []
	try:
		return frappe.get_all(
			PRINT_ORDER_DOCTYPE,
			filters={"label": label_name, "status": ["in", list(OPEN_PRINT_STATUSES)]},
			fields=[
				"name",
				"qty",
				"qty_sheets",
				"status",
				"requested_on",
				"expected_ready_date",
				"printer_name",
			],
			order_by="expected_ready_date asc",
			limit_page_length=0,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"label_stock: open print orders failed for {label_name}")
		return []


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def compute_status(
	*,
	tracked: bool,
	on_hand: int,
	min_stock: int,
	avg_daily_usage: float,
	lead_days: int,
	buffer_days: int,
	has_open_print_order: bool,
) -> str:
	"""Pure status decision -- no DB access, so it is directly unit-testable.

	The order of the checks *is* the business rule:

	1. Untracked labels (the customer prints their own, or the design is retired)
	   never get a status other than ``Not Tracked``.
	2. Zero or negative on hand is ``Out of Stock`` *even when a batch is on its
	   way*. A print order arriving Sunday does not make Thursday less broken.
	3. Below the safety floor, or fewer days of cover than the print lead time,
	   is ``Reorder Now``: by the time a batch ordered today lands, the shelf is
	   already empty.
	4. Within the lead time plus the buffer is ``Reorder Soon``.
	5. An open print order downgrades 3 and 4 to ``On Order``, so the same
	   shortage is not re-announced every morning until it lands.
	"""
	if not tracked:
		return STATUS_NOT_TRACKED
	if on_hand <= 0:
		return STATUS_OUT_OF_STOCK

	cover = (on_hand / avg_daily_usage) if avg_daily_usage > 0 else None

	if on_hand <= min_stock or (cover is not None and cover <= lead_days):
		return STATUS_ON_ORDER if has_open_print_order else STATUS_REORDER_NOW
	if cover is not None and cover <= (lead_days + buffer_days):
		return STATUS_ON_ORDER if has_open_print_order else STATUS_REORDER_SOON
	return STATUS_OK


def build_snapshot(label_row: dict[str, Any], *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
	"""Full computed picture of one label -- the single source of truth for status.

	Used by the API, by ``refresh_label`` and by the daily alert, so the three can
	never disagree about what "Reorder Now" means.
	"""
	settings = settings or get_label_settings()
	name = label_row.get("name")

	# JARZ prints every label, so "Not Tracked" now means disabled and nothing else.
	tracked = bool(_int(label_row.get("enabled"), 1))
	position = get_position(name)
	on_hand = position["on_hand"]
	usage = get_usage_stats(name, settings=settings)
	open_orders = get_open_print_orders(name)
	lead_days = lead_time_calendar_days(settings=settings)
	buffer_days = _int(settings.get("buffer_days"), DEFAULT_BUFFER_DAYS)
	min_stock = _int(label_row.get("min_stock_qty"))
	avg = _float(usage.get("avg_daily_usage"))

	status = compute_status(
		tracked=tracked,
		on_hand=on_hand,
		min_stock=min_stock,
		avg_daily_usage=avg,
		lead_days=lead_days,
		buffer_days=buffer_days,
		has_open_print_order=bool(open_orders),
	)

	days_of_cover = round(on_hand / avg, 1) if avg > 0 else None
	per_sheet = labels_per_sheet_for(label_row, settings=settings)
	default_sheets = _int(label_row.get("default_print_sheets")) or _int(
		settings.get("default_print_sheets"), DEFAULT_PRINT_SHEETS
	)
	# How many labels are needed: enough to cover twice the lead-time-plus-
	# buffer horizon, or at least back up to the safety floor -- then expressed
	# in whole sheets, floored at the design's usual batch. The printer sells
	# sheets, so the suggestion must be something you can actually order.
	target_cover = avg * (lead_days + buffer_days) * 2
	needed_labels = int(max(round(target_cover) - on_hand, min_stock - on_hand, 0))
	needed_sheets = -(-needed_labels // per_sheet) if needed_labels > 0 else 0  # ceil
	suggested_sheets = max(needed_sheets, default_sheets if status in ALERT_STATUSES else needed_sheets)

	return {
		"name": name,
		"customer": label_row.get("customer"),
		"customer_name": label_row.get("customer_name") or label_row.get("customer"),
		"label_title": label_row.get("label_title") or label_row.get("item") or "Default",
		"item": label_row.get("item"),
		"size": label_row.get("size"),
		"storage_location": label_row.get("storage_location"),
		"enabled": bool(_int(label_row.get("enabled"), 1)),
		# Always True; kept in the payload so older app builds still parse it.
		"we_print": True,
		"tracked": tracked,
		"labels_per_unit": _float(label_row.get("labels_per_unit"), 1.0) or 1.0,
		"labels_per_sheet": per_sheet,
		"default_print_sheets": default_sheets,
		"on_hand_qty": on_hand,
		"min_stock_qty": min_stock,
		"stock_value": position["value"],
		"avg_cost_per_label": position["avg_cost"],
		"suggested_print_sheets": suggested_sheets,
		"suggested_print_qty": suggested_sheets * per_sheet,
		"avg_daily_usage": avg,
		"days_of_cover": days_of_cover,
		"consumed_in_window": _int(usage.get("consumed")),
		"usage_window_days": _int(usage.get("window_days")),
		"status": status,
		"needs_attention": status in ALERT_STATUSES,
		"lead_days": lead_days,
		"lead_days_min": _int(settings.get("lead_days_min"), DEFAULT_LEAD_DAYS_MIN),
		"lead_days_max": _int(settings.get("lead_days_max"), DEFAULT_LEAD_DAYS_MAX),
		"rest_day": settings.get("rest_day"),
		"expected_ready_if_ordered_today": str(expected_ready_date(settings=settings)),
		"runs_out_on": _runs_out_on(on_hand, avg),
		"open_print_orders": [
			{
				"name": o.get("name"),
				"qty": _int(o.get("qty")),
				"qty_sheets": _int(o.get("qty_sheets")),
				"status": o.get("status"),
				"requested_on": str(o.get("requested_on") or "") or None,
				"expected_ready_date": str(o.get("expected_ready_date") or "") or None,
				"printer_name": o.get("printer_name"),
			}
			for o in open_orders
		],
		"last_movement_on": usage.get("last_movement_on"),
		"last_counted_on": str(label_row.get("last_counted_on") or "") or None,
		"notes": label_row.get("notes"),
	}


def _runs_out_on(on_hand: int, avg_daily_usage: float) -> str | None:
	"""Projected stock-out date, or None when usage is unknown."""
	if avg_daily_usage <= 0 or on_hand <= 0:
		return None
	from frappe.utils import add_days

	try:
		return str(add_days(_today(), int(on_hand / avg_daily_usage)))
	except Exception:
		return None


def write_snapshot(snapshot: dict[str, Any]) -> None:
	"""Persist an already-computed snapshot onto its label's cached columns.

	Split out from ``refresh_label`` so a caller that has just built a snapshot
	can write *that* one rather than compute a second. It is not only cheaper:
	recomputing would leave the status written to the row free to disagree with
	the status the caller acted on, which for the daily alert means announcing
	one thing and recording another.

	Writes are per-field with ``update_modified=False`` so a refresh never shows
	up as an edit in the version history.
	"""
	name = snapshot.get("name")
	if not name:
		return
	updates = {
		"on_hand_qty": snapshot["on_hand_qty"],
		"avg_daily_usage": snapshot["avg_daily_usage"],
		"days_of_cover": snapshot["days_of_cover"] or 0,
		"status": snapshot["status"],
		"last_movement_on": snapshot["last_movement_on"],
		"avg_cost_per_label": snapshot.get("avg_cost_per_label") or 0,
		"stock_value": snapshot.get("stock_value") or 0,
	}
	for field, value in updates.items():
		frappe.db.set_value(LABEL_DOCTYPE, name, field, value, update_modified=False)


def refresh_label(label_name: str) -> dict[str, Any] | None:
	"""Recompute the cached columns on one label and write them back.

	The cached values exist only so Desk list views and reports can sort and
	filter; every read path recomputes from the ledger anyway.
	"""
	if not frappe or not label_name or not _doctype_exists(LABEL_DOCTYPE):
		return None
	try:
		row = frappe.db.get_value(
			LABEL_DOCTYPE,
			label_name,
			[
				"name",
				"customer",
				"customer_name",
				"label_title",
				"item",
				"size",
				"storage_location",
				"enabled",
				"we_print",
				"labels_per_unit",
				"labels_per_sheet",
				"default_print_sheets",
				"min_stock_qty",
				"last_counted_on",
				"notes",
			],
			as_dict=True,
		)
		if not row:
			return None

		snapshot = build_snapshot(row)
		write_snapshot(snapshot)
		return snapshot
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"label_stock: refresh failed for {label_name}")
		return None


# ---------------------------------------------------------------------------
# Ledger writes
# ---------------------------------------------------------------------------
def _lock_label(label: str) -> None:
	"""Serialise ledger writes per label.

	Every write reads the position (on hand, value) and prices off it; two
	sales submitted at once must not both see the same last labels and both
	take the shelf's whole value. Frappe runs each request in one transaction,
	so the row lock holds until that request commits.
	"""
	try:
		frappe.db.sql("select name from `tabJarz Customer Label` where name=%s for update", (label,))
	except Exception:
		pass  # a missing table/row is not a reason to block the write


def post_movement(
	*,
	label: str,
	movement_type: str,
	qty: int,
	posting_date: Any = None,
	reference_doctype: str | None = None,
	reference_name: str | None = None,
	print_order: str | None = None,
	remarks: str | None = None,
	unit_cost: float | None = None,
	post_gl: bool = True,
	refresh: bool = True,
) -> str | None:
	"""Insert one ledger row, mirror its value into the GL, refresh the label.

	*qty* is signed by the caller for ``Adjustment`` and ``Opening``; for the
	fixed-sign types the sign is forced here, so a caller cannot post a positive
	``Consumed``.

	Valuation: a receipt (``Print Received``) prices at the *unit_cost* the
	caller passes (the batch's actual printed cost — 0 when the batch was
	received unbilled). Every other movement prices at the label's current
	weighted-average cost, so consumption, scrap and count corrections drain
	the inventory value at the rate it was booked in.

	GL: any movement whose value is non-zero and that is NOT funded by a
	Purchase Invoice is mirrored into a Journal Entry between the Labels
	Inventory and Label Cost accounts (see ``_post_value_journal``). Receipts
	ARE PI-funded — the supplier invoice already debited the inventory account —
	so ``post_gl=False`` on those, or double-counting would follow.
	"""
	if not frappe or not label:
		return None
	qty = _int(qty)
	if qty == 0:
		return None

	if movement_type in _POSITIVE_TYPES:
		qty = abs(qty)
	elif movement_type in _NEGATIVE_TYPES:
		qty = -abs(qty)

	_lock_label(label)
	position = get_position(label) if (unit_cost is None or qty < 0) else None
	if unit_cost is None:
		unit_cost = position["avg_cost"]
	unit_cost = round(max(_float(unit_cost), 0.0), 4)
	value = round(qty * unit_cost, 2)
	if qty < 0 and position and position["on_hand"] > 0 and position["on_hand"] + qty <= 0:
		# This movement empties the shelf, so it takes ALL the value that is
		# left, not qty x a rounded average. Otherwise the rounding residue --
		# or a late bill's value that arrived after most labels were gone --
		# would sit in Labels Inventory forever against zero labels. Whatever
		# its sign: a negative residue cleared here is the only way one ends.
		value = -round(_float(position["value"]), 2)

	doc = frappe.new_doc(MOVEMENT_DOCTYPE)
	doc.label = label
	doc.movement_type = movement_type
	doc.qty = qty
	doc.unit_cost = unit_cost
	doc.value = value
	doc.posting_date = posting_date or _today()
	if reference_doctype:
		doc.reference_doctype = reference_doctype
	if reference_name:
		doc.reference_name = reference_name
	if print_order:
		doc.print_order = print_order
	if remarks:
		doc.remarks = remarks
	doc.flags.ignore_permissions = True
	doc.insert(ignore_permissions=True)

	if post_gl and value:
		_post_value_journal(doc)

	if refresh:
		refresh_label(label)
	return doc.name


def _post_value_journal(movement: Any, *, strict: bool = False) -> None:
	"""Mirror one movement's value into the GL: inventory <-> label COGS.

	Negative value (labels leaving the shelf) debits Label Cost and credits
	Labels Inventory; positive non-PI value (a return, an upward count
	correction) reverses that. The invariant this maintains: the Labels
	Inventory account balance equals ``SUM(value)`` over the movement ledger.

	Never raises — a GL hiccup must not block the sale or the count that
	produced the movement. A movement whose JE failed simply has no
	``journal_entry`` set, which is the queryable signature of the gap.
	"""
	try:
		settings = get_label_settings()
		if not settings["post_cogs"]:
			return
		inventory = settings["inventory_account"]
		cogs = settings["cogs_account"]
		if not inventory or not cogs:
			return  # accounts not configured yet: count-only mode
		if not frappe.db.exists("Account", inventory) or not frappe.db.exists("Account", cogs):
			frappe.log_error(
				f"label_stock: GL accounts missing ({inventory} / {cogs}); JE skipped "
				f"for {movement.name}",
				"label_stock: JE accounts missing",
			)
			return

		amount = abs(_float(movement.value))
		if not amount:
			return
		outgoing = _float(movement.value) < 0

		company = frappe.db.get_value("Account", inventory, "company")
		je = frappe.new_doc("Journal Entry")
		je.voucher_type = "Journal Entry"
		je.company = company
		je.posting_date = movement.posting_date or _today()
		je.user_remark = (
			f"Label {'consumption' if outgoing else 'return'}: {movement.qty} "
			f"label(s) on {movement.label}"
			+ (f" ({movement.reference_name})" if movement.get("reference_name") else "")
		)
		je.append(
			"accounts",
			{
				"account": cogs if outgoing else inventory,
				"debit_in_account_currency": amount,
			},
		)
		je.append(
			"accounts",
			{
				"account": inventory if outgoing else cogs,
				"credit_in_account_currency": amount,
			},
		)
		je.flags.ignore_permissions = True
		je.insert(ignore_permissions=True)
		je.submit()

		frappe.db.set_value(MOVEMENT_DOCTYPE, movement.name, "journal_entry", je.name, update_modified=False)
	except Exception:
		if strict:
			# Bill-side revaluations run inside the Purchase Invoice's own
			# submit/cancel: failing it is honest, a ledger row whose JE is
			# missing is not.
			raise
		frappe.log_error(
			frappe.get_traceback(),
			f"label_stock: COGS journal failed for movement {getattr(movement, 'name', '?')}",
		)


# ---------------------------------------------------------------------------
# Batch valuation: receipt, bill and bill cancellation
# ---------------------------------------------------------------------------
#
# One rule keeps the ledger and the Labels Inventory account equal whatever
# order things happen in: a batch's value in the ledger is what its supplier
# Purchase Invoice put on the balance sheet -- the billed net amount while a
# live PI is linked, and ZERO while none is. A receipt of an unbilled batch
# therefore books its labels at no cost, and the value arrives with the bill.
#
# When the value changes after the labels are already on the shelf (billed
# late, bill cancelled), part of the batch may have been used up. That share
# is not inventory any more, it is cost of sales, so it goes straight to Label
# Cost through a Journal Entry instead of being loaded onto the labels that
# happen to be left -- which, when none are left, stranded it in the asset
# account for good.


def batch_booked_value(print_order: str) -> float:
	"""Value this batch currently carries in the ledger (receipt + revaluations)."""
	if not print_order:
		return 0.0
	rows = frappe.get_all(
		MOVEMENT_DOCTYPE,
		filters={"print_order": print_order},
		fields=["value"],
		limit_page_length=0,
	)
	return round(sum(_float(r.get("value")) for r in rows or []), 2)


def batch_target_value(po: Any) -> float:
	"""What the batch should carry: its billed amount while a PI is linked, else 0."""
	if not po.get("purchase_invoice"):
		return 0.0
	return round(max(_float(po.get("total_cost")), 0.0), 2)


def consumed_share(received_qty: int, on_hand: int) -> float:
	"""Fraction of a received batch that is no longer on the shelf.

	Labels are pooled at weighted-average cost, so which physical labels left
	is unknowable; the batch is taken to be the stock still on hand first.
	That is the choice that never strands value: if nothing is left the whole
	batch counts as used, and if at least a batch's worth is left none of it does.
	"""
	received = _int(received_qty)
	if received <= 0:
		return 0.0
	left = max(_int(on_hand), 0)
	return max(received - left, 0) / received


def expensed_on_revaluation(*, difference: float, share: float, pool_value: float, on_hand: int) -> float:
	"""How much of a revaluation goes to Label Cost instead of the shelf.

	Normally the batch's used share. Two limits keep the pool honest, because
	labels from several batches share one average cost and the share is only
	an estimate: with nothing on the shelf the pool must end at exactly zero,
	and with labels on it the pool must never go negative -- a negative pool
	prices at zero and would stay stuck forever.
	"""
	expensed = round(difference * share, 2)
	after = round(_float(pool_value) + difference - expensed, 2)
	if _int(on_hand) <= 0 or after < 0:
		expensed = round(_float(pool_value) + difference, 2)
	return expensed


def sync_batch_value(
	po: Any, *, reference_doctype: str | None = None, reference_name: str | None = None
) -> float:
	"""Bring a received batch's ledger value to its target; return the change.

	Posts at most two rows, both zero-quantity:
	  * a revaluation tagged with the print order and NO Journal Entry -- the
	    Purchase Invoice (or its cancellation) is the GL side of that value;
	  * for the share of the batch already consumed, a Label Cost row with a
	    Journal Entry, so that share lands in cost of sales now.
	A batch that was never received has no value in the ledger to adjust: its
	receipt will be booked at the right cost when it lands.
	"""
	name = po.get("name")
	if not name or not frappe.db.exists(
		MOVEMENT_DOCTYPE, {"print_order": name, "movement_type": "Print Received"}
	):
		return 0.0

	difference = round(batch_target_value(po) - batch_booked_value(name), 2)
	if abs(difference) < 0.01:
		return 0.0

	label = po.get("label")
	ref_dt = reference_doctype or PRINT_ORDER_DOCTYPE
	ref_name = reference_name or name
	_lock_label(label)
	received = _int(
		frappe.db.get_value(MOVEMENT_DOCTYPE, {"print_order": name, "movement_type": "Print Received"}, "qty")
	)
	position = get_position(label)
	on_hand = position["on_hand"]
	share = consumed_share(received, on_hand)

	_insert_value_row(
		label=label,
		value=difference,
		print_order=name,
		reference_doctype=ref_dt,
		reference_name=ref_name,
		remarks=f"Revaluation: batch {name} now carries {batch_target_value(po):.2f}",
	)

	expensed = expensed_on_revaluation(
		difference=difference, share=share, pool_value=position["value"], on_hand=on_hand
	)
	if abs(expensed) >= 0.01:
		row = _insert_value_row(
			label=label,
			value=-expensed,
			print_order=None,
			reference_doctype=ref_dt,
			reference_name=ref_name,
			remarks=(
				f"Batch {name}: {share:.0%} of it was already used, so " f"{expensed:.2f} goes to label cost"
			),
		)
		_post_value_journal(row, strict=True)

	refresh_label(label)
	return difference


def _insert_value_row(
	*,
	label: str,
	value: float,
	print_order: str | None,
	reference_doctype: str,
	reference_name: str,
	remarks: str,
) -> Any:
	"""A zero-quantity, value-only ledger row (post_movement refuses qty 0)."""
	doc = frappe.new_doc(MOVEMENT_DOCTYPE)
	doc.label = label
	doc.movement_type = "Adjustment"
	doc.qty = 0
	doc.unit_cost = 0
	doc.value = round(value, 2)
	doc.posting_date = _today()
	doc.reference_doctype = reference_doctype
	doc.reference_name = reference_name
	if print_order:
		doc.print_order = print_order
	doc.remarks = remarks
	doc.flags.ignore_permissions = True
	doc.flags.allow_zero_qty = True
	doc.insert(ignore_permissions=True)
	return doc


def _pi_label_amount(pi: Any, settings: dict[str, Any] | None = None) -> float:
	"""Net amount the PI put on Labels Inventory for the printing item (VAT excluded).

	Counts only lines that are BOTH the printing item AND booked to the
	inventory account: a bill amended in Desk onto another account never
	reached Labels Inventory, so the ledger must not claim it did. Signed, so a
	debit note (negative qty) comes back negative.
	"""
	settings = settings or get_label_settings()
	item = settings.get("printing_item")
	account = settings.get("inventory_account")
	if not item:
		return 0.0
	total = 0.0
	for row in getattr(pi, "items", None) or []:
		if getattr(row, "item_code", None) != item:
			continue
		if account and getattr(row, "expense_account", None) != account:
			continue
		total += _float(getattr(row, "base_net_amount", None) or getattr(row, "net_amount", 0))
	return round(total, 2)


def billed_amount(purchase_invoice: str) -> float:
	"""The bill's label value net of every submitted debit note against it."""
	settings = get_label_settings()
	total = _pi_label_amount(frappe.get_doc("Purchase Invoice", purchase_invoice), settings)
	for name in (
		frappe.get_all(
			"Purchase Invoice",
			filters={"return_against": purchase_invoice, "docstatus": 1, "is_return": 1},
			pluck="name",
		)
		or []
	):
		total += _pi_label_amount(frappe.get_doc("Purchase Invoice", name), settings)
	return round(total, 2)


def _print_order_for_pi(pi: Any) -> str | None:
	"""The print order a PI bills: by link first, then by the idempotency key.

	The key (``label-po-<name>``) is what ``bill_print_order`` stamps, and an
	amended PI inherits it -- so a bill re-issued in Desk still finds its batch.
	"""
	linked = frappe.db.get_value(PRINT_ORDER_DOCTYPE, {"purchase_invoice": pi.name}, "name")
	if linked:
		return linked
	key = str(getattr(pi, "custom_jarz_idempotency_key", "") or "")
	if key.startswith("label-po-"):
		candidate = key[len("label-po-") :]
		if frappe.db.exists(PRINT_ORDER_DOCTYPE, candidate):
			return candidate
	return None


def link_bill(print_order: str, purchase_invoice: str) -> dict[str, Any]:
	"""Attach a submitted PI to its batch and bring the batch's value in line.

	Idempotent: linking the PI that is already linked only re-syncs value.
	Refuses a second, different live PI -- a batch is billed once.
	"""
	po = frappe.get_doc(PRINT_ORDER_DOCTYPE, print_order)
	if po.status == "Cancelled":
		frappe.throw(f"{print_order} is cancelled and cannot be billed.")
	current = po.purchase_invoice
	if current and current != purchase_invoice:
		if frappe.db.get_value("Purchase Invoice", current, "docstatus") == 1:
			frappe.throw(f"{print_order} is already billed on {current}.")

	supplier = frappe.db.get_value("Purchase Invoice", purchase_invoice, "supplier")
	amount = billed_amount(purchase_invoice)
	# update_modified=True on purpose: a Desk form opened before this link
	# must fail its stale-timestamp check rather than save the link away.
	frappe.db.set_value(
		PRINT_ORDER_DOCTYPE,
		print_order,
		{
			"purchase_invoice": purchase_invoice,
			"billing_status": "Billed",
			"total_cost": amount,
			"supplier": supplier,
		},
	)
	po.reload()
	_recompute_cost_per_label(po)
	sync_batch_value(po, reference_doctype="Purchase Invoice", reference_name=purchase_invoice)
	return {"print_order": print_order, "purchase_invoice": purchase_invoice, "amount": amount}


def _recompute_cost_per_label(po: Any) -> None:
	received = _int(po.get("received_qty"))
	total = _float(po.get("total_cost"))
	cpl = round(total / received, 4) if received > 0 and total > 0 else 0
	frappe.db.set_value(PRINT_ORDER_DOCTYPE, po.name, "cost_per_label", cpl)
	po.cost_per_label = cpl


def link_bill_on_purchase_invoice_submit(doc: Any, method: str | None = None) -> None:
	"""A PI for a label batch that was submitted outside ``bill_print_order``.

	Covers an amended bill re-issued in Desk after the original was cancelled:
	without this the batch would read Unbilled with its bill sitting right there.
	``bill_print_order`` itself also lands here first; ``link_bill`` is
	idempotent, so the second call it makes is a no-op.
	"""
	if not frappe or not _doctype_exists(PRINT_ORDER_DOCTYPE):
		return
	if _int(getattr(doc, "is_return", 0)):
		_resync_after_debit_note(doc)
		return
	po_name = _print_order_for_pi(doc)
	if not po_name:
		return
	current = frappe.db.get_value(PRINT_ORDER_DOCTYPE, po_name, "purchase_invoice")
	if current and current != doc.name and frappe.db.get_value("Purchase Invoice", current, "docstatus") == 1:
		return  # batch billed on another live PI: leave it to a human
	link_bill(po_name, doc.name)


def unlink_bill_on_purchase_invoice_cancel(doc: Any, method: str | None = None) -> None:
	"""The printer's bill was cancelled: the batch is unbilled again.

	Its value comes back out of the ledger -- the share still on the shelf
	simply stops being inventory (the PI's reversal is the GL side of that),
	and the share already used has its Label Cost reversed by Journal Entry.

	Unlike the sale-side hooks this one RAISES on failure: a PI cancellation
	that left the batch billed in the ledger would break the one invariant the
	feature rests on, and the transaction rolling back is the honest outcome.
	"""
	if not frappe or not _doctype_exists(PRINT_ORDER_DOCTYPE):
		return
	if _int(getattr(doc, "is_return", 0)):
		_resync_after_debit_note(doc)
		return
	po_name = frappe.db.get_value(PRINT_ORDER_DOCTYPE, {"purchase_invoice": doc.name}, "name")
	if not po_name:
		return
	frappe.db.set_value(
		PRINT_ORDER_DOCTYPE,
		po_name,
		{
			"purchase_invoice": None,
			"billing_status": "Unbilled",
		},
	)
	po = frappe.get_doc(PRINT_ORDER_DOCTYPE, po_name)
	sync_batch_value(po, reference_doctype="Purchase Invoice", reference_name=doc.name)


def _resync_after_debit_note(doc: Any) -> None:
	"""A debit note against a label bill (submitted or cancelled) moves its value.

	The note carries no idempotency key (the field is no_copy), so the batch is
	found through ``return_against``. The batch's target becomes the bill net
	of its live debit notes; ``sync_batch_value`` moves the difference.
	"""
	original = str(getattr(doc, "return_against", "") or "")
	if not original:
		return
	po_name = frappe.db.get_value(PRINT_ORDER_DOCTYPE, {"purchase_invoice": original}, "name")
	if not po_name:
		return
	frappe.db.set_value(PRINT_ORDER_DOCTYPE, po_name, "total_cost", billed_amount(original))
	po = frappe.get_doc(PRINT_ORDER_DOCTYPE, po_name)
	_recompute_cost_per_label(po)
	sync_batch_value(po, reference_doctype="Purchase Invoice", reference_name=doc.name)


# ---------------------------------------------------------------------------
# Sales Invoice consumption
# ---------------------------------------------------------------------------
def labels_for_customer(customer: str) -> list[dict[str, Any]]:
	"""Enabled labels for *customer*, keyed for per-(flavour, branch) matching.

	No ``we_print`` filter: JARZ prints every label now, and filtering on it
	would hide a row a missed patch left at 0 -- consumption would then try to
	auto-create a duplicate of it.
	"""
	if not customer or not _doctype_exists(LABEL_DOCTYPE):
		return []
	try:
		return frappe.get_all(
			LABEL_DOCTYPE,
			filters={"customer": customer, "enabled": 1},
			fields=["name", "label_title", "item", "size", "labels_per_unit", "storage_location"],
			order_by="creation asc",
			limit_page_length=0,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"label_stock: label lookup failed for {customer}")
		return []


#: Item groups whose lines are physical jars that carry a customer label.
#: Mirrors api/daily_plan.FINISHED_GOODS_GROUPS plus the known data typo.
LABEL_BEARING_GROUPS = {"Small", "Medium", "Meduim", "Large"}


def _clean_str(value: Any) -> str:
	return str(value or "").strip()


def pos_profile_warehouse(doc: Any) -> str | None:
	"""The invoice's POS Profile warehouse, or None. Never raises."""
	profile = _clean_str(getattr(doc, "pos_profile", None))
	if not profile or not frappe:
		return None
	try:
		return _clean_str(frappe.db.get_value("POS Profile", profile, "warehouse")) or None
	except Exception:
		return None


def line_warehouse(row: Any, doc: Any, profile_warehouse: str | None = None) -> str | None:
	"""The warehouse that filled one invoice line.

	``row.warehouse`` first (production invoices carry it on every item and
	leave ``set_warehouse`` empty), then the header ``set_warehouse``, then the
	POS Profile's warehouse. None when none of them is set.
	"""
	return (
		_clean_str(getattr(row, "warehouse", None))
		or _clean_str(getattr(doc, "set_warehouse", None))
		or _clean_str(profile_warehouse)
		or None
	)


def match_label(
	item_code: str, warehouse: str | None, labels: Sequence[dict[str, Any]]
) -> dict[str, Any] | None:
	"""Pick the label stock one jar line draws from.

	1. Exact (item, warehouse): the branch that filled the line holds its own
	   stock of the customer's label.
	2. A label for the item with a BLANK storage location -- the legacy
	   "any branch" wildcard.
	3. Only when the warehouse could not be resolved at all: the customer's
	   oldest label for the item (*labels* arrive creation-ascending). Creating
	   a blank-location label here would turn it into a wildcard that later
	   invoices from every other branch would silently draw from.
	Otherwise None, and the caller auto-creates a label at *warehouse*. A
	known warehouse never borrows another branch's stock.
	"""
	candidates = [lb for lb in labels if _clean_str(lb.get("item")) == item_code]
	if not candidates:
		return None
	if warehouse:
		for lb in candidates:
			if _clean_str(lb.get("storage_location")) == warehouse:
				return lb
	for lb in candidates:
		if not _clean_str(lb.get("storage_location")):
			return lb
	if not warehouse:
		return candidates[0]
	return None


def invoice_label_usage(
	doc: Any,
	labels: Sequence[dict[str, Any]],
	*,
	profile_warehouse: str | None = None,
) -> tuple[dict[str, int], list[dict[str, Any]]]:
	"""Per-(flavour, branch) label usage for one invoice.

	Returns ``(usage, unmatched)`` where *usage* maps label name -> signed label
	qty, and *unmatched* lists jar lines with no label stock to draw from:
	``[{"item_code", "item_name", "item_group", "warehouse", "labels"}]``, one
	entry per (item, warehouse). Matching is by ``item_code`` (the Item encodes
	flavour and size) AND the line's fulfilling warehouse -- see
	``line_warehouse`` and ``match_label``. *profile_warehouse* is the POS
	Profile's warehouse, passed in so this stays DB-free.

	Bundle *parent* rows are skipped: they carry the bundle SKU at a 100%
	discount while the physical jars are the child rows underneath, so counting
	both would double every bundled order. Lines outside the jar groups (merch,
	services) carry no label and are ignored rather than reported unmatched.
	"""
	usage: dict[str, int] = {}
	unmatched: dict[tuple[str, str | None], dict[str, Any]] = {}
	for row in getattr(doc, "items", None) or []:
		if _int(getattr(row, "is_bundle_parent", 0)):
			continue
		qty = _float(getattr(row, "qty", 0))
		if not qty:
			continue
		group = _clean_str(getattr(row, "item_group", ""))
		if group not in LABEL_BEARING_GROUPS:
			continue
		item_code = _clean_str(getattr(row, "item_code", ""))
		warehouse = line_warehouse(row, doc, profile_warehouse)
		label = match_label(item_code, warehouse, labels)
		if label:
			per_unit = _float(label.get("labels_per_unit"), 1.0) or 1.0
			# Return invoices carry negative qty, which flows straight through
			# as a positive movement -- labels come back on the jars that came back.
			usage[label["name"]] = usage.get(label["name"], 0) + int(round(qty * per_unit))
		else:
			entry = unmatched.setdefault(
				(item_code, warehouse),
				{
					"item_code": item_code,
					"item_name": str(getattr(row, "item_name", "") or item_code),
					"item_group": group,
					"warehouse": warehouse,
					"labels": 0,
				},
			)
			entry["labels"] += int(round(qty))

	return (
		{name: qty for name, qty in usage.items() if qty},
		[u for u in unmatched.values() if u["labels"]],
	)


def _auto_create_location(unmatched_line: dict[str, Any], peers: Sequence[dict[str, Any]]) -> str | None:
	"""Where an auto-created label lives.

	The invoice's own warehouse whenever it is known: that branch is where the
	jars were labelled, so that is where the stock has to be counted. Only when
	the invoice names no warehouse at all does it fall back to the customer's
	location -- and only if every existing label of theirs sits in ONE place;
	with labels at two branches there is no honest guess, so it stays blank.
	"""
	warehouse = _clean_str(unmatched_line.get("warehouse"))
	if warehouse:
		return warehouse
	locations = {_clean_str(p.get("storage_location")) for p in peers} - {""}
	if len(locations) == 1:
		return next(iter(locations))
	return None


def _existing_label(customer: str, item_code: str, location: str | None) -> str | None:
	filters: dict[str, Any] = {"customer": customer, "item": item_code}
	filters["storage_location"] = location if location else ["is", "not set"]
	try:
		return frappe.db.get_value(LABEL_DOCTYPE, filters, "name")
	except Exception:
		return None


def _auto_create_label(
	customer: str, unmatched_line: dict[str, Any], peers: Sequence[dict[str, Any]]
) -> str | None:
	"""Start tracking a flavour (at a branch) the customer has no label stock for.

	Customers add and remove flavours at will, and an untracked flavour is a
	silent hole in the count — the exact failure this feature exists to close.
	So the first invoice carrying a new flavour, or the first one a new branch
	fills, creates its label at zero stock: it lands on the board as Out of
	Stock immediately, which is the truthful state (nothing was ever printed
	into the ledger), and the alert makes a human decide whether to print or to
	correct the setup.

	The location is the invoice's warehouse (see ``_auto_create_location``),
	and the sheet/batch defaults resolve from the size, so the record is
	complete without a human filling a form mid-dispatch. A row that already
	exists for the key (a disabled label, or a concurrent invoice that created
	it first) is reused rather than duplicated.
	"""
	try:
		location = _auto_create_location(unmatched_line, peers)
		item_code = unmatched_line["item_code"]
		existing = _existing_label(customer, item_code, location)
		if existing:
			return existing
		doc = frappe.new_doc(LABEL_DOCTYPE)
		doc.customer = customer
		doc.item = item_code
		doc.label_title = unmatched_line.get("item_name") or item_code
		doc.enabled = 1
		doc.we_print = 1
		doc.labels_per_unit = 1
		if location:
			doc.storage_location = location
		doc.notes = (
			"Auto-created: flavour appeared on an invoice"
			+ (f" filled by {location}" if location else "")
			+ " with no label tracked there."
		)
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
		return doc.name
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"label_stock: auto-create failed for {customer} / {unmatched_line.get('item_code')}",
		)
		return None


def _movements_for_invoice(invoice_name: str) -> list[dict[str, Any]]:
	try:
		return frappe.get_all(
			MOVEMENT_DOCTYPE,
			filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name},
			fields=["name", "label", "qty", "value", "movement_type"],
			limit_page_length=0,
		)
	except Exception:
		return []


def consume_labels_on_invoice_submit(doc: Any, method: str | None = None) -> None:
	"""Draw down label stock when a Sales Invoice for a label customer is submitted.

	Deliberately on submit rather than on the Out-for-Delivery transition (where
	``consumable_deduction`` sits): a B2B supply order is not guaranteed to travel
	the dispatch kanban, and an invoice that never reached OFD would silently
	never consume a label -- the exact shape of the bug that hid a v16 rejection
	for a month. Submission is the one event every sale has.

	Fast-exits on the first query for every B2C invoice, is idempotent against a
	double fire, and never raises: a label ledger must not be able to block a sale.
	"""
	if not frappe or not doc or not getattr(doc, "name", None):
		return
	try:
		if not get_label_settings()["auto_consume"]:
			return
		customer = str(getattr(doc, "customer", "") or "").strip()
		if not customer:
			return
		labels = labels_for_customer(customer)
		if not labels:
			return  # the overwhelmingly common case: not a printed-label customer
		if _movements_for_invoice(doc.name):
			return  # already consumed on an earlier fire

		# The POS Profile is the last resort for the fulfilling warehouse; only
		# look it up when some line names no warehouse of its own.
		profile_wh = None
		if not _clean_str(getattr(doc, "set_warehouse", None)) and any(
			not _clean_str(getattr(r, "warehouse", None)) for r in (getattr(doc, "items", None) or [])
		):
			profile_wh = pos_profile_warehouse(doc)

		usage, unmatched = invoice_label_usage(doc, labels, profile_warehouse=profile_wh)

		# A flavour with no label stock at the filling branch is a hole in the
		# count. Create it dark (zero stock) at that branch and consume from it,
		# so it surfaces as Out of Stock on the board instead of silently not
		# existing -- and never draws another branch's stock down.
		for line in unmatched:
			created = _auto_create_label(customer, line, labels)
			if created:
				usage[created] = usage.get(created, 0) - abs(_int(line["labels"]))

		if not usage:
			return

		is_return = bool(_int(getattr(doc, "is_return", 0)))
		verb = "returned on" if is_return else "consumed by"
		for label_name, qty in usage.items():
			post_movement(
				label=label_name,
				movement_type="Adjustment" if is_return else "Consumed",
				qty=qty if is_return else -abs(qty),
				posting_date=getattr(doc, "posting_date", None),
				reference_doctype="Sales Invoice",
				reference_name=doc.name,
				remarks=f"Auto: {abs(qty)} label(s) {verb} {doc.name}",
			)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"label_stock: consumption failed for {getattr(doc, 'name', '?')}",
		)


def reverse_labels_on_invoice_cancel(doc: Any, method: str | None = None) -> None:
	"""Put the labels back when a consumed invoice is cancelled.

	Posts a compensating movement rather than deleting the original: the ledger is
	an audit trail, and labels already applied to jars for an order that was later
	cancelled is a real thing that happened.

	Idempotent by construction -- it compensates the *net* of every movement that
	references the invoice, so a second cancel sees a net of zero and does nothing.
	"""
	if not frappe or not doc or not getattr(doc, "name", None):
		return
	try:
		rows = _movements_for_invoice(doc.name)
		if not rows:
			return

		net_by_label: dict[str, dict[str, float]] = {}
		for row in rows:
			label_name = row.get("label")
			if not label_name:
				continue
			entry = net_by_label.setdefault(label_name, {"qty": 0, "value": 0.0})
			entry["qty"] += _int(row.get("qty"))
			entry["value"] += _float(row.get("value"))

		for label_name, net in net_by_label.items():
			qty = _int(net["qty"])
			if qty == 0:
				continue  # already compensated
			# Reverse at the ORIGINAL movements' cost, not today's average: the
			# compensating value must exactly negate what the consumption took
			# out of the inventory account, or a cancel that follows a price
			# change strands a residue in the GL forever.
			original_cost = abs(net["value"] / qty) if net["value"] else 0.0
			post_movement(
				label=label_name,
				movement_type="Adjustment",
				qty=-qty,
				unit_cost=round(original_cost, 4),
				reference_doctype="Sales Invoice",
				reference_name=doc.name,
				remarks=f"Auto: reversed {abs(qty)} label(s) -- {doc.name} cancelled",
			)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"label_stock: reversal failed for {getattr(doc, 'name', '?')}",
		)


# ---------------------------------------------------------------------------
# Dashboard / alerting
# ---------------------------------------------------------------------------
def list_label_snapshots(
	*,
	customer: str | None = None,
	storage_location: str | None = None,
	include_untracked: bool = True,
	only_attention: bool = False,
) -> list[dict[str, Any]]:
	"""Snapshots for every label, most urgent first.

	The list is small by nature -- one row per (B2B customer, label design) -- so
	it is built in Python rather than pushed into SQL, which keeps ``compute_status``
	the only place the thresholds live.
	"""
	if not _doctype_exists(LABEL_DOCTYPE):
		return []

	filters: dict[str, Any] = {}
	if customer:
		filters["customer"] = customer
	if storage_location:
		filters["storage_location"] = storage_location
	if not include_untracked:
		filters["enabled"] = 1

	try:
		rows = frappe.get_all(
			LABEL_DOCTYPE,
			filters=filters,
			fields=[
				"name",
				"customer",
				"customer_name",
				"label_title",
				"item",
				"size",
				"storage_location",
				"enabled",
				"we_print",
				"labels_per_unit",
				"labels_per_sheet",
				"default_print_sheets",
				"min_stock_qty",
				"last_counted_on",
				"notes",
			],
			order_by="customer_name asc, label_title asc",
			limit_page_length=0,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "label_stock: label list failed")
		return []

	settings = get_label_settings()
	snapshots = [build_snapshot(row, settings=settings) for row in rows or []]
	if only_attention:
		snapshots = [s for s in snapshots if s["needs_attention"]]

	order = {
		STATUS_OUT_OF_STOCK: 0,
		STATUS_REORDER_NOW: 1,
		STATUS_REORDER_SOON: 2,
		STATUS_ON_ORDER: 3,
		STATUS_OK: 4,
		STATUS_NOT_TRACKED: 5,
	}
	snapshots.sort(
		key=lambda s: (
			order.get(s["status"], 9),
			s["days_of_cover"] if s["days_of_cover"] is not None else 10_000,
			(s["customer_name"] or "").lower(),
		)
	)
	return snapshots


# ---------------------------------------------------------------------------
# Label swaps (our label peeled off, the customer's put on) -- record only
# ---------------------------------------------------------------------------
def resolve_our_label(flavour_item: str | None) -> dict[str, Any]:
	"""Our jar label for a flavour item, from its default active BOM.

	Returns ``{"item_code", "source_warehouse"}``; ``item_code`` is None when no
	BOM or no jar label row is found (the swap is still recorded, at zero cost).
	Instruction cards in the same item group are ignored (:func:`is_our_jar_label`).
	"""
	empty: dict[str, Any] = {"item_code": None, "source_warehouse": None}
	if not flavour_item:
		return empty
	bom = frappe.db.get_value(
		"BOM", {"item": flavour_item, "is_default": 1, "is_active": 1, "docstatus": 1}, "name"
	) or frappe.db.get_value("BOM", {"item": flavour_item, "is_active": 1, "docstatus": 1}, "name")
	if not bom:
		return empty
	rows = frappe.get_all(
		"BOM Item",
		filters={"parent": bom, "parenttype": "BOM"},
		fields=["item_code", "source_warehouse"],
		limit_page_length=0,
	)
	codes = [r.get("item_code") for r in rows or [] if r.get("item_code")]
	if not codes:
		return empty
	items = frappe.get_all(
		"Item",
		filters={"name": ["in", codes], "item_group": LABEL_ITEM_GROUP},
		fields=["name", "item_name", "item_group"],
		limit_page_length=0,
	)
	ours = {i.get("name") for i in items or [] if is_our_jar_label(i.get("item_group"), i.get("item_name"))}
	for r in rows:
		if r.get("item_code") in ours:
			return {"item_code": r["item_code"], "source_warehouse": r.get("source_warehouse")}
	return empty


def our_label_unit_cost(item_code: str | None, warehouse: str | None = None) -> float:
	"""Valuation of one of our labels: Bin rate, else Item valuation, else last purchase."""
	if not item_code:
		return 0.0
	if warehouse:
		rate = _float(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "valuation_rate"))
		if rate > 0:
			return rate
	bins = frappe.get_all(
		"Bin",
		filters={"item_code": item_code, "actual_qty": [">", 0]},
		fields=["valuation_rate"],
		order_by="actual_qty desc",
		limit_page_length=1,
	)
	if bins and _float(bins[0].get("valuation_rate")) > 0:
		return _float(bins[0]["valuation_rate"])
	item = frappe.db.get_value("Item", item_code, ["valuation_rate", "last_purchase_rate"], as_dict=True) or {}
	return _float(item.get("valuation_rate")) or _float(item.get("last_purchase_rate")) or 0.0


def swap_month_summary(label_names: Sequence[str]) -> tuple[dict[str, float], dict[str, int]]:
	"""This calendar month's swaps for the given labels.

	Returns ``({"qty", "value"}, {label_name: qty})``.  Zeros before the DocType
	exists (the code ships ahead of ``bench migrate``).
	"""
	total: dict[str, float] = {"qty": 0, "value": 0.0}
	per_label: dict[str, int] = {}
	names = [n for n in label_names if n]
	if not names or not _doctype_exists(SWAP_DOCTYPE):
		return total, per_label
	today = _today()
	rows = frappe.get_all(
		SWAP_DOCTYPE,
		filters={"customer_label": ["in", names], "posting_date": ["between", [today.replace(day=1), today]]},
		fields=["customer_label", "qty", "value"],
		limit_page_length=0,
	)
	for r in rows or []:
		qty = _int(r.get("qty"))
		total["qty"] += qty
		total["value"] += _float(r.get("value"))
		per_label[r.get("customer_label")] = per_label.get(r.get("customer_label"), 0) + qty
	total["value"] = round(total["value"], 2)
	return total, per_label


def summarise(snapshots: Sequence[dict[str, Any]]) -> dict[str, int]:
	"""Counts per status, for the dashboard header and the alert badge."""
	summary = {
		"total": 0,
		"tracked": 0,
		"out_of_stock": 0,
		"reorder_now": 0,
		"reorder_soon": 0,
		"on_order": 0,
		"ok": 0,
		"not_tracked": 0,
		"needs_attention": 0,
	}
	key_by_status = {
		STATUS_OUT_OF_STOCK: "out_of_stock",
		STATUS_REORDER_NOW: "reorder_now",
		STATUS_REORDER_SOON: "reorder_soon",
		STATUS_ON_ORDER: "on_order",
		STATUS_OK: "ok",
		STATUS_NOT_TRACKED: "not_tracked",
	}
	for snap in snapshots:
		summary["total"] += 1
		if snap.get("tracked"):
			summary["tracked"] += 1
		key = key_by_status.get(snap.get("status"))
		if key:
			summary[key] += 1
		if snap.get("needs_attention"):
			summary["needs_attention"] += 1
	return summary


def _alert_recipients() -> list[str]:
	"""Enabled users who should hear about a label shortage.

	The B2B rep owns the customer relationship and the manager owns the print
	budget, so both get the alert.
	"""
	users: set[str] = set()
	try:
		rows = frappe.get_all(
			"Has Role",
			filters={
				"role": ["in", ["JARZ Manager", "B2B Sales Rep", "System Manager"]],
				"parenttype": "User",
			},
			pluck="parent",
		)
	except Exception:
		return []
	# Administrator is deliberately NOT filtered out, matching
	# tasks._get_online_payment_alert_recipients: on a site where it holds the
	# only manager role, excluding it would mean the alert reached nobody at all
	# and did so silently.
	for user in rows or []:
		if user and user != "Guest":
			users.add(user)

	recipients: list[str] = []
	for user in sorted(users):
		try:
			if frappe.db.get_value("User", user, "enabled"):
				recipients.append(user)
		except Exception:
			continue
	return recipients


def _alert_message(snap: dict[str, Any]) -> str:
	size = f" ({snap['size']})" if snap.get("size") else ""
	# One flavour can have a stock at two branches: name the branch, or the two
	# alerts read identically.
	location = f" at {snap['storage_location']}" if snap.get("storage_location") else ""
	bits = [
		f"{snap['customer_name']} - {snap['label_title']}{size}{location}: "
		f"{snap['on_hand_qty']} label(s) left.",
	]
	if snap.get("days_of_cover") is not None:
		bits.append(f"About {snap['days_of_cover']} day(s) of cover at {snap['avg_daily_usage']}/day.")
	if snap.get("runs_out_on"):
		bits.append(f"Projected to run out on {snap['runs_out_on']}.")
	bits.append(
		f"Printing takes {snap['lead_days_min']}-{snap['lead_days_max']} working days "
		f"({snap['rest_day']} excluded); a batch ordered today is ready "
		f"{snap['expected_ready_if_ordered_today']}."
	)
	# The printer sells sheets, so the alert speaks sheets -- with the label
	# equivalence so the reader does not have to do the layout maths.
	sheets = _int(snap.get("suggested_print_sheets"))
	if sheets:
		per_sheet = _int(snap.get("labels_per_sheet"))
		equivalence = f" ({sheets * per_sheet} labels)" if per_sheet else ""
		bits.append(f"Suggested order: {sheets} sheet(s){equivalence}.")
	return " ".join(bits)


def run_label_stock_alerts() -> dict[str, Any]:
	"""Daily: refresh every label and alert on the ones that need printing.

	Returns a small summary so the job is inspectable from ``bench execute``.
	Never raises out of the scheduler.
	"""
	result = {"checked": 0, "alerted": 0, "recipients": 0, "skipped": []}
	if not frappe:
		return result
	try:
		settings = get_label_settings()
		if not settings["alerts_enabled"]:
			result["skipped"].append("alerts disabled in Jarz POS Settings")
			return result
		if not _doctype_exists(LABEL_DOCTYPE):
			result["skipped"].append("label doctype not installed")
			return result

		snapshots = list_label_snapshots(include_untracked=False)
		result["checked"] = len(snapshots)

		# Keep the cached Desk columns honest even for labels that are fine.
		# Writing the snapshot already in hand, rather than recomputing, is what
		# guarantees the row ends up carrying the same status this pass alerts on.
		for snap in snapshots:
			try:
				write_snapshot(snap)
			except Exception:
				continue

		today = _today()
		due = []
		for snap in snapshots:
			if not snap["needs_attention"]:
				continue
			last_alert = frappe.db.get_value(LABEL_DOCTYPE, snap["name"], "last_alert_on")
			if last_alert:
				from frappe.utils import getdate

				try:
					if getdate(last_alert) >= today:
						continue  # already announced today
				except Exception:
					pass
			due.append(snap)

		if not due:
			return result

		recipients = _alert_recipients()
		result["recipients"] = len(recipients)

		for snap in due:
			message = _alert_message(snap)
			subject = f"Labels running low: {snap['customer_name']} ({snap['status']})"
			for user in recipients:
				try:
					note = frappe.new_doc("Notification Log")
					note.subject = subject
					note.email_content = message
					note.for_user = user
					note.type = "Alert"
					note.document_type = LABEL_DOCTYPE
					note.document_name = snap["name"]
					note.insert(ignore_permissions=True)
				except Exception:
					continue
			_publish_alert(snap, recipients)
			try:
				frappe.db.set_value(
					LABEL_DOCTYPE, snap["name"], "last_alert_on", today, update_modified=False
				)
			except Exception:
				pass
			result["alerted"] += 1

		# One phone push for the whole run. The bell entries above reach Desk
		# only, and the realtime event reaches only an app that is open.
		try:
			from jarz_pos.api.notifications import notify_label_stock_alert

			result["push"] = notify_label_stock_alert(due, recipients).get("status")
		except Exception:
			frappe.log_error(frappe.get_traceback(), "label_stock: push failed")

		try:
			frappe.db.commit()
		except Exception:
			pass
		return result
	except Exception:
		frappe.log_error(frappe.get_traceback(), "label_stock: daily alert run failed")
		return result


def _publish_alert(snap: dict[str, Any], recipients: Sequence[str]) -> None:
	"""Push the alert to connected clients, one addressed room per user.

	A bare ``publish_realtime`` lands in the site-wide ``all`` room and a
	``user="*"`` call addresses a room nobody joins, so each recipient is
	published to by name.
	"""
	try:
		from jarz_pos.constants import WS_EVENTS

		event = getattr(WS_EVENTS, "LABEL_STOCK_ALERT", "jarz_pos_label_stock_alert")
	except Exception:
		event = "jarz_pos_label_stock_alert"

	payload = {
		"label": snap.get("name"),
		"customer": snap.get("customer"),
		"customer_name": snap.get("customer_name"),
		"label_title": snap.get("label_title"),
		"storage_location": snap.get("storage_location"),
		"status": snap.get("status"),
		"on_hand_qty": snap.get("on_hand_qty"),
		"days_of_cover": snap.get("days_of_cover"),
		"suggested_print_qty": snap.get("suggested_print_qty"),
		"expected_ready_if_ordered_today": snap.get("expected_ready_if_ordered_today"),
	}
	for user in recipients:
		try:
			frappe.publish_realtime(event, payload, user=user)
		except Exception:
			continue
