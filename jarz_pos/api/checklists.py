"""Recurring checklists API (feature ``checklists``).

Wire contract: ``.scratch/task_board/CHECKLIST_CONTRACT.md`` section 4. The
Flutter client is built against it, so names and response shapes are frozen.

Staff (cashiers, factory) tick Items; line managers and managers write the
templates and read the compliance screen. Every rule is in
``jarz_pos.services.checklists`` and only *called* from here. The DocTypes'
only DocPerm is System Manager, so every read uses ``frappe.get_all`` (which
ignores permissions) and every write ``ignore_permissions=True``, after the
service rules said yes.

Concurrency: ``complete_item`` / ``undo_item`` lock the Item row first and then
re-read it WITH a locking read, so two people ticking one checkpoint at once get
one winner and "Already done by <name>" for the other.

Pushes (an out-of-range reading) are queued after commit through
``api.notifications.enqueue_checklist_notification`` and never raise.
"""

from __future__ import annotations

import datetime
import json
import mimetypes
import os
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from jarz_pos.services import checklists as cl
from jarz_pos.services import task_board as tb

ITEM_FIELDS = [
	"name",
	"template",
	"title",
	"instructions",
	"frequency",
	"location",
	"assigned_user",
	"period_start",
	"period_end",
	"due_at",
	"closes_at",
	"status",
	"response_type",
	"reading_unit",
	"reading_min",
	"has_reading_min",
	"reading_max",
	"has_reading_max",
	"photo_required",
	"value",
	"out_of_range",
	"note",
	"photo",
	"done_by",
	"done_by_name",
	"done_at",
	"late",
]

PHOTO_URL = "/api/method/jarz_pos.api.checklists.get_item_photo?name="
NOTE_MAX = 500
UNIT_MAX = 20


# ── Small helpers ────────────────────────────────────────────────────────────


def _throw_invalid(message: str) -> None:
	frappe.throw(message, frappe.ValidationError)


def _throw_denied(message: str) -> None:
	frappe.throw(message, frappe.PermissionError)


def _user() -> str:
	user = frappe.session.user
	if not user or user == "Guest":
		_throw_denied(_("Sign in to use checklists."))
	return user


def _s(value: Any) -> str | None:
	if value in (None, ""):
		return None
	if isinstance(value, (datetime.datetime, datetime.date)):
		return value.isoformat(sep=" ") if isinstance(value, datetime.datetime) else value.isoformat()
	return str(value)


def _clean_text(value: Any, limit: int | None = None) -> str:
	raw = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
	text = "\n".join(line.rstrip() for line in raw.split("\n")).strip()
	return text[:limit] if limit else text


def _parse_obj(value: Any) -> dict[str, Any]:
	if isinstance(value, dict):
		return dict(value)
	if isinstance(value, str) and value.strip():
		try:
			parsed = json.loads(value)
		except ValueError:
			_throw_invalid(_("The checkpoint could not be read"))
		if isinstance(parsed, dict):
			return parsed
	_throw_invalid(_("The checkpoint could not be read"))
	return {}


def _parse_date(value: Any, label: str) -> datetime.date | None:
	if value in (None, ""):
		return None
	parsed = cl.as_date(value)
	if not parsed:
		_throw_invalid(_("{0} is not a valid date").format(label))
	return parsed


class _Scope:
	"""Everything the rules need to know about the caller, resolved once per request."""

	def __init__(self, user: str, now: datetime.datetime):
		self.user = user
		self.now = now
		self.today = cl.business_date(now)
		self.is_manager = cl.is_manager(user)
		self._mine: list[str] | None = None
		self._manage: set[str] | None = None
		self._allowed: set[str] | None = None

	@property
	def mine(self) -> list[str]:
		if self._mine is None:
			self._mine = cl.my_locations(self.user, self.today)
		return self._mine

	@property
	def manage(self) -> set[str]:
		if self._manage is None:
			self._manage = set(cl.manage_locations(self.user))
		return self._manage

	@property
	def allowed(self) -> set[str]:
		if self._allowed is None:
			self._allowed = set(self.mine) | set(cl.member_locations(self.user)) | self.manage
		return self._allowed

	@property
	def manage_user_ids(self) -> set[str]:
		return cl.manage_user_ids(self.user)

	def can_manage_target(self, row: Any) -> bool:
		"""May this caller act on someone else's Item (undo, see in compliance)?"""
		if self.is_manager:
			return True
		location, person = row.get("location"), row.get("assigned_user")
		if location:
			return location in self.manage
		return bool(person) and person in self.manage_user_ids

	def can_see(self, row: Any) -> bool:
		location = row.get("location")
		if row.get("assigned_user") == self.user or row.get("done_by") == self.user:
			return True
		if location and location in self.allowed:
			return True
		return self.can_manage_target(row)

	def can_tick(self, row: Any) -> bool:
		person, location = row.get("assigned_user"), row.get("location")
		if person:
			return person == self.user or self.can_manage_target(row)
		return bool(location) and location in self.allowed


def _item_payload(row: Any, scope: _Scope) -> dict[str, Any]:
	status = row.get("status")
	closed = cl.is_closed(row, scope.now)
	pending_open = status == cl.ST_PENDING and not closed
	location = row.get("location") or None
	has_photo = bool(row.get("photo"))
	return {
		"name": row["name"],
		"template": row.get("template"),
		"title": row.get("title") or "",
		"instructions": row.get("instructions") or "",
		"frequency": row.get("frequency"),
		"location": location,
		"location_label": cl.location_label(location) if location else "",
		"assigned_user": row.get("assigned_user") or None,
		"period_start": _s(row.get("period_start")),
		"period_end": _s(row.get("period_end")),
		"due_at": _s(row.get("due_at")),
		"closes_at": _s(row.get("closes_at")),
		"status": status,
		"overdue": cl.is_overdue(row, scope.now),
		"response_type": row.get("response_type") or cl.RESP_CHECK,
		"reading_unit": row.get("reading_unit") or "",
		"reading_min": cl.bound(row.get("reading_min"), row.get("has_reading_min")),
		"reading_max": cl.bound(row.get("reading_max"), row.get("has_reading_max")),
		"photo_required": bool(cint(row.get("photo_required"))),
		"value": row.get("value")
		if status == cl.ST_DONE and row.get("response_type") == cl.RESP_READING
		else None,
		"out_of_range": bool(cint(row.get("out_of_range"))),
		"note": row.get("note") or "",
		"photo_url": (PHOTO_URL + row["name"]) if has_photo else None,
		"done_by": row.get("done_by") or None,
		"done_by_name": row.get("done_by_name") or None,
		"done_at": _s(row.get("done_at")),
		"late": bool(cint(row.get("late"))),
		"can_complete": pending_open and scope.can_tick(row),
		"can_undo": status == cl.ST_DONE
		and not closed
		and (row.get("done_by") == scope.user or scope.can_manage_target(row)),
	}


def _order_key(item: dict[str, Any]):
	"""Overdue pending, pending by due time, then done (newest last)."""
	if item["status"] == cl.ST_PENDING:
		return (0 if item["overdue"] else 1, item["due_at"] or "", item["name"])
	return (2, item["done_at"] or item["due_at"] or "", item["name"])


def _fetch_items(filters: dict[str, Any], limit: int = 0) -> list[Any]:
	return (
		frappe.get_all(
			cl.ITEM_DOCTYPE,
			filters=filters,
			fields=ITEM_FIELDS,
			order_by="due_at asc, name asc",
			limit_page_length=limit,
		)
		or []
	)


def _lock_item(name: str):
	"""The Item, read WITH a lock (a plain read would answer from the transaction snapshot)."""
	name = str(name or "").strip()
	if not name or not frappe.db.exists(cl.ITEM_DOCTYPE, name):
		frappe.throw(_("Checkpoint not found"), frappe.DoesNotExistError)
	frappe.db.sql("SELECT name FROM `tabJarz Checklist Item` WHERE name = %s FOR UPDATE", (name,))
	return frappe.get_doc(cl.ITEM_DOCTYPE, name, for_update=True)


def _safe_generate(scope: _Scope, location: str | None) -> None:
	"""Lazy generation for what this screen shows: the selected location and the caller's own items."""
	try:
		cl.generate_items(scope.today, scope.now, location=location or None, user=scope.user)
	except Exception:
		try:
			frappe.log_error(frappe.get_traceback(), "checklists: lazy generation failed")
		except Exception:
			pass


# ── Context & staff screen ───────────────────────────────────────────────────


@frappe.whitelist()
def get_checklist_context() -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	can_manage = cl.can_manage(user)
	return {
		"business_date": scope.today.isoformat(),
		"now": scope.now.isoformat(sep=" "),
		"can_manage": can_manage,
		"is_manager": scope.is_manager,
		"my_locations": [{"location": loc, "label": cl.location_label(loc)} for loc in scope.mine],
		"manage_locations": [
			{"location": loc, "label": cl.location_label(loc), "is_factory": cl.is_factory(loc)}
			for loc in sorted(scope.manage, key=lambda x: cl.location_label(x))
		]
		if can_manage
		else [],
		"manage_users": cl.manage_users(user) if can_manage else [],
	}


@frappe.whitelist(methods=["POST"])
def get_my_checklist(location: str | None = None) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())

	locations = list(scope.mine)
	if not locations and cl.can_manage(user):
		# A manager who works nowhere today can still look at a place.
		locations = sorted(scope.manage, key=lambda x: cl.location_label(x))
	selected = str(location or "").strip() or (locations[0] if locations else "")
	if selected:
		if selected not in scope.allowed:
			_throw_denied(_("You do not have access to this location."))
		if selected not in locations:
			locations.append(selected)

	_safe_generate(scope, selected)
	day = {"period_start": ["<=", scope.today], "period_end": [">=", scope.today]}
	items = [
		_item_payload(r, scope) for r in (_fetch_items({"location": selected, **day}) if selected else [])
	]
	person = [_item_payload(r, scope) for r in _fetch_items({"assigned_user": user, **day})]
	items.sort(key=_order_key)
	person.sort(key=_order_key)
	every = items + person
	return {
		"business_date": scope.today.isoformat(),
		"locations": [{"location": loc, "label": cl.location_label(loc)} for loc in locations],
		"location": selected or None,
		"items": items,
		"person_items": person,
		"counts": {
			"total": len(every),
			"done": sum(1 for i in every if i["status"] == cl.ST_DONE),
			"pending": sum(1 for i in every if i["status"] == cl.ST_PENDING),
			"overdue": sum(1 for i in every if i["overdue"]),
		},
	}


# ── Completing ───────────────────────────────────────────────────────────────


def _decode_photo(photo_data: Any, photo_filename: Any, item_name: str) -> tuple[bytes, str]:
	"""``(content, file_name)`` for a checkpoint photo, or throws. Images only."""
	from jarz_pos.api.tasks import _decode_file

	clean = os.path.basename(str(photo_filename or "").replace("\\", "/")).strip()
	ext = os.path.splitext(clean)[1].lower()
	if clean and tb.blocked_upload_extension(clean):
		_throw_invalid(_("Only photos can be attached to a checkpoint."))
	if ext and ext not in cl.PHOTO_EXTENSIONS:
		_throw_invalid(_("Only photos can be attached to a checkpoint."))
	content = _decode_file(photo_data)
	sniffed = cl.sniff_image_ext(content)
	if not sniffed:
		_throw_invalid(_("The photo could not be read. Take it again."))
	return content, f"{item_name}{sniffed}"


def _alert(event: str, row: Any, recipients: list[str], title: str, body: str) -> None:
	try:
		from jarz_pos.api.notifications import enqueue_checklist_notification

		enqueue_checklist_notification(
			event, row.get("location") or "", recipients, title, body, row.get("name")
		)
	except Exception:
		pass


@frappe.whitelist(methods=["POST"])
def complete_item(
	name: str,
	value: Any = None,
	note: str | None = None,
	photo_data: str | None = None,
	photo_filename: str | None = None,
) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	doc = _lock_item(name)
	if not scope.can_tick(doc):
		_throw_denied(_("You cannot complete this checkpoint."))

	has_photo = bool(str(photo_data or "").strip())
	error = cl.completion_error(doc, scope.now, value, has_photo)
	if error:
		_throw_invalid(_(error) if not error.startswith("Already done by") else error)

	content = file_name = None
	if has_photo:
		content, file_name = _decode_photo(photo_data, photo_filename, doc.name)

	reading = doc.response_type == cl.RESP_READING
	number = cl.as_number(value) if reading else None
	low = cl.bound(doc.reading_min, doc.has_reading_min)
	high = cl.bound(doc.reading_max, doc.has_reading_max)
	out_of_range = bool(reading and cl.is_out_of_range(number, low, high))

	if content is not None:
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_name,
				"is_private": 1,
				"content": content,
				"attached_to_doctype": cl.ITEM_DOCTYPE,
				"attached_to_name": doc.name,
				# Without the field, Frappe's attach_files_to_document copies the
				# Attach value into a second File row when the item is saved.
				"attached_to_field": "photo",
			}
		).insert(ignore_permissions=True)
		doc.photo = file_doc.file_url

	doc.status = cl.ST_DONE
	doc.value = number if number is not None else 0
	doc.out_of_range = 1 if out_of_range else 0
	doc.note = _clean_text(note, NOTE_MAX) or None
	doc.done_by = user
	doc.done_by_name = cl.user_full_name(user)
	doc.done_at = scope.now
	doc.late = 1 if cl.is_late(scope.now, doc.due_at) else 0
	doc.save(ignore_permissions=True)

	if out_of_range:
		label = (
			cl.location_label(doc.location) if doc.location else cl.user_full_name(doc.assigned_user or user)
		)
		title, body = cl.out_of_range_text(doc.title, label, number, doc.reading_unit, low, high)
		recipients = (
			cl.alert_recipients(doc.location, exclude=[user])
			if doc.location
			else cl.alert_recipients_for_user(doc.assigned_user or user, exclude=[user])
		)
		_alert(cl.EV_OUT_OF_RANGE, doc.as_dict(), recipients, title, body)
	return _item_payload(doc.as_dict(), scope)


@frappe.whitelist(methods=["POST"])
def undo_item(name: str) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	doc = _lock_item(name)
	if not (doc.done_by == user or scope.can_manage_target(doc.as_dict())):
		_throw_denied(_("Only the person who ticked it, or a manager, can undo this."))
	error = cl.undo_error(doc, scope.now)
	if error:
		_throw_invalid(_(error))

	for file_name in frappe.get_all(
		"File",
		filters={"attached_to_doctype": cl.ITEM_DOCTYPE, "attached_to_name": doc.name},
		pluck="name",
	):
		frappe.delete_doc("File", file_name, ignore_permissions=True, force=True)
	doc.status = cl.ST_PENDING
	doc.value = 0
	doc.out_of_range = 0
	doc.note = None
	doc.photo = None
	doc.done_by = None
	doc.done_by_name = None
	doc.done_at = None
	doc.late = 0
	doc.save(ignore_permissions=True)
	return _item_payload(doc.as_dict(), scope)


@frappe.whitelist()
def get_item_photo(name: str) -> None:
	"""Stream an Item's private photo to anyone who may see the Item."""
	user = _user()
	scope = _Scope(user, now_datetime())
	item_name = str(name or "").strip()
	row = (
		frappe.db.get_value(
			cl.ITEM_DOCTYPE,
			item_name,
			["name", "location", "assigned_user", "done_by", "photo"],
			as_dict=True,
		)
		if item_name
		else None
	)
	if not row or not row.photo:
		frappe.throw(_("Photo not found"), frappe.DoesNotExistError)
	if not scope.can_see(row):
		_throw_denied(_("You do not have access to this photo."))
	file_name = frappe.db.get_value(
		"File",
		{"attached_to_doctype": cl.ITEM_DOCTYPE, "attached_to_name": row.name, "file_url": row.photo},
		"name",
	)
	if not file_name:
		frappe.throw(_("Photo not found"), frappe.DoesNotExistError)
	file_doc = frappe.get_doc("File", file_name)
	# nosemgrep: frappe-security-file-traversal -- path comes from the File doc's own get_full_path(); the request value is only an Item name looked up in the DB and permission-checked above
	with open(file_doc.get_full_path(), "rb") as handle:
		content = handle.read()
	display_name = file_doc.file_name or file_doc.name
	content_type = mimetypes.guess_type(display_name)[0] or "application/octet-stream"
	frappe.local.response.filename = display_name
	frappe.local.response.filecontent = content
	frappe.local.response.content_type = content_type
	frappe.local.response.display_content_as = tb.content_disposition_for(content_type)
	frappe.local.response.type = "download"


# ── Templates (managers + line managers) ─────────────────────────────────────


def _require_manage(scope: _Scope) -> None:
	if not cl.can_manage(scope.user):
		_throw_denied(_("Only managers and line managers can manage checkpoints."))


def _template_payload(doc: Any) -> dict[str, Any]:
	locations = [r.get("location") for r in doc.get("locations") or [] if r.get("location")]
	users = [r.get("user") for r in doc.get("users") or [] if r.get("user")]
	due = cl.as_time(doc.get("due_time"))
	return {
		"name": doc.name,
		"title": doc.title,
		"instructions": doc.get("instructions") or "",
		"frequency": doc.frequency,
		"weekdays": ",".join(cl.parse_weekdays(doc.get("weekdays") or "")),
		"weekday": doc.get("weekday") or None,
		"month_day": cint(doc.get("month_day")) or None,
		"once_date": _s(doc.get("once_date")),
		"due_time": due.strftime("%H:%M:%S") if due else None,
		"target_type": doc.target_type,
		"locations": locations,
		"users": users,
		"response_type": doc.response_type or cl.RESP_CHECK,
		"reading_unit": doc.get("reading_unit") or "",
		"reading_min": cl.bound(doc.get("reading_min"), doc.get("has_reading_min")),
		"reading_max": cl.bound(doc.get("reading_max"), doc.get("has_reading_max")),
		"photo_required": bool(cint(doc.get("photo_required"))),
		"active": bool(cint(doc.get("active"))),
		"created_by_user": doc.get("created_by_user"),
		"creation": _s(doc.get("creation")),
		"schedule_label": cl.schedule_label(doc),
	}


def _template_in_scope(doc: Any, scope: _Scope) -> bool:
	"""Whether the caller may see / edit a template: managers all; line managers only their own places and people."""
	if scope.is_manager:
		return True
	locations = {r.get("location") for r in doc.get("locations") or [] if r.get("location")}
	users = {r.get("user") for r in doc.get("users") or [] if r.get("user")}
	if doc.target_type == cl.TARGET_PERSON:
		return bool(users) and users <= scope.manage_user_ids
	return bool(locations) and locations <= scope.manage


@frappe.whitelist()
def list_templates(location: str | None = None, include_inactive: Any = 0) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	_require_manage(scope)
	filters: dict[str, Any] = {} if cint(include_inactive) else {"active": 1}
	wanted = str(location or "").strip()
	out = []
	for name in frappe.get_all(
		cl.TEMPLATE_DOCTYPE, filters=filters, pluck="name", order_by="title asc", limit_page_length=1000
	):
		doc = frappe.get_doc(cl.TEMPLATE_DOCTYPE, name)
		if wanted and wanted not in {r.get("location") for r in doc.get("locations") or []}:
			continue
		# A line manager also sees what they wrote themselves, even if it now spans a branch they left.
		if not (_template_in_scope(doc, scope) or doc.get("created_by_user") == user):
			continue
		out.append(_template_payload(doc))
	return {"templates": out}


def _normalise_template(data: dict[str, Any]) -> dict[str, Any]:
	frequency = str(data.get("frequency") or "").strip().title()
	target_type = str(data.get("target_type") or cl.TARGET_LOCATION).strip().title()
	response = str(data.get("response_type") or cl.RESP_CHECK).strip().title()
	low, high = data.get("reading_min"), data.get("reading_max")
	has_low = low not in (None, "")
	has_high = high not in (None, "")
	due = data.get("due_time")
	due_time = cl.as_time(due) if due not in (None, "") else None
	weekday = str(data.get("weekday") or "").strip()[:3].title()
	locations = [str(x).strip() for x in (data.get("locations") or []) if str(x or "").strip()]
	users = [str(x).strip() for x in (data.get("users") or []) if str(x or "").strip()]
	return {
		"title": " ".join(str(data.get("title") or "").split()),
		"instructions": _clean_text(data.get("instructions"), 1000) or None,
		"frequency": frequency,
		# Raw here so template_error can refuse an unknown day; normalised when stored.
		"weekdays": str(data.get("weekdays") or "") if frequency == cl.FREQ_DAILY else "",
		"weekday": weekday if frequency == cl.FREQ_WEEKLY else "",
		"month_day": data.get("month_day") if frequency == cl.FREQ_MONTHLY else 0,
		"once_date": _parse_date(data.get("once_date"), _("Date")) if frequency == cl.FREQ_ONCE else None,
		"due_time": due_time.strftime("%H:%M:%S") if due_time else None,
		"_due_raw": due,
		"target_type": target_type,
		"locations": list(dict.fromkeys(locations)) if target_type == cl.TARGET_LOCATION else [],
		"users": list(dict.fromkeys(users)) if target_type == cl.TARGET_PERSON else [],
		"response_type": response,
		"reading_unit": _clean_text(data.get("reading_unit"), UNIT_MAX)
		if response == cl.RESP_READING
		else "",
		"reading_min": low if response == cl.RESP_READING and has_low else None,
		"reading_max": high if response == cl.RESP_READING and has_high else None,
		"photo_required": 1 if cl._flag(data.get("photo_required")) else 0,
	}


def _check_targets(clean: dict[str, Any], scope: _Scope) -> None:
	if clean["target_type"] == cl.TARGET_LOCATION:
		known = set(cl.all_locations())
		unknown = [loc for loc in clean["locations"] if loc not in known]
		if unknown:
			_throw_invalid(_("Unknown location: {0}").format(", ".join(unknown)))
		outside = [loc for loc in clean["locations"] if loc not in scope.manage]
		if outside:
			_throw_denied(_("You can only set checkpoints for your own branches."))
	else:
		outside = [u for u in clean["users"] if u not in scope.manage_user_ids]
		if outside:
			_throw_denied(_("You can only set checkpoints for people in your own branches."))


@frappe.whitelist(methods=["POST"])
def save_template(data: Any) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	_require_manage(scope)
	payload = _parse_obj(data)
	clean = _normalise_template(payload)
	if clean["due_time"] is None and clean.pop("_due_raw") not in (None, ""):
		_throw_invalid(_("Due time is not a valid time"))
	clean.pop("_due_raw", None)
	stored_once = (
		cl.as_date(frappe.db.get_value(cl.TEMPLATE_DOCTYPE, str(payload.get("name") or ""), "once_date"))
		if payload.get("name")
		else None
	)
	# A Once date in the past is refused when it is new or being changed.
	check_today = scope.today if clean["once_date"] != stored_once else None
	error = cl.template_error(clean, check_today)
	if error:
		_throw_invalid(_(error))
	_check_targets(clean, scope)

	name = str(payload.get("name") or "").strip()
	if name:
		if not frappe.db.exists(cl.TEMPLATE_DOCTYPE, name):
			frappe.throw(_("Checkpoint template not found"), frappe.DoesNotExistError)
		doc = frappe.get_doc(cl.TEMPLATE_DOCTYPE, name, for_update=True)
		if not _template_in_scope(doc, scope):
			_throw_denied(_("You cannot edit this checkpoint."))
	else:
		doc = frappe.new_doc(cl.TEMPLATE_DOCTYPE)
		doc.created_by_user = user
		doc.active = 1

	if "active" in payload and name:
		doc.active = 1 if cl._flag(payload.get("active")) else 0
	for key in (
		"title",
		"instructions",
		"frequency",
		"weekdays",
		"weekday",
		"month_day",
		"once_date",
		"due_time",
		"target_type",
		"response_type",
		"reading_unit",
		"photo_required",
	):
		doc.set(key, clean[key])
	doc.weekdays = ",".join(cl.parse_weekdays(clean["weekdays"]))
	doc.has_reading_min = 0 if clean["reading_min"] is None else 1
	doc.reading_min = cl.as_number(clean["reading_min"]) or 0
	doc.has_reading_max = 0 if clean["reading_max"] is None else 1
	doc.reading_max = cl.as_number(clean["reading_max"]) or 0
	doc.set("locations", [{"location": loc} for loc in clean["locations"]])
	doc.set("users", [{"user": u} for u in clean["users"]])
	doc.save(ignore_permissions=True)

	# The open items follow the edit from the DocType's on_update hook
	# (controller), so a Desk edit and this endpoint behave the same.
	return _template_payload(doc)


@frappe.whitelist(methods=["POST"])
def set_template_active(name: str, active: Any) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	_require_manage(scope)
	template = str(name or "").strip()
	if not template or not frappe.db.exists(cl.TEMPLATE_DOCTYPE, template):
		frappe.throw(_("Checkpoint template not found"), frappe.DoesNotExistError)
	doc = frappe.get_doc(cl.TEMPLATE_DOCTYPE, template, for_update=True)
	if not _template_in_scope(doc, scope):
		_throw_denied(_("You cannot edit this checkpoint."))
	on = (
		cl._flag(active)
		if not isinstance(active, str)
		else active.strip().lower() in ("1", "true", "yes", "on")
	)
	doc.active = 1 if on else 0
	doc.save(ignore_permissions=True)  # on_update deletes / regenerates the open items
	return _template_payload(doc)


# ── Compliance ───────────────────────────────────────────────────────────────


def _effective_status(item: dict[str, Any], now: datetime.datetime) -> str:
	"""Pending past its close is Missed even before the cycle flips it."""
	if item["status"] == cl.ST_PENDING and cl.is_closed(item, now):
		return cl.ST_MISSED
	return item["status"]


@frappe.whitelist()
def get_compliance(
	from_date: str | None = None, to_date: str | None = None, location: str | None = None
) -> dict[str, Any]:
	user = _user()
	scope = _Scope(user, now_datetime())
	_require_manage(scope)
	start = _parse_date(from_date, _("From date"))
	end = _parse_date(to_date, _("To date"))
	if start is None and end is None:
		start = end = scope.today
	elif start is None:
		start = end
	elif end is None:
		end = scope.today if start <= scope.today else start
	if end < start:
		_throw_invalid(_("The end date is before the start date."))
	if (end - start).days + 1 > cl.COMPLIANCE_MAX_DAYS:
		_throw_invalid(_("Choose at most {0} days.").format(cl.COMPLIANCE_MAX_DAYS))

	wanted = str(location or "").strip()
	if wanted and wanted not in scope.manage:
		_throw_denied(_("You do not have access to this location."))
	scope_locations = [wanted] if wanted else sorted(scope.manage)

	window = {"period_start": ["between", [start, end]]}
	rows = _fetch_items({"location": ["in", scope_locations] if scope_locations else [""], **window}, 20000)
	if not wanted:
		person_scope = None if scope.is_manager else sorted(scope.manage_user_ids)
		person_filter: dict[str, Any] = {"assigned_user": ["is", "set"], **window}
		if person_scope is not None:
			person_filter["assigned_user"] = ["in", person_scope or [""]]
		rows += _fetch_items(person_filter, 20000)

	payloads = [_item_payload(r, scope) for r in rows]
	for item in payloads:
		item["_state"] = _effective_status(item, scope.now)

	per_location: dict[str, dict[str, Any]] = {}
	for item in payloads:
		if not item["location"]:
			continue
		stats = per_location.setdefault(
			item["location"],
			{
				"location": item["location"],
				"label": item["location_label"],
				"total": 0,
				"done": 0,
				"late": 0,
				"missed": 0,
				"pending": 0,
				"out_of_range": 0,
				"rate": 0.0,
				"_overdue": 0,
			},
		)
		stats["total"] += 1
		state = item["_state"]
		if state == cl.ST_DONE:
			stats["done"] += 1
			stats["late"] += 1 if item["late"] else 0
		elif state == cl.ST_MISSED:
			stats["missed"] += 1
		else:
			stats["pending"] += 1
			stats["_overdue"] += 1 if item["overdue"] else 0
		stats["out_of_range"] += 1 if item["out_of_range"] else 0
	for stats in per_location.values():
		# Rate = done / (everything that has had its chance): a checkpoint still
		# comfortably inside its time does not count against the place yet.
		due_by_now = stats["done"] + stats["missed"] + stats.pop("_overdue")
		stats["rate"] = round(stats["done"] / due_by_now, 4) if due_by_now else 0.0

	problems = [
		item for item in payloads if item["_state"] == cl.ST_MISSED or item["out_of_range"] or item["overdue"]
	]
	problems.sort(key=lambda i: (i["due_at"] or "", i["name"]), reverse=True)

	listing = []
	if start == end or wanted:
		listing = sorted(payloads, key=lambda i: (i["location_label"], i["due_at"] or "", i["name"]))

	def clean_item(item: dict[str, Any]) -> dict[str, Any]:
		out = {k: v for k, v in item.items() if not k.startswith("_")}
		if item["_state"] == cl.ST_MISSED and out["status"] == cl.ST_PENDING:
			out["status"] = cl.ST_MISSED
		return out

	return {
		"from_date": start.isoformat(),
		"to_date": end.isoformat(),
		"locations": sorted(per_location.values(), key=lambda s: s["label"]),
		"items": [clean_item(i) for i in listing[: cl.COMPLIANCE_ITEMS_CAP]],
		"problems": [clean_item(i) for i in problems[: cl.COMPLIANCE_PROBLEMS_CAP]],
	}
