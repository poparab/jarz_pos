"""Check-in / check-out reminders for the Jarz Staff app (scheduler, every 10 min).

Off until ``Jarz POS Settings.enable_staff_checkin_reminders`` is ticked. Four
kinds, each sent at most once per (employee, shift date, kind) -- the guard is a
``frappe.cache`` key with a 36 h TTL, written BEFORE the push is queued so a
failed send is never retried into a storm:

``checkin_reminder``  shift start + 15 min, no Check In  -> the employee (Staff app)
``branch_missing``    same moment                       -> the branch's POS devices
``late_escalation``   shift start + 45 min, still none  -> the branch's JARZ line managers
``checkout_reminder`` shift end + 30 min, last punch IN -> the employee (Staff app)

Shifts come from the same sources the attendance / roster services use: Active
submitted Shift Assignment, an explicit ``Jarz Roster Day Off`` wins, the
employee's holiday list is honoured, and the shift day is the date the shift
STARTS -- every branch shift ends after midnight, so yesterday's shift is
considered too while it (plus a grace) is still running.

Never raises: a reminder job that throws would take the scheduler tick with it.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe.utils import add_days, getdate, now_datetime

from jarz_pos.constants import ROLES
from jarz_pos.services import attendance as attendance_service
from jarz_pos.services import roster as roster_service
from jarz_pos.services import staff_checkin as staff_checkin_service
from jarz_pos.services.staff_push import send_staff_push
from jarz_pos.utils.settings_utils import single_flag

SETTINGS = "Jarz POS Settings"
FLAG = "enable_staff_checkin_reminders"

KIND_CHECKIN = "checkin_reminder"
KIND_BRANCH = "branch_missing"
KIND_ESCALATION = "late_escalation"
KIND_CHECKOUT = "checkout_reminder"

CHECKIN_AFTER = timedelta(minutes=15)
ESCALATE_AFTER = timedelta(minutes=45)
CHECKOUT_AFTER = timedelta(minutes=30)
#: A check-out reminder is pointless hours later; stop asking.
CHECKOUT_UNTIL = timedelta(hours=4)
#: How early before the shift a punch still counts as "this shift's arrival".
EARLY_WINDOW = timedelta(hours=3)
#: Punches after the shift end that still belong to the shift (late check-out).
LATE_WINDOW = timedelta(hours=6)

CACHE_PREFIX = "jarz_staff_reminder"
CACHE_TTL_SECONDS = 36 * 3600


def _safe_log(title: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), title, defer_insert=True)
	except Exception:
		pass


def enabled() -> bool:
	try:
		return single_flag(SETTINGS, FLAG, False)
	except Exception:
		return False


def _key(kind: str, employee: str, shift_date: Any) -> str:
	return f"{CACHE_PREFIX}:{kind}:{employee}:{getdate(shift_date)}"


def claim(kind: str, employee: str, shift_date: Any) -> bool:
	"""True the first time (employee, date, kind) is seen in 36 h; False after."""
	try:
		cache = frappe.cache()
		# One atomic Redis SET NX EX: two overlapping ticks can never both win.
		won = cache.set(cache.make_key(_key(kind, employee, shift_date)), 1, ex=CACHE_TTL_SECONDS, nx=True)
		return bool(won)
	except Exception:
		# No cache -> no way to dedupe -> do not send (better silent than a storm).
		return False


# ---------------------------------------------------------------------------
# What is due (pure: unit-testable without a site)
# ---------------------------------------------------------------------------


def due_kinds(
	now: datetime,
	start_dt: datetime,
	end_dt: datetime,
	has_in: bool,
	last_is_in: bool,
	has_punch: bool,
) -> list[str]:
	"""Which reminder kinds are due for ONE shift instance right now."""
	kinds: list[str] = []
	if not has_in and start_dt + CHECKIN_AFTER <= now < end_dt:
		kinds += [KIND_CHECKIN, KIND_BRANCH]
	if not has_in and start_dt + ESCALATE_AFTER <= now < end_dt:
		kinds.append(KIND_ESCALATION)
	if has_punch and last_is_in and end_dt + CHECKOUT_AFTER <= now <= end_dt + CHECKOUT_UNTIL:
		kinds.append(KIND_CHECKOUT)
	return kinds


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


def _assignments(day_from, day_to) -> list[dict[str, Any]]:
	return frappe.get_all(
		"Shift Assignment",
		filters={
			"docstatus": 1,
			"status": "Active",
			"start_date": ("<=", day_to),
		},
		or_filters=[["end_date", ">=", day_from], ["end_date", "is", "not set"]],
		fields=["employee", "shift_type", "shift_location", "start_date", "end_date"],
		order_by="start_date desc",
		limit_page_length=0,
	)


def _assignment_covering(rows: list[dict[str, Any]], day) -> dict[str, Any] | None:
	for row in rows:  # already start_date desc, like roster._assignment_on
		if getdate(row["start_date"]) <= day and (not row.get("end_date") or getdate(row["end_date"]) >= day):
			return row
	return None


def _employee_rows(employees: list[str]) -> dict[str, dict[str, Any]]:
	if not employees:
		return {}
	fields = ["name", "employee_name", "user_id", "status"]
	exempt = attendance_service._employee_exempt_field_exists()
	if exempt:
		fields.append(attendance_service.EMPLOYEE_EXEMPT_FIELD)
	rows = frappe.get_all(
		"Employee",
		filters={"name": ("in", employees), "status": "Active"},
		fields=fields,
		limit_page_length=0,
	)
	return {r["name"]: r for r in rows}


def _punches(employees: list[str], since: datetime) -> dict[str, list[tuple[datetime, str]]]:
	out: dict[str, list[tuple[datetime, str]]] = {}
	if not employees:
		return out
	rows = frappe.get_all(
		"Employee Checkin",
		filters={"employee": ("in", employees), "time": (">=", since)},
		fields=["employee", "time", "log_type"],
		order_by="time asc",
		limit_page_length=0,
	)
	for row in rows:
		out.setdefault(row["employee"], []).append((row["time"], (row.get("log_type") or "").upper()))
	return out


def branch_recipients(shift_location: str | None) -> list[str]:
	"""Enabled users of the POS Profile mapped to this Shift Location."""
	if not shift_location:
		return []
	try:
		from jarz_pos.api import notifications as n
		from jarz_pos.services import branch_access

		profile = branch_access.profile_for_shift_location(shift_location)
		if not profile:
			return []
		users = n._get_users_for_pos_profiles([profile])
		if not users:
			return []
		return sorted(frappe.get_all("User", filters={"name": ("in", users), "enabled": 1}, pluck="name"))
	except Exception:
		_safe_log("staff_reminder_branch_recipients_failed")
		return []


def line_managers(users: list[str]) -> list[str]:
	"""Those of ``users`` holding a JARZ line-manager role."""
	if not users:
		return []
	roles = [ROLES.JARZ_LINE_MANAGER, ROLES.JARZ_LINE_MANAGER_ALT]
	try:
		return sorted(
			set(
				frappe.get_all(
					"Has Role",
					filters={"parent": ("in", users), "parenttype": "User", "role": ("in", roles)},
					pluck="parent",
				)
			)
		)
	except Exception:
		_safe_log("staff_reminder_line_managers_failed")
		return []


# ---------------------------------------------------------------------------
# Texts (Egyptian Arabic first, English underneath: the push has no language)
# ---------------------------------------------------------------------------


def _hhmm(dt: datetime) -> str:
	return dt.strftime("%H:%M")


def _texts(kind: str, name: str, start_dt: datetime, end_dt: datetime) -> tuple[str, str]:
	if kind == KIND_CHECKIN:
		return (
			"تذكير بتسجيل الحضور · Check-in reminder",
			f"ورديتك بدأت {_hhmm(start_dt)} ولسه مسجلتش حضور.\nYour shift started at {_hhmm(start_dt)} - please check in.",
		)
	if kind == KIND_BRANCH:
		return (
			"موظف لسه ماسجلش حضور · Not checked in",
			f"{name} لسه ماسجلش حضور (الوردية {_hhmm(start_dt)}).\n{name} has not checked in (shift {_hhmm(start_dt)}).",
		)
	if kind == KIND_ESCALATION:
		return (
			"غياب عن بداية الوردية · No-show",
			f"{name} لسه ماسجلش حضور بعد 45 دقيقة من بداية الوردية ({_hhmm(start_dt)}).\n"
			f"{name} still has not checked in 45 minutes after shift start ({_hhmm(start_dt)}).",
		)
	return (
		"تذكير بتسجيل الانصراف · Check-out reminder",
		f"ورديتك خلصت {_hhmm(end_dt)}. متنساش تسجل انصراف.\nYour shift ended at {_hhmm(end_dt)} - please check out.",
	)


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


def run_staff_checkin_reminders(now: datetime | None = None) -> dict[str, int]:
	"""Scheduler entry point. Never raises."""
	summary = {
		"employees": 0,
		"checkin_reminder": 0,
		"branch_missing": 0,
		"late_escalation": 0,
		"checkout_reminder": 0,
	}
	try:
		if not enabled() or not roster_service.hrms_available():
			return summary
		now = now or now_datetime()
		_run(now, summary)
	except Exception:
		_safe_log("staff_checkin_reminders_failed")
	return summary


def _run(now: datetime, summary: dict[str, int]) -> None:
	today = getdate(now)
	yesterday = add_days(today, -1)
	assignments = _assignments(yesterday, today)
	if not assignments:
		return
	employees = sorted({a["employee"] for a in assignments})
	emp_rows = _employee_rows(employees)
	employees = [e for e in employees if e in emp_rows]
	if not employees:
		return
	summary["employees"] = len(employees)

	day_offs = {
		(r["employee"], str(getdate(r["off_date"])))
		for r in frappe.get_all(
			roster_service.DAY_OFF_DOCTYPE,
			filters={"employee": ("in", employees), "off_date": ("between", [yesterday, today])},
			fields=["employee", "off_date"],
			limit_page_length=0,
		)
	}
	holidays = attendance_service._holidays(employees, yesterday, today)
	punches = _punches(employees, datetime.combine(yesterday, datetime.min.time()) - EARLY_WINDOW)
	by_employee: dict[str, list[dict[str, Any]]] = {}
	for row in assignments:
		by_employee.setdefault(row["employee"], []).append(row)

	for employee in employees:
		try:
			_run_employee(
				now,
				employee,
				emp_rows[employee],
				by_employee,
				day_offs,
				holidays,
				punches,
				yesterday,
				today,
				summary,
			)
		except Exception:
			_safe_log("staff_checkin_reminders_employee_failed")


def _run_employee(
	now: datetime,
	employee: str,
	emp: dict[str, Any],
	by_employee: dict[str, list[dict[str, Any]]],
	day_offs: set,
	holidays: dict,
	punches: dict,
	yesterday,
	today,
	summary: dict[str, int],
) -> None:
	if emp.get(attendance_service.EMPLOYEE_EXEMPT_FIELD):
		return
	for day in (yesterday, today):
		try:
			_run_day(now, employee, emp, day, by_employee, day_offs, holidays, punches, summary)
		except Exception:
			_safe_log("staff_checkin_reminders_day_failed")


def _run_day(
	now: datetime,
	employee: str,
	emp: dict[str, Any],
	day,
	by_employee: dict[str, list[dict[str, Any]]],
	day_offs: set,
	holidays: dict,
	punches: dict,
	summary: dict[str, int],
) -> None:
	key = str(day)
	if (employee, key) in day_offs or key in holidays.get(employee, set()):
		return
	assignment = _assignment_covering(by_employee.get(employee, []), day)
	if not assignment:
		return
	shift = staff_checkin_service._build_instance(assignment, day)
	if not shift:
		return
	start_dt, end_dt = shift["start_dt"], shift["end_dt"]
	if now < start_dt + CHECKIN_AFTER or now > end_dt + CHECKOUT_UNTIL:
		return
	mine = [
		(t, lt) for t, lt in punches.get(employee, []) if start_dt - EARLY_WINDOW <= t <= end_dt + LATE_WINDOW
	]
	kinds = due_kinds(
		now,
		start_dt,
		end_dt,
		has_in=any(lt == "IN" for _t, lt in mine),
		last_is_in=bool(mine) and mine[-1][1] == "IN",
		has_punch=bool(mine),
	)
	for kind in kinds:
		if claim(kind, employee, day):
			_send(kind, emp, shift, summary)


def _send(kind: str, emp: dict[str, Any], shift: dict[str, Any], summary: dict[str, int]) -> None:
	name = emp.get("employee_name") or emp["name"]
	title, body = _texts(kind, name, shift["start_dt"], shift["end_dt"])
	data = {"kind": kind, "key": f"{emp['name']}-{getdate(shift['date'])}"}
	own_user = emp.get("user_id")

	if kind in (KIND_CHECKIN, KIND_CHECKOUT):
		if own_user:
			send_staff_push([own_user], title, body, dict(data, route="/checkin"), apps=("staff",))
			summary[kind] += 1
		return

	members = [u for u in branch_recipients(shift.get("shift_location")) if u != own_user]
	if kind == KIND_BRANCH:
		recipients, route, apps = members, "/", ("pos", "")
	else:
		recipients, route, apps = line_managers(members), "/", ("pos", "", "staff")
	if recipients:
		send_staff_push(recipients, title, body, dict(data, route=route), apps=apps)
		summary[kind] += 1
