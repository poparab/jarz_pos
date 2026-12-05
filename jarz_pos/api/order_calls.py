"""Order call tracking: did staff call the customer before dispatching?

The POS Android app reads the phone's call log and reports the calls made to
or from a delivery order's customer. They are stored per Sales Invoice in
``Jarz Order Call``, summarised on the Kanban card, and rolled up per branch
into a "% of dispatched orders called before dispatch" report.

Endpoints (all ``@frappe.whitelist()``):

* ``jarz_pos.api.order_calls.log_order_calls``
* ``jarz_pos.api.order_calls.get_order_calls``
* ``jarz_pos.api.order_calls.get_call_compliance``

Timezone: devices send ``started_at`` as epoch milliseconds (UTC). It is stored
as a naive datetime in the *site* timezone, the same convention as
``Invoice State Log.changed_at`` (``now_datetime``), so call times and the
dispatch time compare directly. API output is that naive datetime in ISO form.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.exceptions import UniqueValidationError
from frappe.utils import cint, get_datetime, get_system_timezone, now_datetime

from jarz_pos.utils.invoice_utils import get_woo_order_ids, resolve_woo_order_id
from jarz_pos.api.ops_reports import (
	_ALL_BRANCH_ROLES_LOWER,
	_day_bounds,
	_ensure_ops_report_access,
	_parse_dates,
)

CALL_DOCTYPE = "Jarz Order Call"
STATE_LOG_DOCTYPE = "Invoice State Log"
OFD_STATE = "Out for Delivery"
MAX_CALLS_PER_REQUEST = 200
UNCALLED_LIMIT = 100
# Calls more than this long before the invoice was created are not about it.
PRE_ORDER_GRACE_MINUTES = 60
# Server-side invoice matching only looks at calls newer than this; an older
# unmatched call is stored as-is (it is history, not an order in progress).
MATCH_WINDOW_DAYS = 3
# A call older than this (or from the 1970 epoch / absurdly in the future) is
# rejected: phones re-uploading a whole log must not write months of history.
REJECT_AFTER_DAYS = 7
FUTURE_SKEW_HOURS = 24
DISPATCH_LOOKBACK_DAYS = 7
_DIRECTIONS = ("Outgoing", "Incoming")
_SOURCES = ("Call Log", "Tap Only")


# ── helpers ───────────────────────────────────────────────────────────────


def _phone_key(phone: str | None) -> str:
	"""Last 10 digits of a number, digits only ('+20 100 123 4567' -> '1001234567')."""
	return re.sub(r"\D", "", str(phone or ""))[-10:]


def epoch_ms_to_site_datetime(ms: int | float) -> datetime:
	"""Epoch milliseconds (UTC) -> naive datetime in the site timezone."""
	return datetime.fromtimestamp(float(ms) / 1000.0, ZoneInfo(get_system_timezone())).replace(
		tzinfo=None, microsecond=0
	)


def _iso(value: Any) -> str | None:
	if not value:
		return None
	return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _table_ready() -> bool:
	try:
		return bool(frappe.db.table_exists(CALL_DOCTYPE))
	except Exception:
		return False


def _is_all_branch_user() -> bool:
	user = frappe.session.user
	if user == "Administrator":
		return True
	roles = {str(r).strip().lower() for r in (frappe.get_roles(user) or [])}
	return bool(roles & _ALL_BRANCH_ROLES_LOWER)


def _user_scope() -> set[str] | None:
	"""None = every branch; otherwise the branches this user may log calls for."""
	if _is_all_branch_user():
		return None
	from jarz_pos.api.kanban import _get_current_user_pos_profiles

	return set(_get_current_user_pos_profiles() or [])


def _invoice_branch(row: dict) -> str:
	return str(row.get("custom_kanban_profile") or row.get("pos_profile") or "").strip()


def _first_dispatch_map(invoice_names: list[str]) -> dict[str, datetime]:
	"""First 'Out for Delivery' log time per invoice (one grouped query)."""
	if not invoice_names:
		return {}
	rows = frappe.db.sql(
		f"""
		SELECT sales_invoice, MIN(changed_at) AS dispatched_at
		FROM `tab{STATE_LOG_DOCTYPE}`
		WHERE to_state = %(state)s AND sales_invoice IN %(names)s
		GROUP BY sales_invoice
		""",
		{"state": OFD_STATE, "names": tuple(invoice_names)},
		as_dict=True,
	)
	return {r["sales_invoice"]: r["dispatched_at"] for r in rows if r.get("dispatched_at")}


def call_summary_map(invoice_names: list[str]) -> dict[str, dict]:
	"""Per-invoice call summary for Kanban cards and the log response."""
	names = [str(n).strip() for n in invoice_names if str(n or "").strip()]
	if not names or not _table_ready():
		return {}
	rows = frappe.db.sql(
		f"""
		SELECT sales_invoice, started_at, answered
		FROM `tab{CALL_DOCTYPE}`
		WHERE sales_invoice IN %(names)s
		ORDER BY started_at ASC
		""",
		{"names": tuple(names)},
		as_dict=True,
	)
	out: dict[str, dict] = {}
	for r in rows:
		s = out.setdefault(
			r["sales_invoice"],
			{"call_count": 0, "answered_call_count": 0, "last_call_at": None, "last_call_answered": False},
		)
		s["call_count"] += 1
		if cint(r.get("answered")):
			s["answered_call_count"] += 1
		# rows are ascending, so the final write is the newest call
		s["last_call_at"] = _iso(r.get("started_at"))
		s["last_call_answered"] = bool(cint(r.get("answered")))
	return out


def _empty_summary() -> dict:
	return {"call_count": 0, "answered_call_count": 0, "last_call_at": None, "last_call_answered": False}


# ── access ────────────────────────────────────────────────────────────────


def _manager_scope() -> tuple[bool, set[str] | None]:
	"""(is_manager_tier, scope). scope None = every branch; a set = own branches.

	Manager tier = Administrator / System Manager / JARZ Manager (all branches)
	and ``ROLES.LINE_MANAGER_TIER`` (their own POS Profiles only), the same
	rule as ``ops_reports._ensure_ops_report_access`` but without raising.
	"""
	from jarz_pos.constants import ROLES

	user = frappe.session.user
	if not user or user == "Guest":
		return False, set()
	if _is_all_branch_user():
		return True, None
	roles = {str(r).strip().lower() for r in (frappe.get_roles(user) or [])}
	if roles & ROLES.LINE_MANAGER_TIER_LOWER:
		from jarz_pos.utils.access_control import get_user_pos_profiles

		return True, set(get_user_pos_profiles(user) or [])
	return False, set()


STAFF_ROLE = "Jarz POS Staff"
#: Branch accounts on staging/production hold "POS User" (verified 2026-12-04:
#: no user holds Jarz POS Staff there), so either role marks a branch phone.
STAFF_ROLES_LOWER = {STAFF_ROLE.lower(), "pos user"}
#: Never read a call log for these: they run the app on their own phones.
_NEVER_TRACKED_LOWER = {"pos manager", "system manager"}
CALL_LOG_REFUSED = "Call log upload is only for branch staff accounts"


def _call_log_upload_allowed() -> bool:
	"""Only branch staff phones are tracked: not the manager tier (nor POS/System
	Manager), and holding Jarz POS Staff or POS User.

	Managers use the app on personal phones, so their call log must never be read
	into the system; their "Tap Only" rows are still accepted.
	"""
	if _manager_scope()[0]:
		return False
	roles = {str(r).strip().lower() for r in (frappe.get_roles(frappe.session.user) or [])}
	if roles & _NEVER_TRACKED_LOWER:
		return False
	return bool(roles & STAFF_ROLES_LOWER)


def _require_manager_scope() -> set[str] | None:
	ok, scope = _manager_scope()
	if not ok:
		frappe.throw(_("You are not permitted to view calls"), frappe.PermissionError)
	return scope


def call_summary_map_for_user(invoice_names: list[str]) -> dict[str, dict]:
	"""``call_summary_map`` limited to what the session user may see.

	Non-managers get ``{}`` without any query on the call table; a line manager
	only gets invoices of their own branches.
	"""
	names = [str(n).strip() for n in invoice_names if str(n or "").strip()]
	if not names:
		return {}
	ok, scope = _manager_scope()
	if not ok:
		return {}
	if scope is not None:
		if not scope:
			return {}
		allowed = frappe.db.sql(
			"""
			SELECT name FROM `tabSales Invoice`
			WHERE name IN %(names)s
			  AND COALESCE(NULLIF(custom_kanban_profile, ''), pos_profile) IN %(scope)s
			""",
			{"names": tuple(names), "scope": tuple(scope)},
			pluck="name",
		)
		names = list(allowed or [])
	return call_summary_map(names)


# ── server-side matching of calls without an invoice ──────────────────────


def _candidate_invoices(rows: list[dict], allowed: set[str] | None) -> list[dict]:
	"""Submitted invoices that could be the subject of any of ``rows`` (one query)."""
	if not rows:
		return []
	# Never look further back than the match window, whatever the rows say.
	floor = now_datetime().date() - timedelta(days=MATCH_WINDOW_DAYS + 1)
	lo = max(min(r["started_at"] for r in rows).date() - timedelta(days=1), floor)
	hi = max(r["started_at"] for r in rows).date()
	cols = [
		"si.name", "si.customer", "si.pos_profile", "si.custom_kanban_profile",
		"si.custom_sales_invoice_state", "si.creation", "si.posting_date", "si.customer_address",
	]
	cols.append("si.contact_mobile" if frappe.db.has_column("Sales Invoice", "contact_mobile") else "NULL AS contact_mobile")
	params: dict[str, Any] = {"lo": lo, "hi": hi}
	where = ""
	if allowed is not None:
		if not allowed:
			return []
		where = " AND COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile) IN %(allowed)s"
		params["allowed"] = tuple(allowed)
	return frappe.db.sql(
		f"""
		SELECT {", ".join(cols)}
		FROM `tabSales Invoice` si
		WHERE si.docstatus = 1 AND si.posting_date BETWEEN %(lo)s AND %(hi)s {where}
		""",
		params,
		as_dict=True,
	)


def _invoice_phone_keys(invoices: list[dict]) -> dict[str, set[str]]:
	"""invoice name -> phone keys (Customer mobile/phone, invoice contact, address phone)."""
	cust_names = sorted({i["customer"] for i in invoices if i.get("customer")})
	cust_phone: dict[str, set[str]] = {}
	if cust_names:
		cfields = ["name"] + [c for c in ("mobile_no", "phone") if frappe.db.has_column("Customer", c)]
		for c in frappe.get_all("Customer", filters={"name": ["in", cust_names]}, fields=cfields, limit=0):
			cust_phone[c["name"]] = {_phone_key(c.get(f)) for f in cfields[1:]} - {""}
	addr_names = sorted({i["customer_address"] for i in invoices if i.get("customer_address")})
	addr_phone: dict[str, str] = {}
	if addr_names and frappe.db.has_column("Address", "phone"):
		for a in frappe.get_all("Address", filters={"name": ["in", addr_names]}, fields=["name", "phone"], limit=0):
			addr_phone[a["name"]] = _phone_key(a.get("phone"))
	out: dict[str, set[str]] = {}
	for i in invoices:
		keys = set(cust_phone.get(i.get("customer"), set()))
		keys.add(_phone_key(i.get("contact_mobile")))
		keys.add(addr_phone.get(i.get("customer_address"), ""))
		out[i["name"]] = keys - {""}
	return out


# ── log_order_calls ───────────────────────────────────────────────────────


@frappe.whitelist()
def log_order_calls(calls=None):
	"""Store calls reported by the POS app. Never raises for one bad row.

	Rows may carry an ``invoice`` or not. Rows without one are matched on the
	server to invoices of the user's branches by customer phone; a call that
	matches nothing is kept anyway (empty invoice) so every call on the branch
	phone is on record. Only the manager tier gets anything back in ``invoices``.
	"""
	if isinstance(calls, str):
		try:
			calls = json.loads(calls or "[]")
		except Exception:
			frappe.throw(_("calls must be a JSON list"))
	calls = calls or []
	if not isinstance(calls, list):
		frappe.throw(_("calls must be a list"))
	if len(calls) > MAX_CALLS_PER_REQUEST:
		frappe.throw(_("At most {0} calls per request").format(MAX_CALLS_PER_REQUEST))

	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Login required"), frappe.PermissionError)
	scope = _user_scope()
	if scope is not None and not scope:
		frappe.throw(_("You are not assigned to a branch"), frappe.PermissionError)

	names = sorted({str((c or {}).get("invoice") or "").strip() for c in calls if isinstance(c, dict)} - {""})
	invoices: dict[str, dict] = {}
	if names:
		for row in frappe.get_all(
			"Sales Invoice",
			filters={"name": ["in", names]},
			fields=[
				"name",
				"docstatus",
				"customer",
				"pos_profile",
				"custom_kanban_profile",
				"custom_sales_invoice_state",
				"creation",
			],
			limit=0,
		):
			invoices[row["name"]] = row

	hints = {str(c.get("pos_profile") or "").strip() for c in calls if isinstance(c, dict)} - {""}
	valid_hints = set(frappe.get_all("POS Profile", filters={"name": ["in", sorted(hints)]}, pluck="name")) if hints else set()

	rejected: list[dict] = []
	logged = duplicates = 0
	touched: list[str] = []
	call_log_ok = _call_log_upload_allowed()
	msg_mark = len(getattr(frappe.local, "message_log", None) or [])
	now = now_datetime()
	normalised: list[dict] = []  # rows common to both paths
	unmatched_rows: list[dict] = []

	for raw in calls:
		inv_name = str((raw or {}).get("invoice") or "").strip() if isinstance(raw, dict) else ""
		try:
			if not isinstance(raw, dict):
				rejected.append({"invoice": "", "reason": "Invalid row"})
				continue
			direction = str(raw.get("direction") or "").strip().title()
			if direction not in _DIRECTIONS:
				rejected.append({"invoice": inv_name, "reason": "Invalid direction"})
				continue
			source = str(raw.get("source") or "Call Log").strip()
			if source not in _SOURCES:
				rejected.append({"invoice": inv_name, "reason": "Invalid source"})
				continue
			if source == "Call Log" and not call_log_ok:
				rejected.append({"invoice": inv_name, "reason": CALL_LOG_REFUSED})
				continue
			if source == "Call Log" and not str(raw.get("device_id") or "").strip():
				rejected.append({"invoice": inv_name, "reason": "Missing device id"})
				continue
			ms = raw.get("started_at")
			started_at = epoch_ms_to_site_datetime(ms) if ms not in (None, "") else now.replace(microsecond=0)
			if started_at < now - timedelta(days=REJECT_AFTER_DAYS):
				rejected.append({"invoice": inv_name, "reason": "Call is too old"})
				continue
			if started_at > now + timedelta(hours=FUTURE_SKEW_HOURS):
				rejected.append({"invoice": inv_name, "reason": "Call time is in the future"})
				continue
			hint = str(raw.get("pos_profile") or "").strip()
			row = {
				"raw": raw,
				"invoice": inv_name,
				"direction": direction,
				"source": source,
				"started_at": started_at,
				"duration": max(cint(raw.get("duration_seconds")), 0),
				"dcid": str(raw.get("device_call_id") or "").strip(),
				"did": str(raw.get("device_id") or "").strip(),
				"hint": hint if hint in valid_hints and (scope is None or hint in scope) else "",
				"phone_key": _phone_key(raw.get("phone")),
			}
			if inv_name:
				inv = invoices.get(inv_name)
				if not inv:
					rejected.append({"invoice": inv_name, "reason": "Invoice not found"})
					continue
				if cint(inv.get("docstatus")) == 2:
					rejected.append({"invoice": inv_name, "reason": "Invoice is cancelled"})
					continue
				branch = _invoice_branch(inv)
				if scope is not None and branch not in scope:
					rejected.append({"invoice": inv_name, "reason": "Not permitted for this branch"})
					continue
				# The app matches calls by phone over a 12 h window, so a call to the
				# same customer from well before this order existed is not about it.
				created = get_datetime(inv.get("creation")) if inv.get("creation") else None
				if created and started_at < created - timedelta(minutes=PRE_ORDER_GRACE_MINUTES):
					rejected.append({"invoice": inv_name, "reason": "Call is older than the order"})
					continue
				row["inv"] = inv
				row["branch"] = branch
				normalised.append(row)
			else:
				unmatched_rows.append(row)
		except Exception as exc:
			rejected.append({"invoice": inv_name, "reason": f"Invalid row: {exc}"})

	# Drop rows already on record BEFORE the expensive matching. A call whose
	# physical id is already stored against an invoice is finished. One that is
	# stored only as unmatched is retried (its order may exist now); if it still
	# matches nothing it is a duplicate further down.
	def _uid(r):
		return f"{r['did']}|{r['dcid']}" if (r["did"] and r["dcid"]) else None

	uids = sorted({_uid(r) for r in unmatched_rows if _uid(r)})
	matched_uids: set[str] = set()
	if uids and _table_ready():
		matched_uids = set(
			frappe.db.sql(
				f"SELECT DISTINCT call_uid FROM `tab{CALL_DOCTYPE}` WHERE call_uid IN %(u)s AND IFNULL(sales_invoice, '') != ''",
				{"u": tuple(uids)},
				pluck="call_uid",
			)
			or []
		)
	pending: list[dict] = []
	for row in unmatched_rows:
		if _uid(row) in matched_uids:
			duplicates += 1
		else:
			pending.append(row)
	unmatched_rows = pending
	# Only calls inside the match window are matched; older ones are stored unmatched.
	match_cut = now - timedelta(days=MATCH_WINDOW_DAYS)
	to_match = [r for r in unmatched_rows if r["started_at"] >= match_cut]
	for row in unmatched_rows:
		if row["started_at"] < match_cut:
			normalised.append({**row, "inv": None, "branch": row["hint"] or (next(iter(scope)) if scope is not None and len(scope) == 1 else "")})

	# Server-side match for rows without an invoice (one candidate query, phones in bulk).
	if to_match:
		try:
			cands = _candidate_invoices(to_match, scope)
			phones = _invoice_phone_keys(cands)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Order call matching")
			cands, phones = [], {}
		single = next(iter(scope)) if scope is not None and len(scope) == 1 else ""
		for row in to_match:
			hits = []
			call_day = row["started_at"].date()
			for c in cands:
				if not row["phone_key"] or row["phone_key"] not in phones.get(c["name"], ()):
					continue
				pd = c["posting_date"]
				if not (call_day - timedelta(days=1) <= pd <= call_day):
					continue
				created = get_datetime(c["creation"])
				if row["started_at"] < created - timedelta(minutes=PRE_ORDER_GRACE_MINUTES):
					continue
				branch = _invoice_branch(c)
				if row["hint"] and branch != row["hint"]:
					continue
				hits.append((c, branch))
			if hits:
				for c, branch in hits:
					normalised.append({**row, "invoice": c["name"], "inv": c, "branch": branch})
			else:
				normalised.append({**row, "inv": None, "branch": row["hint"] or single})

	dispatch = _first_dispatch_map(sorted({r["invoice"] for r in normalised if r["invoice"]}))

	prepared = []
	seen_keys: set[str] = set()
	for r in normalised:
		inv_name = r["invoice"] or "-"
		if r["dcid"]:
			dedupe = f"{inv_name}|{r['did']}|{r['dcid']}"
		else:
			dedupe = f"{inv_name}|{r['source']}|{r['started_at'].strftime('%Y-%m-%d %H:%M:%S')}|{user}"
		r["dedupe"] = dedupe
		prepared.append(r)
		seen_keys.add(dedupe)

	existing: set[str] = set()
	if seen_keys and _table_ready():
		existing = set(
			frappe.get_all(CALL_DOCTYPE, filters={"dedupe_key": ["in", sorted(seen_keys)]}, pluck="dedupe_key", limit=0)
		)

	# 2a: a call that now has an invoice must not also stay as an unmatched row.
	new_uids = sorted(
		{
			_uid(r)
			for r in prepared
			if r["invoice"] and _uid(r) and r["dedupe"] not in existing
		}
	)
	if new_uids and _table_ready():
		frappe.db.sql(
			f"DELETE FROM `tab{CALL_DOCTYPE}` WHERE call_uid IN %(u)s AND IFNULL(sales_invoice, '') = ''",
			{"u": tuple(new_uids)},
		)

	done: set[str] = set()
	for r in prepared:
		inv_name, inv, dedupe, raw = r["invoice"], r["inv"], r["dedupe"], r["raw"]
		if dedupe in existing or dedupe in done:
			duplicates += 1
			if inv_name:
				touched.append(inv_name)
			continue
		done.add(dedupe)
		dispatched_at = dispatch.get(inv_name) if inv_name else None
		started_at = r["started_at"]
		try:
			frappe.db.savepoint("order_call_row")
			frappe.get_doc(
				{
					"doctype": CALL_DOCTYPE,
					"sales_invoice": inv_name or None,
					"pos_profile": r["branch"] or None,
					"customer": inv.get("customer") if inv else None,
					"phone": str(raw.get("phone") or "").strip()[:140],
					"phone_key": r["phone_key"],
					"direction": r["direction"],
					"started_at": started_at,
					"duration_seconds": r["duration"],
					"answered": 1 if r["duration"] > 0 else 0,
					"source": r["source"],
					"device_call_id": r["dcid"],
					"device_id": r["did"],
					"call_uid": f"{r['did']}|{r['dcid']}" if (r["did"] and r["dcid"]) else None,
					"dedupe_key": dedupe,
					"logged_by": user,
					"invoice_state": inv.get("custom_sales_invoice_state") if inv else None,
					"dispatched_at": dispatched_at,
					"before_dispatch": 1 if (inv and (not dispatched_at or started_at <= dispatched_at)) else 0,
				}
			).insert(ignore_permissions=True)
			logged += 1
			if inv_name:
				touched.append(inv_name)
		except (frappe.DuplicateEntryError, UniqueValidationError):
			frappe.db.rollback(save_point="order_call_row")
			duplicates += 1
			if inv_name:
				touched.append(inv_name)
		except Exception as exc:
			frappe.db.rollback(save_point="order_call_row")
			rejected.append({"invoice": inv_name, "reason": f"Could not save: {exc}"})
		finally:
			# A failed insert can leave a msgprint behind; the response is data only.
			ml = getattr(frappe.local, "message_log", None)
			if isinstance(ml, list) and len(ml) > msg_mark:
				del ml[msg_mark:]

	touched_sorted = sorted(set(touched))
	is_manager, _scope = _manager_scope()
	summary = call_summary_map_for_user(touched_sorted) if is_manager else {}
	woo_ids = get_woo_order_ids(touched_sorted) if is_manager else {}
	return {
		"logged": logged,
		"duplicates": duplicates,
		"rejected": rejected,
		"invoices": {
			n: {**summary.get(n, _empty_summary()), "woo_order_id": woo_ids.get(n)} for n in touched_sorted
		}
		if is_manager
		else {},
	}


# ── get_order_calls ───────────────────────────────────────────────────────


@frappe.whitelist()
def get_order_calls(invoice: str):
	"""Calls recorded for one order, newest first (manager tier only)."""
	scope = _require_manager_scope()
	invoice = str(invoice or "").strip()
	row = frappe.db.get_value(
		"Sales Invoice", invoice, ["name", "pos_profile", "custom_kanban_profile"], as_dict=True
	)
	if not row:
		frappe.throw(_("Invoice not found"), frappe.DoesNotExistError)
	if scope is not None and _invoice_branch(row) not in scope:
		frappe.throw(_("Not permitted for this branch"), frappe.PermissionError)
	if not _table_ready():
		return []
	rows = frappe.db.sql(
		f"""
		SELECT c.name, c.phone, c.direction, c.started_at, c.duration_seconds, c.answered,
		       c.source, c.logged_by, u.full_name AS logged_by_name, c.before_dispatch
		FROM `tab{CALL_DOCTYPE}` c
		LEFT JOIN `tabUser` u ON u.name = c.logged_by
		WHERE c.sales_invoice = %(inv)s
		ORDER BY c.started_at DESC, c.creation DESC
		""",
		{"inv": invoice},
		as_dict=True,
	)
	woo_order_id = resolve_woo_order_id(invoice)
	return [
		{
			"name": r["name"],
			"woo_order_id": woo_order_id,
			"phone": r.get("phone"),
			"direction": r.get("direction"),
			"started_at": _iso(r.get("started_at")),
			"duration_seconds": cint(r.get("duration_seconds")),
			"answered": bool(cint(r.get("answered"))),
			"source": r.get("source"),
			"logged_by": r.get("logged_by"),
			"logged_by_name": r.get("logged_by_name") or r.get("logged_by"),
			"before_dispatch": bool(cint(r.get("before_dispatch"))),
		}
		for r in rows
	]


# ── get_device_calls ──────────────────────────────────────────────────────

DEVICE_CALLS_LIMIT = 500


@frappe.whitelist()
def get_device_calls(from_date=None, to_date=None, pos_profile=None, only_unmatched=0):
	"""Every call logged in a date range, one entry per physical call (manager tier)."""
	scope = _require_manager_scope()
	fd, td = _parse_dates(from_date, to_date)
	start, end = _day_bounds(fd, td)
	pos_profile = (str(pos_profile).strip() if pos_profile else "") or None
	empty = {"calls": [], "totals": {"calls": 0, "outgoing": 0, "incoming": 0, "answered": 0, "unmatched": 0, "talk_seconds": 0}, "by_user": []}
	if not _table_ready():
		return empty
	params: dict[str, Any] = {"start": start, "end": end}
	where = ""
	if pos_profile:
		if scope is not None and pos_profile not in scope:
			frappe.throw(_("You are not permitted to view branch {0}").format(pos_profile), frappe.PermissionError)
		where = " AND c.pos_profile = %(branch)s"
		params["branch"] = pos_profile
	elif scope is not None:
		if not scope:
			return empty
		where = " AND c.pos_profile IN %(scope)s"
		params["scope"] = tuple(scope)
	rows = frappe.db.sql(
		f"""
		SELECT c.name, c.call_uid, c.sales_invoice, c.customer, c.phone, c.direction, c.started_at,
		       c.duration_seconds, c.answered, c.source, c.logged_by, us.full_name AS logged_by_name,
		       c.pos_profile
		FROM `tab{CALL_DOCTYPE}` c
		LEFT JOIN `tabUser` us ON us.name = c.logged_by
		WHERE c.started_at >= %(start)s AND c.started_at < %(end)s {where}
		ORDER BY c.started_at DESC, c.creation DESC
		LIMIT 20000
		""",
		params,
		as_dict=True,
	)
	groups: dict[str, dict] = {}
	for r in rows:
		key = r.get("call_uid") or f"row:{r['name']}"
		g = groups.get(key)
		if g is None:
			g = groups[key] = {
				"call_uid": r.get("call_uid"),
				"started_at": _iso(r.get("started_at")),
				"phone": r.get("phone"),
				"direction": r.get("direction"),
				"duration_seconds": cint(r.get("duration_seconds")),
				"answered": bool(cint(r.get("answered"))),
				"source": r.get("source"),
				"logged_by": r.get("logged_by"),
				"logged_by_name": r.get("logged_by_name") or r.get("logged_by"),
				"pos_profile": r.get("pos_profile"),
				"invoices": [],
				"_customer": r.get("customer"),
			}
		if r.get("sales_invoice") and r["sales_invoice"] not in g["invoices"]:
			g["invoices"].append(r["sales_invoice"])
		if not g["_customer"] and r.get("customer"):
			g["_customer"] = r["customer"]
		if not g["pos_profile"] and r.get("pos_profile"):
			g["pos_profile"] = r["pos_profile"]
	calls = list(groups.values())
	if cint(only_unmatched):
		calls = [g for g in calls if not g["invoices"]]
	# Totals and per-user counts cover EVERY physical call in the range; only the
	# list returned is cut to the newest DEVICE_CALLS_LIMIT.
	all_calls = calls
	calls = calls[:DEVICE_CALLS_LIMIT]

	# Woo order number per invoice the call is about (batched); null for POS-native.
	call_woo_ids = get_woo_order_ids([n for g in calls for n in g["invoices"]])
	for g in calls:
		g["woo_order_ids"] = {n: call_woo_ids[n] for n in g["invoices"] if n in call_woo_ids}

	cust = sorted({g["_customer"] for g in calls if g["_customer"]})
	cust_names = (
		{c["name"]: c["customer_name"] for c in frappe.get_all("Customer", filters={"name": ["in", cust]}, fields=["name", "customer_name"], limit=0)}
		if cust
		else {}
	)
	totals = {"calls": 0, "outgoing": 0, "incoming": 0, "answered": 0, "unmatched": 0, "talk_seconds": 0}
	users: dict[str, dict] = {}
	for g in calls:
		g["customer_name"] = cust_names.get(g.pop("_customer"))
	for g in all_calls:
		u = users.setdefault(
			g["logged_by"],
			{"user": g["logged_by"], "full_name": g["logged_by_name"], "calls": 0, "outgoing": 0, "incoming": 0, "answered": 0, "talk_seconds": 0, "unmatched": 0},
		)
		for t in (totals, u):
			t["calls"] += 1
			t["outgoing" if g["direction"] == "Outgoing" else "incoming"] += 1
			if g["answered"]:
				t["answered"] += 1
				t["talk_seconds"] += g["duration_seconds"]
			if not g["invoices"]:
				t["unmatched"] += 1
	return {"calls": calls, "totals": totals, "by_user": sorted(users.values(), key=lambda x: -x["calls"])}


# ── get_call_compliance ───────────────────────────────────────────────────


def _pct(part: int, whole: int) -> float:
	return round(100.0 * part / whole, 1) if whole else 0


@frappe.whitelist()
def get_call_compliance(from_date=None, to_date=None, pos_profile=None):
	"""Per-branch share of dispatched orders the customer was called for first.

	Population: submitted invoices whose FIRST 'Out for Delivery' log falls in
	the date range. ``called`` = an Outgoing call at or before dispatch;
	``reached`` = any call with duration > 0 at or before dispatch.
	``by_user`` counts every call logged in the range (same branch filter).
	"""
	scope = _ensure_ops_report_access()
	fd, td = _parse_dates(from_date, to_date)
	start, end = _day_bounds(fd, td)
	pos_profile = (str(pos_profile).strip() if pos_profile else "") or None

	branch_sql = "COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile)"
	# The log scan starts DISPATCH_LOOKBACK_DAYS before the range so it stays
	# index-friendly. Correctness does not depend on that number: an invoice with
	# any Out for Delivery row before ``lo`` is excluded by the NOT EXISTS, and one
	# with its first row in [lo, start) fails the HAVING, so "first OFD inside the
	# range" is exact. The only assumption is cost: the NOT EXISTS probe is by invoice.
	params: dict[str, Any] = {
		"state": OFD_STATE,
		"start": start,
		"end": end,
		"lo": start - timedelta(days=DISPATCH_LOOKBACK_DAYS),
	}
	where = ""
	if pos_profile:
		if scope is not None and pos_profile not in scope:
			frappe.throw(_("You are not permitted to view branch {0}").format(pos_profile), frappe.PermissionError)
		where += f" AND {branch_sql} = %(branch)s"
		params["branch"] = pos_profile
	elif scope is not None:
		if not scope:
			where += " AND 1 = 0"
		else:
			where += f" AND {branch_sql} IN %(scope)s"
			params["scope"] = tuple(scope)

	# Only orders a customer actually waits on at home count: pickups never
	# need a pre-delivery call, and staff orders auto-fulfilled at a branch
	# reach "Out for Delivery" through the branch_fulfilment path, not a courier.
	if frappe.db.has_column("Sales Invoice", "custom_is_pickup"):
		where += " AND IFNULL(si.custom_is_pickup, 0) = 0"
	if frappe.db.has_column("Sales Invoice", "custom_no_courier"):
		where += " AND IFNULL(si.custom_no_courier, 0) = 0"
	where += (
		f" AND NOT EXISTS (SELECT 1 FROM `tab{STATE_LOG_DOCTYPE}` bf"
		" WHERE bf.sales_invoice = si.name AND bf.to_state = %(state)s"
		" AND bf.source = 'branch_fulfilment')"
	)

	has_calls = _table_ready()
	call_cols = (
		f"""COUNT(c.name) AS calls_total,
		       COALESCE(SUM(c.direction = 'Outgoing' AND c.started_at <= d.dispatched_at), 0) AS called_n,
		       COALESCE(SUM(c.duration_seconds > 0 AND c.started_at <= d.dispatched_at), 0) AS reached_n"""
		if has_calls
		else "0 AS calls_total, 0 AS called_n, 0 AS reached_n"
	)
	call_join = f"LEFT JOIN `tab{CALL_DOCTYPE}` c ON c.sales_invoice = si.name" if has_calls else ""
	rows = frappe.db.sql(
		f"""
		SELECT si.name AS invoice, {branch_sql} AS pos_profile, si.customer, si.customer_name,
		       d.dispatched_at, {call_cols}
		FROM (
			SELECT l.sales_invoice, MIN(l.changed_at) AS dispatched_at
			FROM `tab{STATE_LOG_DOCTYPE}` l
			WHERE l.to_state = %(state)s AND l.changed_at >= %(lo)s AND l.changed_at < %(end)s
			  AND NOT EXISTS (
				SELECT 1 FROM `tab{STATE_LOG_DOCTYPE}` e
				WHERE e.sales_invoice = l.sales_invoice AND e.to_state = %(state)s AND e.changed_at < %(lo)s
			  )
			GROUP BY l.sales_invoice
			HAVING MIN(l.changed_at) >= %(start)s
		) d
		JOIN `tabSales Invoice` si ON si.name = d.sales_invoice AND si.docstatus = 1
		{call_join}
		WHERE 1 = 1 {where}
		GROUP BY si.name, si.customer, si.customer_name, d.dispatched_at, {branch_sql}
		""",
		params,
		as_dict=True,
	)

	branches: dict[str, dict] = {}
	uncalled: list[dict] = []
	woo_ids = get_woo_order_ids(
		[r["invoice"] for r in rows if cint(r.get("called_n")) <= 0]
	)
	for r in rows:
		key = r.get("pos_profile") or "(No Profile)"
		b = branches.setdefault(key, {"pos_profile": key, "dispatched": 0, "called": 0, "reached": 0})
		b["dispatched"] += 1
		called = cint(r.get("called_n")) > 0
		if called:
			b["called"] += 1
		if cint(r.get("reached_n")) > 0:
			b["reached"] += 1
		if not called:
			uncalled.append(
				{
					"invoice": r["invoice"],
					"woo_order_id": woo_ids.get(r["invoice"]),
					"pos_profile": key,
					"customer": r.get("customer"),
					"customer_name": r.get("customer_name"),
					"dispatched_at": _iso(r.get("dispatched_at")),
					"calls_total": cint(r.get("calls_total")),
				}
			)

	def _finish(b: dict) -> dict:
		b["called_pct"] = _pct(b["called"], b["dispatched"])
		b["reached_pct"] = _pct(b["reached"], b["dispatched"])
		return b

	branch_list = [_finish(b) for b in sorted(branches.values(), key=lambda x: x["pos_profile"])]
	totals = _finish(
		{
			"dispatched": sum(b["dispatched"] for b in branch_list),
			"called": sum(b["called"] for b in branch_list),
			"reached": sum(b["reached"] for b in branch_list),
		}
	)
	uncalled.sort(key=lambda x: x["dispatched_at"] or "", reverse=True)

	by_user: list[dict] = []
	if has_calls:
		uparams: dict[str, Any] = {"start": start, "end": end}
		uwhere = ""
		if pos_profile:
			uwhere = " AND c.pos_profile = %(branch)s"
			uparams["branch"] = pos_profile
		elif scope is not None:
			if scope:
				uwhere = " AND c.pos_profile IN %(scope)s"
				uparams["scope"] = tuple(scope)
			else:
				uwhere = " AND 1 = 0"
		by_user = [
			{
				"user": u["logged_by"],
				"full_name": u.get("full_name") or u["logged_by"],
				"calls": cint(u["calls"]),
				"answered": cint(u["answered"]),
			}
			for u in frappe.db.sql(
				f"""
				SELECT c.logged_by, us.full_name,
				       COUNT(DISTINCT COALESCE(NULLIF(c.call_uid, ''), c.name)) AS calls,
				       COUNT(DISTINCT CASE WHEN c.answered = 1 THEN COALESCE(NULLIF(c.call_uid, ''), c.name) END) AS answered
				FROM `tab{CALL_DOCTYPE}` c
				LEFT JOIN `tabUser` us ON us.name = c.logged_by
				WHERE c.started_at >= %(start)s AND c.started_at < %(end)s {uwhere}
				GROUP BY c.logged_by, us.full_name
				ORDER BY calls DESC
				""",
				uparams,
				as_dict=True,
			)
		]

	return {
		"from_date": fd.isoformat(),
		"to_date": td.isoformat(),
		"branches": branch_list,
		"totals": totals,
		"by_user": by_user,
		"uncalled": uncalled[:UNCALLED_LIMIT],
	}


# ── device heartbeat ──────────────────────────────────────────────────────

DEVICE_DOCTYPE = "Jarz Call Device"
_PERMISSIONS = ("granted", "denied", "permanently_denied", "unsupported")
STALE_AFTER_HOURS = 2
SYNC_FRESH_MINUTES = 30
SILENT_WINDOW_HOURS = 48
_STAFF_ROLES = ("POS User", "Jarz POS Staff")


def _opt_ms(value: Any) -> datetime | None:
	"""Epoch ms -> site datetime, or None for anything unusable (never raises)."""
	try:
		if value in (None, "", 0, "0"):
			return None
		dt = epoch_ms_to_site_datetime(float(value))
		return dt if dt.year >= 2000 else None
	except Exception:
		return None


def _opt_str(value: Any, limit: int = 140) -> str | None:
	text = str(value).strip()[:limit] if value not in (None, "") else ""
	return text or None


def _request_build() -> int | None:
	try:
		from jarz_pos.api.app_release import BUILD_HEADER, _as_build_number

		headers = getattr(getattr(frappe.local, "request", None), "headers", None)
		return _as_build_number(headers.get(BUILD_HEADER)) if headers is not None else None
	except Exception:
		return None


@frappe.whitelist()
def report_call_device(
	device_id=None,
	permission=None,
	tracking=0,
	pos_profile=None,
	last_sync_ms=None,
	last_call_ms=None,
	calls_seen_48h=None,
	platform=None,
	device_model=None,
):
	"""Heartbeat from the app: what call tracking is doing on this phone.

	Any logged-in user. One upsert by ``device_id`` (a device now used by another
	login is overwritten), a single UPDATE or INSERT. Bad optional values are
	ignored rather than raised.
	"""
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Login required"), frappe.PermissionError)
	device_id = _opt_str(device_id)
	if not device_id:
		frappe.throw(_("device_id is required"))

	values: dict[str, Any] = {
		"user": user,
		"full_name": _opt_str(frappe.db.get_value("User", user, "full_name") or user),
		"tracking": 1 if cint(tracking) else 0,
		"last_seen": now_datetime().replace(microsecond=0),
	}
	perm = str(permission or "").strip().lower()
	if perm in _PERMISSIONS:
		values["permission"] = perm
	hint = _opt_str(pos_profile)
	if hint and frappe.db.exists("POS Profile", hint):
		values["pos_profile"] = hint
	build = _request_build()
	if build is not None:
		values["app_build"] = build
	for field, val in (("last_sync_at", _opt_ms(last_sync_ms)), ("last_call_at", _opt_ms(last_call_ms))):
		if val:
			values[field] = val
	if calls_seen_48h not in (None, ""):
		try:
			values["calls_seen_48h"] = max(int(float(calls_seen_48h)), 0)
		except Exception:
			pass
	for field, val in (("platform", _opt_str(platform, 40)), ("device_model", _opt_str(device_model))):
		if val:
			values[field] = val

	name = frappe.db.get_value(DEVICE_DOCTYPE, {"device_id": device_id}, "name")
	if name:
		frappe.db.set_value(DEVICE_DOCTYPE, name, values)
		return {"ok": True}
	try:
		frappe.db.savepoint("call_device")
		frappe.get_doc({"doctype": DEVICE_DOCTYPE, "device_id": device_id, **values}).insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, UniqueValidationError):
		frappe.db.rollback(save_point="call_device")
		name = frappe.db.get_value(DEVICE_DOCTYPE, {"device_id": device_id}, "name")
		if name:
			frappe.db.set_value(DEVICE_DOCTYPE, name, values)
	return {"ok": True}


def derive_device_status(dev: dict, now: datetime, is_manager_login: bool = False) -> str:
	"""stale > not_tracked > permission_off > not_syncing > no_calls > ok."""
	seen = dev.get("last_seen")
	if not seen or get_datetime(seen) < now - timedelta(hours=STALE_AFTER_HOURS):
		return "stale"
	if is_manager_login or not cint(dev.get("tracking")):
		return "not_tracked"
	if dev.get("permission") != "granted":
		return "permission_off"
	synced = dev.get("last_sync_at")
	if not synced or abs(get_datetime(seen) - get_datetime(synced)) > timedelta(minutes=SYNC_FRESH_MINUTES):
		return "not_syncing"
	if cint(dev.get("calls_seen_48h")) == 0:
		return "no_calls"
	return "ok"


@frappe.whitelist()
def get_call_devices():
	"""Every phone's call-tracking state, plus branch logins that never reported (manager tier).

	Status: ``stale`` (not seen for 2 h), ``not_tracked`` (manager-tier login or
	tracking off), ``permission_off``, ``not_syncing`` (granted but the last
	upload is more than 30 min behind last_seen; an addition to the five asked
	for), ``no_calls`` (synced, but the phone saw no calls in 48 h), ``ok``.
	"""
	from jarz_pos.constants import ROLES

	scope = _require_manager_scope()
	now = now_datetime()
	if not frappe.db.table_exists(DEVICE_DOCTYPE):
		return {"devices": [], "silent_logins": []}

	tier_roles = tuple(set(ROLES.LINE_MANAGER_TIER) | {ROLES.JARZ_MANAGER, ROLES.SYSTEM_MANAGER, ROLES.ADMINISTRATOR})
	devices = frappe.get_all(
		DEVICE_DOCTYPE,
		fields=["device_id", "user", "full_name", "pos_profile", "permission", "tracking", "app_build",
		        "platform", "device_model", "last_seen", "last_sync_at", "last_call_at", "calls_seen_48h"],
		order_by="last_seen desc",
		limit=0,
	)
	users = sorted({d["user"] for d in devices if d.get("user")})  # logins that already reported

	branches: dict[str, set[str]] = {}
	for r in frappe.db.sql(
		"""SELECT pu.user, pu.parent FROM `tabPOS Profile User` pu
		   JOIN `tabPOS Profile` p ON p.name = pu.parent AND p.disabled = 0
		   WHERE pu.parenttype = 'POS Profile'""",
		as_dict=True,
	):
		branches.setdefault(r["user"], set()).add(r["parent"])
	tier_users: set[str] = set()
	staff_users: set[str] = set()
	for r in frappe.db.sql(
		"SELECT parent, role FROM `tabHas Role` WHERE parenttype = 'User' AND role IN %(roles)s",
		{"roles": tier_roles + _STAFF_ROLES},
		as_dict=True,
	):
		(tier_users if r["role"] in tier_roles else staff_users).add(r["parent"])

	uploads: dict[str, int] = {}
	if _table_ready():
		for r in frappe.db.sql(
			f"""SELECT device_id, COUNT(*) AS n FROM `tab{CALL_DOCTYPE}`
			    WHERE creation >= %(since)s AND IFNULL(device_id, '') != '' GROUP BY device_id""",
			{"since": now - timedelta(hours=SILENT_WINDOW_HOURS)},
			as_dict=True,
		):
			uploads[r["device_id"]] = cint(r["n"])

	def _visible(profile_names: set[str]) -> bool:
		return scope is None or bool(profile_names & scope)

	out = []
	for d in devices:
		own = branches.get(d.get("user"), set())
		hint = {d["pos_profile"]} if d.get("pos_profile") else set()
		if not _visible(own | hint):
			continue
		out.append(
			{
				"device_id": d["device_id"],
				"user": d.get("user"),
				"full_name": d.get("full_name"),
				"pos_profile": d.get("pos_profile"),
				"permission": d.get("permission"),
				"tracking": bool(cint(d.get("tracking"))),
				"app_build": d.get("app_build"),
				"last_seen": _iso(d.get("last_seen")),
				"last_sync_at": _iso(d.get("last_sync_at")),
				"last_call_at": _iso(d.get("last_call_at")),
				"calls_seen_48h": d.get("calls_seen_48h"),
				"uploads_48h": uploads.get(d["device_id"], 0),
				"status": derive_device_status(d, now, d.get("user") in tier_users),
			}
		)

	# Branch logins that never opened the updated app's tracking.
	silent = []
	candidates = sorted(staff_users - tier_users - set(users))
	if candidates:
		for u in frappe.db.sql(
			"""SELECT name, full_name, last_active FROM `tabUser`
			   WHERE enabled = 1 AND name IN %(names)s AND last_active >= %(since)s
			   ORDER BY last_active DESC""",
			{"names": tuple(candidates), "since": now - timedelta(hours=SILENT_WINDOW_HOURS)},
			as_dict=True,
		):
			own = branches.get(u["name"], set())
			if own and _visible(own):
				silent.append(
					{
						"user": u["name"],
						"full_name": u.get("full_name") or u["name"],
						"branches": sorted(own),
						"last_active": _iso(u.get("last_active")),
					}
				)
	return {"devices": out, "silent_logins": silent}
