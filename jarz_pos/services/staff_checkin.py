"""Check-in / check-out for the employee's OWN phone (Jarz Staff app).

The punch is a real ``Employee Checkin`` inserted through the normal document
path, so every rule that already governs the HRMS PWA runs unchanged: the HRMS
geofence, the roster gate (``events/employee_checkin``), the any-branch and
courier remote-check-out widening (``services/checkin_location``), the stale
Check Out correction (``services/checkin_log_type``) and the device stamp
(``services/checkin_device``, which reads the ``X-Jarz-Device`` header). This
module only (a) resolves the employee from the session, (b) stamps SERVER time,
and (c) turns the rules' ``ValidationError`` into stable codes the Arabic UI can
map, instead of English text it would have to discard.

The English message matching is deterministic because the insert runs with the
request language forced to ``en`` (Frappe's ``_()`` would otherwise translate the
message we match on).
"""

from __future__ import annotations

import re
from datetime import date as date_cls
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime

from jarz_pos.services import attendance as attendance_service
from jarz_pos.services import checkin_location
from jarz_pos.services import roster as roster_service
from jarz_pos.utils import savepoint_callbacks as spc
from jarz_pos.utils.employee_link import resolve_employee_for_user

CHECKIN = "Employee Checkin"

# Contract codes.
NO_EMPLOYEE = "NO_EMPLOYEE"
CHECKIN_DISABLED = "CHECKIN_DISABLED"
NO_LOCATION = "NO_LOCATION"
NOT_ROSTERED = "NOT_ROSTERED"
DAY_OFF = "DAY_OFF"
OUT_OF_RANGE = "OUT_OF_RANGE"
TOO_SOON = "TOO_SOON"
CLOCK_SKEW = "CLOCK_SKEW"
OTHER = "OTHER"

#: A client clock further than this from the server is reported (never used).
CLOCK_SKEW_SECONDS = 300
#: Longest range ``get_my_checkins`` serves.
MAX_CHECKIN_RANGE_DAYS = 93


def fail(code: str, message: str, **extra: Any) -> dict[str, Any]:
	out: dict[str, Any] = {"ok": False, "code": code, "message": message}
	out.update({k: v for k, v in extra.items() if v is not None})
	return out


# ---------------------------------------------------------------------------
# Settings and small readers
# ---------------------------------------------------------------------------


def _hr_flag(fieldname: str, default: bool) -> bool:
	try:
		if not frappe.get_meta("HR Settings").has_field(fieldname):
			return default
		return bool(cint(frappe.db.get_single_value("HR Settings", fieldname)))
	except Exception:
		return default


def checkin_enabled() -> bool:
	return _hr_flag("allow_employee_checkin_from_mobile_app", True)


def geolocation_required() -> bool:
	return _hr_flag("allow_geolocation_tracking", False)


def _text(value: Any) -> str | None:
	return None if value is None else str(value)


def _time_str(value: Any) -> str | None:
	"""A datetime as ``YYYY-MM-DD HH:MM:SS`` (the site clock, no zone)."""
	if value is None:
		return None
	try:
		return get_datetime(value).strftime("%Y-%m-%d %H:%M:%S")
	except Exception:
		return str(value)


def _checkin_columns() -> list[str]:
	cols = ["name", "log_type", "time", "latitude", "longitude"]
	meta = frappe.get_meta(CHECKIN)
	for extra in ("custom_device_flag", checkin_location.REMOTE_CHECKOUT_FIELD):
		if meta.has_field(extra):
			cols.append(extra)
	if meta.has_field(checkin_location.CHECKOUT_DISTANCE_FIELD):
		cols.append(checkin_location.CHECKOUT_DISTANCE_FIELD)
	if meta.has_field("custom_log_type_note"):
		cols.append("custom_log_type_note")
	return cols


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
	return {
		"name": row.get("name"),
		"log_type": row.get("log_type"),
		"time": _time_str(row.get("time")),
		"device_flag": row.get("custom_device_flag") or None,
		"remote": bool(cint(row.get(checkin_location.REMOTE_CHECKOUT_FIELD))),
		"latitude": row.get("latitude"),
		"longitude": row.get("longitude"),
	}


def last_checkin(employee: str) -> dict[str, Any] | None:
	rows = frappe.get_all(
		CHECKIN,
		filters={"employee": employee},
		fields=_checkin_columns(),
		order_by="time desc",
		limit_page_length=1,
	)
	return rows[0] if rows else None


def next_log_type(last: dict[str, Any] | None) -> str:
	"""The HRMS PWA's alternation: last row IN -> OUT, anything else -> IN."""
	return "OUT" if last and (last.get("log_type") or "").upper() == "IN" else "IN"


# ---------------------------------------------------------------------------
# Shift resolution (same sources as the attendance / roster services)
# ---------------------------------------------------------------------------


def _shift_type_row(shift_type: str | None) -> dict[str, Any] | None:
	if not shift_type:
		return None
	row = frappe.db.get_value(
		"Shift Type",
		shift_type,
		["start_time", "end_time", "allow_check_out_after_shift_end_time"],
		as_dict=True,
	)
	return dict(row) if row else None


def shift_instance(employee: str, day: Any) -> dict[str, Any] | None:
	"""The shift ``employee`` works on the SHIFT DAY ``day`` (it may end after midnight).

	``None`` for no Active assignment, an explicit day off, or a shift type with
	no times. ``start_dt`` / ``end_dt`` are real datetimes; ``end_dt`` is the
	next calendar day for a cross-midnight shift (every branch shift is one).
	"""
	day = getdate(day)
	if not roster_service.hrms_available():
		return None
	if frappe.db.exists(roster_service.DAY_OFF_DOCTYPE, {"employee": employee, "off_date": day}):
		return None
	assignment = roster_service._assignment_on(employee, day)
	if not assignment:
		return None
	return _build_instance(assignment, day)


def _build_instance(assignment: dict[str, Any], day: date_cls) -> dict[str, Any] | None:
	shift = _shift_type_row(assignment.get("shift_type"))
	if not shift:
		return None
	start = roster_service._as_timedelta(shift.get("start_time"))
	end = roster_service._as_timedelta(shift.get("end_time"))
	if start is None or end is None:
		return None
	midnight = datetime.combine(day, datetime.min.time())
	start_dt = midnight + start
	end_dt = midnight + end
	if end <= start:
		end_dt += timedelta(days=1)
	return {
		"date": day,
		"shift_type": assignment.get("shift_type"),
		"shift_location": assignment.get("shift_location") or None,
		"start_dt": start_dt,
		"end_dt": end_dt,
		"start": attendance_service._hhmm(shift.get("start_time")),
		"end": attendance_service._hhmm(shift.get("end_time")),
		"crosses_midnight": end <= start,
		"checkout_grace": timedelta(minutes=cint(shift.get("allow_check_out_after_shift_end_time"))),
	}


def current_shift(employee: str, now: datetime, last: dict[str, Any] | None) -> dict[str, Any] | None:
	"""The shift the card should show right now.

	After midnight yesterday's cross-midnight shift may still be running; it wins
	while the person is clocked in (or has no shift of their own today), so a
	00:30 check-out is shown against the shift being ended, not tomorrow's.
	"""
	today = getdate(now)
	todays = shift_instance(employee, today)
	yesterday = shift_instance(employee, add_days(today, -1))
	if (
		yesterday
		and yesterday["crosses_midnight"]
		and now <= yesterday["end_dt"] + yesterday["checkout_grace"]
	):
		if (last and (last.get("log_type") or "").upper() == "IN") or not todays:
			return yesterday
	return todays


def _location_payload(shift: dict[str, Any] | None) -> dict[str, Any] | None:
	if not shift:
		return None
	location = shift.get("shift_location")
	row = None
	if location:
		row = frappe.db.get_value(
			"Shift Location",
			location,
			["location_name", "checkin_radius", "latitude", "longitude"],
			as_dict=True,
		)
	return {
		"shift_type": shift.get("shift_type"),
		"start": shift.get("start"),
		"end": shift.get("end"),
		"branch": location,
		"location_name": (row or {}).get("location_name") or location,
		"latitude": (row or {}).get("latitude"),
		"longitude": (row or {}).get("longitude"),
		"radius": (row or {}).get("checkin_radius"),
	}


# ---------------------------------------------------------------------------
# get_checkin_state
# ---------------------------------------------------------------------------


def get_checkin_state() -> dict[str, Any]:
	who = resolve_employee_for_user()
	if not who:
		return fail(NO_EMPLOYEE, "Your account is not linked to an active employee.")
	employee = who["employee"]
	now = now_datetime()
	last = last_checkin(employee)
	shift = current_shift(employee, now, last)
	return {
		"ok": True,
		"employee": employee,
		"employee_name": who["employee_name"],
		"checkin_enabled": checkin_enabled(),
		"geolocation_required": geolocation_required(),
		"next_log_type": next_log_type(last),
		"last": (
			{
				"log_type": last.get("log_type"),
				"time": _time_str(last.get("time")),
				"device_flag": last.get("custom_device_flag") or None,
				"remote": bool(cint(last.get(checkin_location.REMOTE_CHECKOUT_FIELD))),
			}
			if last
			else None
		),
		"today_shift": _location_payload(shift),
		"can_checkout_anywhere": checkin_location.may_checkout_anywhere(employee),
		"may_checkin_any_branch": checkin_location.is_any_branch(employee),
		"server_time": _time_str(now),
	}


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _parse_client_time(value: Any) -> datetime | None:
	"""A naive site-clock datetime from the client's string, or None.

	An ISO string with an offset is converted to the site zone; a bare one is
	taken as already being site time (that is what the PWA sends).
	"""
	if not value:
		return None
	try:
		parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
		if parsed.tzinfo is not None:
			from zoneinfo import ZoneInfo

			parsed = parsed.astimezone(ZoneInfo(frappe.utils.get_system_timezone()))
		return parsed.replace(tzinfo=None)
	except Exception:
		return None


def _number(value: Any) -> float | None:
	try:
		if value is None or value == "":
			return None
		return float(value)
	except (TypeError, ValueError):
		return None


def _distance_to_shift(
	latitude: float, longitude: float, shift: dict[str, Any] | None
) -> tuple[float | None, str | None]:
	"""Metres to today's branch (else the nearest measurable one), and which one."""
	try:
		from hrms.hr.utils import get_distance_between_coordinates

		candidates: list[dict[str, Any]] = []
		location = (shift or {}).get("shift_location")
		if location:
			row = frappe.db.get_value("Shift Location", location, ["latitude", "longitude"], as_dict=True)
			if row and row.get("latitude") is not None:
				candidates.append(dict(row, name=location))
		if not candidates:
			candidates = checkin_location.measurable_locations()
		best = None
		for row in candidates:
			d = get_distance_between_coordinates(row["latitude"], row["longitude"], latitude, longitude)
			if best is None or d < best[0]:
				best = (d, row["name"])
		return (round(best[0], 1), best[1]) if best else (None, None)
	except Exception:
		return None, None


def classify_error(exc: BaseException, message: str) -> str:
	"""Map a rule's refusal to a contract code. ``message`` is the English text."""
	from jarz_pos.events.employee_checkin import RosterCheckinBlocked
	from jarz_pos.services.checkin_log_type import CheckOutTooSoonError

	text = (message or "").lower()
	if isinstance(exc, CheckOutTooSoonError) or "already has a log with the same timestamp" in text:
		return TOO_SOON
	if isinstance(exc, RosterCheckinBlocked):
		return DAY_OFF if "marked off" in text else NOT_ROSTERED
	if "latitude and longitude values are required" in text:
		return NO_LOCATION
	try:
		from hrms.hr.doctype.employee_checkin.employee_checkin import CheckinRadiusExceededError

		if isinstance(exc, CheckinRadiusExceededError):
			return OUT_OF_RANGE
	except Exception:
		pass
	if "you must be within" in text:
		return OUT_OF_RANGE
	if "not on the roster" in text:
		return NOT_ROSTERED
	if "marked off today" in text:
		return DAY_OFF
	return OTHER


def _message_of(exc: BaseException) -> str:
	"""The English text of a refusal, stripped of HTML."""
	try:
		from frappe.utils import strip_html_tags

		return strip_html_tags(str(exc)).strip() or exc.__class__.__name__
	except Exception:
		return str(exc) or exc.__class__.__name__


def check(
	log_type: str,
	latitude: Any = None,
	longitude: Any = None,
	accuracy: Any = None,
	client_time: Any = None,
) -> dict[str, Any]:
	who = resolve_employee_for_user()
	if not who:
		return fail(NO_EMPLOYEE, "Your account is not linked to an active employee.")
	employee = who["employee"]

	log_type = str(log_type or "").strip().upper()
	if log_type not in ("IN", "OUT"):
		return fail(OTHER, "log_type must be IN or OUT.")
	if not checkin_enabled():
		return fail(CHECKIN_DISABLED, "Check-in from the mobile app is switched off.")

	lat = _number(latitude)
	lng = _number(longitude)
	if geolocation_required() and (not lat and not lng):
		return fail(NO_LOCATION, "Your location is required for checking in.")

	now = now_datetime().replace(microsecond=0)
	skew_s = None
	client = _parse_client_time(client_time)
	if client is not None:
		diff = int((client - now).total_seconds())
		if abs(diff) > CLOCK_SKEW_SECONDS:
			skew_s = diff

	doc = frappe.get_doc(
		{
			"doctype": CHECKIN,
			"employee": employee,
			"log_type": log_type,
			"time": now,
			"latitude": lat or 0,
			"longitude": lng or 0,
		}
	)

	previous_lang = getattr(frappe.local, "lang", None)
	frappe.local.lang = "en"
	# A refused punch must leave nothing behind (the device stamp can register a
	# phone before a later rule refuses), but must not roll back anything the
	# request did before it -- hence a savepoint, not a full rollback.
	snapshot = _savepoint()
	try:
		# ignore_permissions: the employee is forced from the session above, and
		# the PWA's own insert is allowed by the Employee DocPerm anyway; this
		# only avoids a false refusal from a User Permission quirk.
		doc.insert(ignore_permissions=True)
	except frappe.ValidationError as exc:
		return _refusal(exc, employee, now, lat, lng, snapshot)
	except frappe.PermissionError as exc:
		_discard_failed_insert(snapshot)
		return fail(OTHER, _message_of(exc) or "Not permitted.")
	finally:
		frappe.local.lang = previous_lang

	row = frappe.db.get_value(CHECKIN, doc.name, _checkin_columns(), as_dict=True) or {}
	payload = _row_payload(row)
	payload["distance_m"] = row.get(checkin_location.CHECKOUT_DISTANCE_FIELD)
	converted = bool(row.get("custom_log_type_note"))
	if converted:
		message = row.get("custom_log_type_note")
	else:
		message = "Checked out." if payload["log_type"] == "OUT" else "Checked in."
	out: dict[str, Any] = {
		"ok": True,
		"checkin": {
			k: payload[k] for k in ("name", "log_type", "time", "device_flag", "remote", "distance_m")
		},
		"message": message,
		"converted": converted and payload["log_type"] != log_type,
	}
	if skew_s is not None:
		out["warning"] = CLOCK_SKEW
		out["clock_skew_s"] = skew_s
	return out


_SAVEPOINT = "staff_checkin_insert"


def _savepoint() -> tuple[int, int]:
	"""Open the savepoint; returns the commit-callback snapshot to roll back to."""
	snapshot = spc.mark()
	try:
		frappe.db.savepoint(_SAVEPOINT)
	except Exception:
		pass
	return snapshot


def _discard_failed_insert(snapshot: tuple[int, int]) -> None:
	"""Drop whatever the aborted insert wrote (a device registration, say), the
	commit callbacks it queued, and its messages."""
	try:
		spc.rollback_to(_SAVEPOINT, snapshot)
	except Exception:
		pass
	try:
		frappe.clear_messages()
	except Exception:
		pass


def _refusal(
	exc: frappe.ValidationError,
	employee: str,
	now: datetime,
	lat: float | None,
	lng: float | None,
	snapshot: tuple[int, int],
) -> dict[str, Any]:
	message = _message_of(exc)
	code = classify_error(exc, message)
	_discard_failed_insert(snapshot)
	extra: dict[str, Any] = {}
	if code == OUT_OF_RANGE and lat is not None and lng is not None:
		shift = current_shift(employee, now, last_checkin(employee))
		distance, branch = _distance_to_shift(lat, lng, shift)
		extra = {"distance_m": distance, "branch": (shift or {}).get("shift_location") or branch}
	return fail(code, message, **extra)


# ---------------------------------------------------------------------------
# History and attendance
# ---------------------------------------------------------------------------


def get_my_checkins(from_date: Any, to_date: Any) -> dict[str, Any]:
	who = resolve_employee_for_user()
	if not who:
		return fail(NO_EMPLOYEE, "Your account is not linked to an active employee.")
	try:
		start = getdate(from_date)
		end = getdate(to_date)
	except Exception:
		return fail(OTHER, "from_date and to_date must be dates.")
	if end < start:
		start, end = end, start
	if (end - start).days + 1 > MAX_CHECKIN_RANGE_DAYS:
		return fail(OTHER, f"Choose a range of {MAX_CHECKIN_RANGE_DAYS} days or fewer.")

	rows = frappe.get_all(
		CHECKIN,
		filters={
			"employee": who["employee"],
			"time": ("between", [f"{start} 00:00:00", f"{add_days(end, 1)} 00:00:00"]),
		},
		fields=_checkin_columns(),
		order_by="time desc",
		limit_page_length=0,
	)
	return {"ok": True, "rows": [_row_payload(r) for r in rows]}


def _worked_minutes(cell: dict[str, Any]) -> int:
	hours = cell.get("worked_hours")
	return int(round(flt(hours) * 60)) if hours else 0


def get_my_attendance(month: str | None = None) -> dict[str, Any]:
	who = resolve_employee_for_user()
	if not who:
		return fail(NO_EMPLOYEE, "Your account is not linked to an active employee.")
	month = (month or "").strip() or now_datetime().strftime("%Y-%m")
	if not re.match(r"^\d{4}-(0[1-9]|1[0-2])$", month):
		return fail(OTHER, "month must be YYYY-MM.")
	if not attendance_service.hrms_available():
		return fail(OTHER, "Attendance is not available on this site.")

	employee = who["employee"]
	start, end = attendance_service.month_bounds(month)
	grid = attendance_service.build_grid(start, end, employee=employee, unrestricted=True)
	cells = grid["cells"].get(employee, {})

	days = []
	for key in sorted(cells):
		cell = cells[key]
		late = cell.get("late_minutes")
		days.append(
			{
				"date": cell.get("date"),
				"status": cell.get("status"),
				"shift_type": cell.get("shift_type"),
				"start": cell.get("scheduled_start"),
				"end": cell.get("scheduled_end"),
				"branch": cell.get("shift_location"),
				"first_in": cell.get("first_in"),
				"last_out": cell.get("last_out"),
				"late_minutes": max(int(late), 0) if late else 0,
				"worked_minutes": _worked_minutes(cell),
			}
		)
	totals = attendance_service.totals_for(cells.values())
	return {
		"ok": True,
		"days": days,
		"totals": {
			"present": totals["present_days"],
			"late": totals["late_days"] + totals["late_unmatched_days"],
			"absent": totals["absent_days"],
			"off": totals["off_days"],
			"worked_minutes": sum(d["worked_minutes"] for d in days),
		},
	}
