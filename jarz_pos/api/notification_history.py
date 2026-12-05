"""Notification history API (POS app). Own rows only; Staff-app rows excluded."""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime

DOCTYPE = "Jarz Notification"
MAX_LIMIT = 100
DEFAULT_LIMIT = 30
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
_CURSOR_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _user() -> str:
	user = frappe.session.user
	if not user or user == "Guest":
		frappe.throw(_("Login required"), frappe.PermissionError)
	return user


def _unread_count(user: str) -> int:
	return int(
		frappe.db.sql(
			f"SELECT COUNT(*) FROM `tab{DOCTYPE}` "  # noqa: S608
			"WHERE user=%s AND is_read=0 AND IFNULL(app,'') IN ('pos','')",
			(user,),
		)[0][0]
	)


def _parse_cursor(before: str | None) -> tuple[Any, str] | None:
	if not before:
		return None
	text = str(before)
	ts, _sep, name = text.rpartition("|")
	if not ts:
		return None
	try:
		return get_datetime(ts), name
	except Exception:
		frappe.throw(_("Invalid cursor"))


def _item(row: dict[str, Any]) -> dict[str, Any]:
	try:
		data = json.loads(row.get("data") or "{}")
	except Exception:
		data = {}
	sent_at = row["sent_at"]
	return {
		"name": row["name"],
		"cursor": f"{sent_at.strftime(_CURSOR_FORMAT)}|{row['name']}",
		"type": row.get("notification_type") or "",
		"title": row.get("title") or "",
		"body": row.get("body") or "",
		"sent_at": sent_at.strftime(_TS_FORMAT),
		"is_read": bool(row.get("is_read")),
		"reference_doctype": row.get("reference_doctype") or "",
		"reference_name": row.get("reference_name") or "",
		"data": data if isinstance(data, dict) else {},
	}


@frappe.whitelist()
def get_notifications(limit: int | str = DEFAULT_LIMIT, before: str | None = None, unread_only: int | str = 0):
	user = _user()
	try:
		limit = int(limit)
	except (TypeError, ValueError):
		limit = DEFAULT_LIMIT
	limit = max(1, min(limit, MAX_LIMIT))
	unread = str(unread_only).strip().lower() in ("1", "true", "yes")

	conditions = ["user=%s", "IFNULL(app,'') IN ('pos','')"]
	params: list[Any] = [user]
	if unread:
		conditions.append("is_read=0")
	cursor = _parse_cursor(before)
	if cursor:
		conditions.append("(sent_at < %s OR (sent_at = %s AND name < %s))")
		params.extend([cursor[0], cursor[0], cursor[1]])

	rows = frappe.db.sql(
		f"""SELECT name, notification_type, title, body, data, reference_doctype,
			reference_name, is_read, sent_at
		FROM `tab{DOCTYPE}` WHERE {" AND ".join(conditions)}
		ORDER BY sent_at DESC, name DESC LIMIT %s""",  # noqa: S608
		(*params, limit + 1),
		as_dict=True,
	)
	has_more = len(rows) > limit
	return {
		"items": [_item(r) for r in rows[:limit]],
		"has_more": has_more,
		"unread_count": _unread_count(user),
	}


@frappe.whitelist()
def get_unread_count():
	return {"unread_count": _unread_count(_user())}


def _as_names(names: Any) -> list[str]:
	if isinstance(names, str):
		try:
			names = json.loads(names)
		except Exception:
			names = [names]
	if not isinstance(names, (list, tuple)):
		return []
	return [str(n) for n in names if n]


@frappe.whitelist()
def mark_read(names=None):
	user = _user()
	name_list = _as_names(names)
	updated = 0
	if name_list:
		now = now_datetime()
		placeholders = ", ".join(["%s"] * len(name_list))
		frappe.db.sql(
			f"UPDATE `tab{DOCTYPE}` SET is_read=1, read_at=%s "  # noqa: S608
			f"WHERE user=%s AND is_read=0 AND name IN ({placeholders})",
			(now, user, *name_list),
		)
		updated = int(frappe.db.sql("SELECT ROW_COUNT()")[0][0] or 0)
	return {"updated": updated, "unread_count": _unread_count(user)}


@frappe.whitelist()
def mark_all_read():
	user = _user()
	frappe.db.sql(
		f"UPDATE `tab{DOCTYPE}` SET is_read=1, read_at=%s "  # noqa: S608
		"WHERE user=%s AND is_read=0 AND IFNULL(app,'') IN ('pos','')",
		(now_datetime(), user),
	)
	updated = int(frappe.db.sql("SELECT ROW_COUNT()")[0][0] or 0)
	return {"updated": updated, "unread_count": _unread_count(user)}
