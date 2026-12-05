"""Employee self-service for the Jarz Staff app (feature ``staff-app``, module B).

Thin transport lives in :mod:`jarz_pos.api.staff`; every rule is here.

Identity rule
-------------
The employee is ALWAYS the session user's own Active Employee
(:func:`jarz_pos.utils.employee_link.resolve_employee_for_user`). No function
here takes an employee id from the client.

Error shape
-----------
User-facing refusals are *returned*, not thrown, so the (Arabic) app can map the
code: ``{"ok": False, "code": "...", "message": "<English>"}``. Success is
``{"ok": True, ...}``. Unexpected errors still raise.

Nothing in this module re-implements an HR rule. It slices what exists:

* schedule  -> the single-employee slice of ``services.roster.get_month``
* tasks     -> ``services.task_board`` rules, ``api.tasks`` loaders and payload
* advances  -> ``api.employee_advances`` create / approve / reject (same
  accounting path as the line-manager flow)
* day off   -> new ``Jarz Day Off Request``; approval calls
  ``services.roster.set_day_off`` per date
"""

from __future__ import annotations

from datetime import date as date_cls
from typing import Any

import frappe
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate, strip_html

from jarz_pos.constants import ROLES
from jarz_pos.services import attendance as attendance_service
from jarz_pos.services import roster as roster_service
from jarz_pos.services import task_board as tb
from jarz_pos.utils import savepoint_callbacks as spc
from jarz_pos.utils.employee_link import (
	ADVANCE_DOCTYPE,
	F_SALARY_MONTH,
	advance_has_field,
	hrms_available,
	open_advance_balance,
	resolve_employee_for_user,
)

DAY_OFF_REQUEST = "Jarz Day Off Request"
DAY_OFF_KINDS = ("Vacation", "Sick", "Unpaid", "Other")
SCHEDULE_MAX_DAYS = 62
DAY_OFF_MAX_DAYS = 31
LIST_LIMIT = 100

#: Statuses an assignee may move a card to from the Staff app. Done stays with
#: the creator / a manager even when the assignee created the card.
STAFF_TARGETS = (tb.STATUS_TODO, tb.STATUS_IN_PROGRESS, tb.STATUS_IN_REVIEW)

F_PAYING_ACCOUNT = "custom_jarz_paying_account"
F_REQUESTED_BY = "custom_jarz_requested_by"
F_APPROVED_ON = "custom_jarz_approved_on"


# ── Small helpers ────────────────────────────────────────────────────────────


def refuse(code: str, message: str, **extra: Any) -> dict[str, Any]:
	out: dict[str, Any] = {"ok": False, "code": code, "message": message}
	out.update(extra)
	return out


def _no_employee() -> dict[str, Any]:
	return refuse("NO_EMPLOYEE", "Your account is not linked to an active employee.")


def day_off_ready() -> bool:
	"""False between a code deploy and `bench migrate` (and on CI, which never migrates):
	the Jarz Day Off Request table does not exist yet, so reads degrade to "none" and
	writes refuse instead of raising."""
	try:
		return bool(frappe.db.table_exists(DAY_OFF_REQUEST))
	except Exception:
		return False


def _day_off_not_ready() -> dict[str, Any]:
	return refuse("NOT_READY", "Day-off requests are not available yet. Please try again later.")


def _me() -> dict[str, Any] | None:
	return resolve_employee_for_user(frappe.session.user)


def _s(value: Any) -> str | None:
	if value in (None, ""):
		return None
	return str(value)


def _msg(exc: BaseException) -> str:
	"""A thrown frappe message as plain text."""
	text = strip_html(str(exc or "")).strip()
	return text or exc.__class__.__name__


def _parse_date(value: Any) -> date_cls | None:
	if value in (None, ""):
		return None
	try:
		return getdate(value)
	except Exception:
		return None


def _flag(value: Any) -> bool:
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes", "y", "on")
	return bool(value)


def roles_of(user: str | None = None) -> set[str]:
	try:
		return {str(r) for r in (frappe.get_roles(user or frappe.session.user) or []) if r}
	except Exception:
		return set()


def is_approver(user: str | None = None) -> bool:
	"""Same gate as ``approve_employee_advance``: System/POS Manager, JARZ Manager, Administrator."""
	return bool(roles_of(user) & (ROLES.ADMIN | {ROLES.JARZ_MANAGER}))


def is_line_manager(user: str | None = None) -> bool:
	return bool(roles_of(user) & {ROLES.JARZ_LINE_MANAGER, ROLES.JARZ_LINE_MANAGER_ALT})


def _not_approver() -> dict[str, Any]:
	return refuse("NOT_APPROVER", "Only managers can decide requests.")


def _user_of_employee(employee: str | None) -> str | None:
	if not employee:
		return None
	return frappe.db.get_value("Employee", employee, "user_id") or None


def _user_names(users: list[str]) -> dict[str, str]:
	wanted = sorted({u for u in users if u})
	if not wanted:
		return {}
	rows = frappe.get_all(
		"User", filters={"name": ["in", wanted]}, fields=["name", "full_name"], limit_page_length=0
	)
	names = {r.name: (r.full_name or r.name) for r in rows}
	for u in wanted:
		names.setdefault(u, u)
	return names


def _employee_info(employees: list[str]) -> dict[str, dict[str, Any]]:
	wanted = sorted({e for e in employees if e})
	if not wanted:
		return {}
	rows = frappe.get_all(
		"Employee",
		filters={"name": ["in", wanted]},
		fields=["name", "employee_name", "branch", "user_id"],
		limit_page_length=0,
	)
	return {r.name: dict(r) for r in rows}


# ── Pushes (best effort, never block the request) ────────────────────────────


def _approver_users(exclude: str | None = None) -> list[str]:
	try:
		from jarz_pos.api.notifications import _get_users_with_roles

		users = _get_users_with_roles([ROLES.JARZ_MANAGER])
	except Exception:
		return []
	return [u for u in users if u and u != "Guest" and u != exclude]


def _push(
	users: list[str],
	ar: tuple[str, str],
	en: tuple[str, str],
	kind: str,
	route: str,
	apps: tuple = ("staff",),
	extra: dict[str, Any] | None = None,
) -> None:
	"""Send *ar* / *en* (title, body) to *users* via ``staff_push.send_staff_push``.

	Recipients are split by their own language. Never raises: a push that cannot
	be sent must not undo the request or decision that caused it.
	"""
	try:
		users = sorted({u for u in users if u and u != "Guest"})
		if not users:
			return
		try:
			from jarz_pos.api.notifications import outbound_alerts_suppressed

			if outbound_alerts_suppressed("staff_request"):
				return
		except Exception:
			pass
		from jarz_pos.services.staff_push import send_staff_push  # lazy: worker A owns it

		languages = {
			r.name: r.language
			for r in frappe.get_all(
				"User", filters={"name": ["in", users]}, fields=["name", "language"], limit_page_length=0
			)
		}
		arabic = [u for u in users if tb.is_arabic(languages.get(u))]
		english = [u for u in users if u not in arabic]
		data = {"kind": kind, "route": route}
		data.update(extra or {})
		# Staff UI defaults to Arabic: users with no language set get Arabic.
		no_lang = [u for u in english if not languages.get(u)]
		arabic = sorted(set(arabic) | set(no_lang))
		english = [u for u in english if u not in no_lang]
		if arabic:
			send_staff_push(arabic, ar[0], ar[1], data, apps)
		if english:
			send_staff_push(english, en[0], en[1], data, apps)
	except Exception:
		try:
			frappe.log_error(frappe.get_traceback(), "staff_self_service: push failed", defer_insert=True)
		except Exception:
			pass


# ── Bootstrap ────────────────────────────────────────────────────────────────


def get_staff_bootstrap() -> dict[str, Any]:
	user = frappe.session.user
	me = _me()
	roles = sorted(roles_of(user))
	full_name = frappe.db.get_value("User", user, "full_name") or user
	hrms = hrms_available()
	out: dict[str, Any] = {
		"ok": True,
		"user": user,
		"full_name": full_name,
		"linked": bool(me),
		"employee": me["employee"] if me else None,
		"employee_name": me["employee_name"] if me else None,
		"branch": (me["branch"] or None) if me else None,
		"roles": roles,
		"is_approver": is_approver(user),
		"is_line_manager": is_line_manager(user),
		"server_time": str(now_datetime()),
		"features": {
			"checkin": bool(me) and hrms,
			"schedule": bool(me) and hrms,
			"tasks": bool(me),
			"checklists": bool(me),
			"advances": bool(me) and hrms,
			"day_off": bool(me) and day_off_ready(),
		},
	}
	if not me:
		out["code"] = "NO_EMPLOYEE"
		out["message"] = "Your account is not linked to an active employee."
	return out


# ── Schedule ─────────────────────────────────────────────────────────────────


def _time_text(value: Any) -> str | None:
	text = roster_service._time_text(value)
	return text or None


def schedule_days(employee: str, start: date_cls, end: date_cls) -> list[dict[str, Any]]:
	"""The single-employee slice of ``roster.get_month`` for ``start..end``."""
	catalog = {r["shift_type"]: r for r in roster_service.shift_catalog()}

	assignments = frappe.get_all(
		"Shift Assignment",
		filters={
			"employee": employee,
			"docstatus": 1,
			"status": ("in", roster_service.READABLE_ASSIGNMENT_STATUSES),
			"start_date": ("<=", end),
		},
		or_filters=[["end_date", ">=", start], ["end_date", "is", "not set"]],
		fields=["name", "shift_type", "shift_location", "start_date", "end_date"],
		order_by="start_date asc, creation asc",
	)
	day_offs = frappe.get_all(
		roster_service.DAY_OFF_DOCTYPE,
		filters={"employee": employee, "off_date": ("between", [start, end])},
		fields=["off_date", "off_type", "shift_location", "notes"],
	)
	holidays = roster_service._holidays_by_employee([employee], start, end).get(employee, set())

	cells: dict[str, dict[str, Any]] = {}
	for row in assignments:  # later start dates overwrite earlier ones
		first = max(getdate(row["start_date"]), start)
		last = min(getdate(row["end_date"]), end) if row.get("end_date") else end
		day = first
		while day <= last:
			cells[str(day)] = row
			day = add_days(day, 1)
	off_index = {str(getdate(r["off_date"])): r for r in day_offs}

	days: list[dict[str, Any]] = []
	day = start
	while day <= end:
		key = str(day)
		off = off_index.get(key)
		cell = cells.get(key)
		item: dict[str, Any] = {
			"date": key,
			"kind": "none",
			"shift_type": None,
			"start": None,
			"end": None,
			"branch": None,
			"location_name": None,
			"day_off_kind": None,
		}
		if off:
			item["kind"] = "day_off"
			item["day_off_kind"] = off.get("off_type")
			item["branch"] = off.get("shift_location") or None
			item["location_name"] = off.get("shift_location") or None
			if off.get("notes"):
				item["notes"] = off["notes"]
		elif cell:
			shift = catalog.get(cell["shift_type"]) or {}
			item["kind"] = "shift"
			item["shift_type"] = cell["shift_type"]
			# "HH:mm" like get_checkin_state; midnight (timedelta(0)) is a real end time.
			item["start"] = attendance_service._hhmm(shift.get("start_time"))
			item["end"] = attendance_service._hhmm(shift.get("end_time"))
			item["branch"] = cell.get("shift_location") or None
			item["location_name"] = cell.get("shift_location") or None
		elif key in holidays:
			item["kind"] = "holiday"
		days.append(item)
		day = add_days(day, 1)
	return days


def get_my_schedule(from_date: Any, to_date: Any) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	start, end = _parse_date(from_date), _parse_date(to_date)
	if not start or not end:
		return refuse("BAD_DATE", "from_date and to_date must be valid dates (YYYY-MM-DD).")
	if end < start:
		return refuse("BAD_RANGE", "to_date cannot be before from_date.")
	if (end - start).days + 1 > SCHEDULE_MAX_DAYS:
		return refuse("RANGE_TOO_LARGE", f"Ask for at most {SCHEDULE_MAX_DAYS} days at a time.")
	if not roster_service.hrms_available():
		return {"ok": True, "days": []}
	return {"ok": True, "days": schedule_days(me["employee"], start, end)}


# ── Tasks (assignee side) ────────────────────────────────────────────────────


def _tasks_api():
	from jarz_pos.api import tasks as tasks_api

	return tasks_api


def _staff_transitions(doc: Any, viewer: tb.Viewer) -> list[str]:
	"""Moves the Staff app offers: assignee only, and never Done."""
	if not tb.is_assignee(doc, viewer):
		return []
	# A target that needs a reason (a typed note) is not offered: the app has no
	# reason prompt, so offering it would only lead to a refusal.
	needs_reason = set(tb.needs_reason_for(doc, viewer))
	return [s for s in tb.allowed_transitions(doc, viewer) if s in STAFF_TARGETS and s not in needs_reason]


def _staff_task_payload(doc: Any, viewer: tb.Viewer) -> dict[str, Any]:
	payload = _tasks_api()._task_payload(doc, viewer)
	transitions = _staff_transitions(doc, viewer)
	payload["my_transitions"] = transitions
	payload["permissions"]["allowed_transitions"] = transitions
	payload["permissions"]["needs_reason_for"] = []
	return payload


def _load_my_task(name: Any, viewer: tb.Viewer, *, lock: bool = False):
	"""The task, or ``(None, refusal)``. Not visible reads as not found."""
	task_name = str(name or "").strip()
	if not task_name:
		return None, refuse("NAME_REQUIRED", "Task is required.")
	if not frappe.db.exists(tb.TASK_DOCTYPE, task_name):
		return None, refuse("NOT_FOUND", "Task not found.")
	try:
		doc = _tasks_api()._load_task(task_name, viewer, lock=lock)
	except frappe.PermissionError:
		return None, refuse("NOT_FOUND", "Task not found.")
	return doc, None


def get_my_tasks(status: Any = None) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	user = frappe.session.user
	wanted = str(status or "").strip()
	if wanted and wanted not in tb.STATUSES:
		return refuse("BAD_STATUS", f"Unknown status: {wanted}")

	tasks_api = _tasks_api()
	conditions = [
		"IFNULL(t.archived, 0) = 0",
		"(t.assigned_to = %(user)s OR EXISTS (SELECT 1 FROM `tabJarz Task Subtask` s"
		" WHERE s.parent = t.name AND s.parenttype = 'Jarz Task' AND s.assigned_to = %(user)s))",
	]
	params: dict[str, Any] = {"user": user}
	if wanted:
		conditions.append("t.status = %(status)s")
		params["status"] = wanted
	else:
		# Finished cards stay visible for two weeks, then drop off the list.
		conditions.append("(t.status != 'Done' OR IFNULL(t.completed_on, t.modified) >= %(since)s)")
		params["since"] = add_days(nowdate(), -14)
	rows = frappe.db.sql(
		f"""
        SELECT t.name, t.title, t.status, t.priority, t.assigned_to, t.created_by, t.due_date,
               t.branch, t.archived, t.modified, t.submitted_on, t.completed_on
        FROM `tabJarz Task` t
        WHERE {" AND ".join(conditions)}
        ORDER BY t.modified DESC
        LIMIT 500
        """,
		params,
		as_dict=True,
	)
	names = [r.name for r in rows]
	agg = tasks_api._aggregates(names)
	people = {u for r in rows for u in (r.assigned_to, r.created_by) if u}
	user_names = tasks_api._names(people)
	viewer = tb.get_viewer(user)
	today = getdate(nowdate())
	cards: list[dict[str, Any]] = []
	for row in rows:
		card = tasks_api._card(row, agg.get(row.name, {}), user_names, today)
		card["mine_via"] = "task" if row.assigned_to == user else "subtask"
		card["allowed_transitions"] = _staff_transitions(row, viewer)
		cards.append(card)
	cards = tb.sort_cards(cards)
	counts = {s: 0 for s in tb.STATUSES}
	for c in cards:
		counts[c["status"]] = counts.get(c["status"], 0) + 1
	return {"ok": True, "tasks": cards, "counts": counts}


def get_my_task(name: Any) -> dict[str, Any]:
	if not _me():
		return _no_employee()
	viewer = tb.get_viewer(frappe.session.user)
	doc, refusal = _load_my_task(name, viewer)
	if refusal:
		return refusal
	payload = _staff_task_payload(doc, viewer)
	payload["ok"] = True
	return payload


def set_my_task_status(name: Any, status: Any) -> dict[str, Any]:
	if not _me():
		return _no_employee()
	viewer = tb.get_viewer(frappe.session.user)
	doc, refusal = _load_my_task(name, viewer, lock=True)
	if refusal:
		return refusal
	target = str(status or "").strip()
	if target not in STAFF_TARGETS:
		return refuse(
			"TRANSITION_NOT_ALLOWED", "You can move a task to To Do, In Progress or In Review only."
		)
	if not tb.is_assignee(doc, viewer):
		return refuse("TRANSITION_NOT_ALLOWED", "Only the person the task is assigned to can move it.")
	error = tb.transition_error(doc, viewer, target, None)
	if error:
		kind, message = error
		if message == tb.MSG_OPEN_SUBTASKS:
			return refuse("OPEN_SUBTASKS", message)
		return refuse("TRANSITION_NOT_ALLOWED" if kind == "permission" else "TASK_RULE", message)

	tasks_api = _tasks_api()
	previous = doc.status or tb.STATUS_TODO
	doc.update(tb.transition_updates(doc, target, viewer.user, now_datetime()))
	doc.save(ignore_permissions=True)
	tasks_api._history(doc.name, tb.EV_STATUS, f"{previous} → {target}", viewer.user)
	event = tb.transition_event(previous, target)
	if event:
		tasks_api._notify(doc, event, viewer.user, {"reason": ""})
	payload = _staff_task_payload(doc, viewer)
	payload["ok"] = True
	return payload


def add_my_task_entry(name: Any, text: Any) -> dict[str, Any]:
	if not _me():
		return _no_employee()
	viewer = tb.get_viewer(frappe.session.user)
	doc, refusal = _load_my_task(name, viewer, lock=True)
	if refusal:
		return refusal
	body = str(text or "").strip()
	if not body:
		return refuse("TEXT_REQUIRED", "Write something first.")
	if tb.can_log(doc, viewer):
		kind = tb.KIND_LOG
	elif tb.can_comment(doc, viewer):
		kind = tb.KIND_COMMENT
	else:
		return refuse("TASK_LOCKED", tb.lock_reason(doc) or "You cannot write on this task.")
	entry = frappe.get_doc(
		{
			"doctype": tb.ENTRY_DOCTYPE,
			"task": doc.name,
			"kind": kind,
			"content": body[:5000],
			"author": viewer.user,
		}
	).insert(ignore_permissions=True)
	payload = _staff_task_payload(doc, viewer)
	payload["ok"] = True
	payload["entry"] = entry.name
	return payload


# ── Advances ─────────────────────────────────────────────────────────────────


def _advances_api():
	from jarz_pos.api import employee_advances as ea

	return ea


def _advance_status(row: Any) -> str:
	docstatus = cint(row.get("docstatus"))
	if docstatus == 0:
		return "Pending"
	if docstatus == 2:
		return "Cancelled"
	return "Paid"


def _advance_rows(filters: dict[str, Any], limit: int = LIST_LIMIT) -> list[Any]:
	fields = [
		"name",
		"employee",
		"employee_name",
		"posting_date",
		"advance_amount",
		"paid_amount",
		"claimed_amount",
		"return_amount",
		"purpose",
		"docstatus",
		"creation",
		"owner",
	]
	for extra in (F_PAYING_ACCOUNT, F_REQUESTED_BY, F_SALARY_MONTH, F_APPROVED_ON):
		if advance_has_field(extra):
			fields.append(extra)
	return frappe.get_all(
		ADVANCE_DOCTYPE,
		filters=filters,
		fields=fields,
		order_by="creation desc",
		limit_page_length=limit,
	)


def _advance_shape(
	row: Any, info: dict[str, Any] | None = None, names: dict[str, str] | None = None
) -> dict[str, Any]:
	info = info or {}
	status = _advance_status(row)
	requester = row.get(F_REQUESTED_BY) or row.get("owner")
	employee_user = info.get("user_id")
	approved_on = row.get(F_APPROVED_ON)
	return {
		"doctype": ADVANCE_DOCTYPE,
		"name": row["name"],
		"kind": "advance",
		"status": status,
		"employee": row["employee"],
		"employee_name": row.get("employee_name") or info.get("employee_name") or row["employee"],
		"branch": info.get("branch") or None,
		"amount": flt(row.get("advance_amount"), 2),
		"reason": row.get("purpose") or "",
		"salary_month": row.get(F_SALARY_MONTH) or None,
		"posting_date": _s(row.get("posting_date")),
		"paid_on": _s(approved_on or row.get("posting_date")) if status == "Paid" else None,
		"outstanding": flt(open_advance_balance(dict(row)), 2) if status == "Paid" else 0.0,
		"needs_paying_account": status == "Pending" and not row.get(F_PAYING_ACCOUNT),
		"filed_by_employee": bool(employee_user and requester == employee_user),
		"requested_by_name": (names or {}).get(requester) or requester,
		"from_date": None,
		"to_date": None,
		"day_off_kind": None,
		"decision_note": None,
		"decided_by_name": None,
		"decided_on": None,
		"creation": _s(row.get("creation")),
		"can_cancel": status == "Pending" and bool(employee_user and requester == employee_user),
	}


def request_advance(amount: Any, reason: Any, salary_month: Any = None) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	if not hrms_available():
		return refuse("UNAVAILABLE", "Advances are not available right now.")
	value = flt(amount, 2)
	if value <= 0:
		return refuse("BAD_AMOUNT", "Amount must be greater than zero.")
	text = str(reason or "").strip()
	if not text:
		return refuse("REASON_REQUIRED", "Tell your manager why you need the advance.")
	if frappe.db.exists(ADVANCE_DOCTYPE, {"employee": me["employee"], "docstatus": 0}):
		return refuse("ALREADY_PENDING", "You already have an advance request waiting for an answer.")

	ea = _advances_api()
	month = str(salary_month or "").strip() or None
	if month:
		try:
			ea._resolve_salary_month(month, nowdate())
		except frappe.ValidationError as exc:
			return refuse("INVALID_SALARY_MONTH", _msg(exc))

	frappe.db.savepoint("staff_request_advance")
	snap = spc.mark()
	try:
		result = ea.create_advance_draft(
			{
				"employee": me["employee"],
				"amount": value,
				"purpose": text,
				"salary_month": month,
			},
			require_paying_account=False,
			requested_by=frappe.session.user,
		)
	except frappe.ValidationError as exc:
		spc.rollback_to("staff_request_advance", snap)
		return refuse("INVALID", _msg(exc))

	advance = result["advance"]
	_push(
		_approver_users(exclude=frappe.session.user),
		(
			"طلب سلفة جديد",
			f"{me['employee_name']} طلب سلفة {value:g} جنيه",
		),
		("New advance request", f"{me['employee_name']} asked for an advance of {value:g}"),
		kind="advance_request",
		route="/approvals",
		apps=("staff", "pos", ""),
		extra={"ref_doctype": ADVANCE_DOCTYPE, "ref_name": advance["name"]},
	)
	return {
		"ok": True,
		"request": {
			"doctype": ADVANCE_DOCTYPE,
			"name": advance["name"],
			"kind": "advance",
			"status": "Pending",
			"amount": advance["amount"],
			"reason": advance["purpose"],
			"salary_month": advance.get("salary_month"),
			"posting_date": advance.get("posting_date"),
		},
	}


def get_my_advances() -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	rows = _advance_rows({"employee": me["employee"], "docstatus": ["in", [0, 1]]})
	info = _employee_info([me["employee"]])
	names = _user_names([r.get(F_REQUESTED_BY) or r.get("owner") for r in rows])
	shaped = [_advance_shape(r, info.get(me["employee"]), names) for r in rows]
	total = sum(a["outstanding"] for a in shaped)
	return {"ok": True, "advances": shaped, "total_outstanding": flt(total, 2)}


def _cancel_advance(name: str, me: dict[str, Any]) -> dict[str, Any]:
	row = frappe.db.get_value(
		ADVANCE_DOCTYPE,
		name,
		["name", "employee", "docstatus", "owner"]
		+ ([F_REQUESTED_BY] if advance_has_field(F_REQUESTED_BY) else []),
		as_dict=True,
	)
	if not row or row.employee != me["employee"]:
		return refuse("NOT_FOUND", "Request not found.")
	if cint(row.docstatus) != 0:
		return refuse("NOT_PENDING", "This request has already been answered.")
	requester = row.get(F_REQUESTED_BY) or row.get("owner")
	if requester != frappe.session.user:
		return refuse("NOT_OWN_REQUEST", "This request was filed by your manager, ask them to cancel it.")
	frappe.delete_doc(ADVANCE_DOCTYPE, name, ignore_permissions=True)
	return {"ok": True, "name": name, "status": "Cancelled"}


def cancel_my_advance_request(name: Any) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	return _cancel_advance(str(name or "").strip(), me)


# ── Day-off requests ─────────────────────────────────────────────────────────


def _day_off_shape(
	row: Any, info: dict[str, Any] | None = None, names: dict[str, str] | None = None
) -> dict[str, Any]:
	info = info or {}
	status = row.get("status") or "Pending"
	return {
		"doctype": DAY_OFF_REQUEST,
		"name": row["name"],
		"kind": "day_off",
		"status": status,
		"employee": row["employee"],
		"employee_name": row.get("employee_name") or info.get("employee_name") or row["employee"],
		"branch": info.get("branch") or None,
		"amount": None,
		"reason": row.get("reason") or "",
		"salary_month": None,
		"posting_date": None,
		"paid_on": None,
		"outstanding": 0.0,
		"needs_paying_account": False,
		"filed_by_employee": True,
		"from_date": _s(row.get("from_date")),
		"to_date": _s(row.get("to_date")),
		"day_off_kind": row.get("kind"),
		"decision_note": row.get("decision_note") or None,
		"decided_by_name": (names or {}).get(row.get("decided_by")) if row.get("decided_by") else None,
		"decided_on": _s(row.get("decided_on")),
		"creation": _s(row.get("creation")),
		"can_cancel": status == "Pending",
	}


_DAY_OFF_FIELDS = [
	"name",
	"employee",
	"employee_name",
	"status",
	"from_date",
	"to_date",
	"kind",
	"reason",
	"decided_by",
	"decided_on",
	"decision_note",
	"creation",
]


def request_day_off(
	from_date: Any, to_date: Any, kind: Any = "Vacation", reason: Any = None
) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	if not day_off_ready():
		return _day_off_not_ready()
	start, end = _parse_date(from_date), _parse_date(to_date)
	if not start or not end:
		return refuse("BAD_DATE", "from_date and to_date must be valid dates (YYYY-MM-DD).")
	if end < start:
		return refuse("BAD_RANGE", "The last day cannot be before the first day.")
	if start < getdate(nowdate()):
		return refuse("PAST_DATE", "You cannot ask for a day that has already passed.")
	if (end - start).days + 1 > DAY_OFF_MAX_DAYS:
		return refuse("RANGE_TOO_LARGE", f"Ask for at most {DAY_OFF_MAX_DAYS} days in one request.")
	off_kind = str(kind or "Vacation").strip().capitalize()
	if off_kind not in DAY_OFF_KINDS:
		return refuse("BAD_KIND", "Kind must be Vacation, Sick, Unpaid or Other.")

	# Serialise this employee's requests: two taps at once would otherwise both
	# pass the overlap check below and both insert.
	frappe.db.sql("SELECT name FROM `tabEmployee` WHERE name = %s FOR UPDATE", (me["employee"],))
	clash = frappe.db.sql(
		"""
        SELECT name FROM `tabJarz Day Off Request`
        WHERE employee = %s AND status IN ('Pending', 'Approved')
          AND from_date <= %s AND to_date >= %s
        LIMIT 1
        """,
		(me["employee"], end, start),
	)
	if clash:
		return refuse("OVERLAP", "You already have a request for some of these days.", conflict=clash[0][0])

	doc = frappe.get_doc(
		{
			"doctype": DAY_OFF_REQUEST,
			"employee": me["employee"],
			"from_date": start,
			"to_date": end,
			"kind": off_kind,
			"reason": str(reason or "").strip() or None,
			"status": "Pending",
		}
	).insert(ignore_permissions=True)

	span = f"{start} → {end}" if start != end else str(start)
	_push(
		_approver_users(exclude=frappe.session.user),
		("طلب إجازة جديد", f"{me['employee_name']} طلب إجازة {span}"),
		("New day-off request", f"{me['employee_name']} asked for {span} off"),
		kind="day_off_request",
		route="/approvals",
		apps=("staff", "pos", ""),
		extra={"ref_doctype": DAY_OFF_REQUEST, "ref_name": doc.name},
	)
	row = frappe.db.get_value(DAY_OFF_REQUEST, doc.name, _DAY_OFF_FIELDS, as_dict=True)
	return {"ok": True, "request": _day_off_shape(row, {"branch": me["branch"]})}


def _cancel_day_off(name: str, me: dict[str, Any]) -> dict[str, Any]:
	if not day_off_ready():
		return _day_off_not_ready()
	if not frappe.db.exists(DAY_OFF_REQUEST, name):
		return refuse("NOT_FOUND", "Request not found.")
	frappe.db.sql("SELECT name FROM `tabJarz Day Off Request` WHERE name = %s FOR UPDATE", (name,))
	row = frappe.db.get_value(DAY_OFF_REQUEST, name, ["employee", "status"], as_dict=True)
	if not row or row.employee != me["employee"]:
		return refuse("NOT_FOUND", "Request not found.")
	if row.status != "Pending":
		return refuse("NOT_PENDING", "This request has already been answered.")
	frappe.db.set_value(DAY_OFF_REQUEST, name, "status", "Cancelled")
	return {"ok": True, "name": name, "status": "Cancelled"}


def cancel_request(doctype: Any, name: Any) -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	kind = str(doctype or "").strip()
	ref = str(name or "").strip()
	if not ref:
		return refuse("NAME_REQUIRED", "Request is required.")
	if kind == ADVANCE_DOCTYPE:
		return _cancel_advance(ref, me)
	if kind == DAY_OFF_REQUEST:
		return _cancel_day_off(ref, me)
	return refuse("BAD_DOCTYPE", "Unknown request type.")


def get_my_requests() -> dict[str, Any]:
	me = _me()
	if not me:
		return _no_employee()
	info = _employee_info([me["employee"]]).get(me["employee"])
	adv_rows = _advance_rows({"employee": me["employee"], "docstatus": ["in", [0, 1]]})
	off_rows = (
		frappe.get_all(
			DAY_OFF_REQUEST,
			filters={"employee": me["employee"]},
			fields=_DAY_OFF_FIELDS,
			order_by="creation desc",
			limit_page_length=LIST_LIMIT,
		)
		if day_off_ready()
		else []
	)
	names = _user_names(
		[r.get(F_REQUESTED_BY) or r.get("owner") for r in adv_rows] + [r.get("decided_by") for r in off_rows]
	)
	items = [_advance_shape(r, info, names) for r in adv_rows] + [
		_day_off_shape(r, info, names) for r in off_rows
	]
	items.sort(key=lambda i: i.get("creation") or "", reverse=True)
	return {"ok": True, "requests": items}


# ── Approvals ────────────────────────────────────────────────────────────────


def get_pending_requests() -> dict[str, Any]:
	if not is_approver():
		return _not_approver()
	adv_rows = _advance_rows({"docstatus": 0}, limit=200) if hrms_available() else []
	off_rows = (
		frappe.get_all(
			DAY_OFF_REQUEST,
			filters={"status": "Pending"},
			fields=_DAY_OFF_FIELDS,
			order_by="creation asc",
			limit_page_length=200,
		)
		if day_off_ready()
		else []
	)
	info = _employee_info([r["employee"] for r in adv_rows] + [r["employee"] for r in off_rows])
	names = _user_names([r.get(F_REQUESTED_BY) or r.get("owner") for r in adv_rows])
	items = [_advance_shape(r, info.get(r["employee"]), names) for r in adv_rows] + [
		_day_off_shape(r, info.get(r["employee"]), names) for r in off_rows
	]
	items.sort(key=lambda i: i.get("creation") or "")
	return {"ok": True, "requests": items, "count": len(items)}


def get_paying_accounts() -> dict[str, Any]:
	if not is_approver():
		return _not_approver()
	if not hrms_available():
		return {"ok": True, "accounts": []}
	ea = _advances_api()
	company = ea._default_company()
	return {"ok": True, "accounts": ea._payment_sources(company, True)}


def _decide_day_off(name: str, approve: bool, note: str | None) -> dict[str, Any]:
	if not day_off_ready():
		return _day_off_not_ready()
	if not frappe.db.exists(DAY_OFF_REQUEST, name):
		return refuse("NOT_FOUND", "Request not found.")
	frappe.db.sql("SELECT name FROM `tabJarz Day Off Request` WHERE name = %s FOR UPDATE", (name,))
	doc = frappe.get_doc(DAY_OFF_REQUEST, name, for_update=True)
	if doc.status != "Pending":
		return refuse("NOT_PENDING", f"This request is already {doc.status}.")
	employee_user = _user_of_employee(doc.employee)
	if employee_user and employee_user == frappe.session.user and frappe.session.user != "Administrator":
		return refuse("SELF_APPROVAL", "You cannot decide your own request.")

	marked: list[str] = []
	already_off: list[str] = []
	skipped_past: list[str] = []
	if approve:
		today = getdate(nowdate())
		frappe.db.savepoint("staff_decide_day_off")
		snap = spc.mark()
		try:
			day = getdate(doc.from_date)
			last = getdate(doc.to_date)
			while day <= last:
				key = str(day)
				if day < today:
					skipped_past.append(key)
				elif frappe.db.exists(
					roster_service.DAY_OFF_DOCTYPE, {"employee": doc.employee, "off_date": day}
				):
					already_off.append(key)
				else:
					roster_service.set_day_off(
						employee=doc.employee,
						off_date=day,
						off_type=doc.kind or "Vacation",
						notes=doc.reason or None,
					)
					marked.append(key)
				day = add_days(day, 1)
		except (frappe.ValidationError, frappe.DoesNotExistError, frappe.PermissionError) as exc:
			spc.rollback_to("staff_decide_day_off", snap)
			return refuse("ROSTER_REFUSED", _msg(exc))
		if not marked and not already_off:
			spc.rollback_to("staff_decide_day_off", snap)
			return refuse("EXPIRED", "All the requested days have already passed.")

	doc.status = "Approved" if approve else "Rejected"
	doc.decided_by = frappe.session.user
	doc.decided_on = now_datetime()
	doc.decision_note = (note or "").strip() or None
	doc.save(ignore_permissions=True)

	if employee_user:
		span = (
			f"{doc.from_date} → {doc.to_date}"
			if str(doc.from_date) != str(doc.to_date)
			else str(doc.from_date)
		)
		tail_ar = f"\n{doc.decision_note}" if doc.decision_note else ""
		if approve:
			_push(
				[employee_user],
				("تمت الموافقة على إجازتك", f"إجازتك {span} اتوافق عليها{tail_ar}"),
				("Day off approved", f"Your day off {span} was approved.{tail_ar}"),
				kind="day_off_approved",
				route="/requests",
				extra={"ref_doctype": DAY_OFF_REQUEST, "ref_name": doc.name},
			)
		else:
			_push(
				[employee_user],
				("تم رفض طلب الإجازة", f"طلب إجازتك {span} اترفض{tail_ar}"),
				("Day off declined", f"Your day-off request {span} was declined.{tail_ar}"),
				kind="day_off_rejected",
				route="/requests",
				extra={"ref_doctype": DAY_OFF_REQUEST, "ref_name": doc.name},
			)

	names = _user_names([doc.decided_by])
	row = frappe.db.get_value(DAY_OFF_REQUEST, doc.name, _DAY_OFF_FIELDS, as_dict=True)
	info = _employee_info([doc.employee]).get(doc.employee)
	return {
		"ok": True,
		"request": _day_off_shape(row, info, names),
		"days_marked": marked,
		"already_off": already_off,
		"skipped_past": skipped_past,
	}


def _decide_advance(name: str, approve: bool, note: str | None, paying_account: str | None) -> dict[str, Any]:
	if not hrms_available():
		return refuse("UNAVAILABLE", "Advances are not available right now.")
	fields = ["name", "employee", "docstatus", "advance_amount"]
	if advance_has_field(F_PAYING_ACCOUNT):
		fields.append(F_PAYING_ACCOUNT)
	row = frappe.db.get_value(ADVANCE_DOCTYPE, name, fields, as_dict=True)
	if not row:
		return refuse("NOT_FOUND", "Request not found.")
	if cint(row.docstatus) != 0:
		return refuse("NOT_PENDING", "This request has already been answered.")
	employee_user = _user_of_employee(row.employee)
	if employee_user and employee_user == frappe.session.user and frappe.session.user != "Administrator":
		return refuse("SELF_APPROVAL", "You cannot decide your own request.")

	ea = _advances_api()
	amount = flt(row.advance_amount, 2)
	chosen = str(paying_account or "").strip()
	reason = (note or "").strip()
	frappe.db.savepoint("staff_decide_advance")
	snap = spc.mark()
	try:
		if approve:
			if not chosen and not row.get(F_PAYING_ACCOUNT):
				return refuse("PAYING_ACCOUNT_REQUIRED", "Choose the account the advance is paid from.")
			result = ea.approve_employee_advance(name, chosen or None)
			shaped = ea._serialize_one(frappe.get_doc(ADVANCE_DOCTYPE, name).as_dict())
		else:
			result = ea.reject_employee_advance(name, reason or "Declined")
			shaped = None
	except (frappe.ValidationError, frappe.PermissionError) as exc:
		# approve = submit + Payment Entry in one go: a half-done approval
		# must not survive, so undo everything since the savepoint.
		spc.rollback_to("staff_decide_advance", snap)
		return refuse("ADVANCE_REFUSED", _msg(exc))

	if employee_user:
		tail_ar = f"\n{reason}" if reason else ""
		tail_en = f"\n{reason}" if reason else ""
		if approve:
			_push(
				[employee_user],
				("تمت الموافقة على السلفة", f"سلفتك {amount:g} جنيه اتوافق عليها{tail_ar}"),
				("Advance approved", f"Your advance of {amount:g} was approved.{tail_en}"),
				kind="advance_approved",
				route="/requests",
				extra={"ref_doctype": ADVANCE_DOCTYPE, "ref_name": name},
			)
		else:
			_push(
				[employee_user],
				("تم رفض طلب السلفة", f"طلب سلفتك {amount:g} جنيه اترفض{tail_ar}"),
				("Advance declined", f"Your advance request of {amount:g} was declined.{tail_en}"),
				kind="advance_rejected",
				route="/requests",
				extra={"ref_doctype": ADVANCE_DOCTYPE, "ref_name": name},
			)

	out: dict[str, Any] = {"ok": True, "name": name, "status": "Paid" if approve else "Rejected"}
	if approve:
		out["payment_entry"] = result.get("payment_entry")
		out["advance"] = shaped
	else:
		out["reason"] = reason or "Declined"
	return out


def decide_request(
	doctype: Any, name: Any, approve: Any, note: Any = None, paying_account: Any = None
) -> dict[str, Any]:
	if not is_approver():
		return _not_approver()
	kind = str(doctype or "").strip()
	ref = str(name or "").strip()
	if not ref:
		return refuse("NAME_REQUIRED", "Request is required.")
	decision = _flag(approve)
	text = str(note or "").strip() or None
	if kind == DAY_OFF_REQUEST:
		return _decide_day_off(ref, decision, text)
	if kind == ADVANCE_DOCTYPE:
		return _decide_advance(ref, decision, text, str(paying_account or "").strip() or None)
	return refuse("BAD_DOCTYPE", "Unknown request type.")
