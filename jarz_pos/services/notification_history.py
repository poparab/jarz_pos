"""Notification history: record every push a user was sent, keep 90 days.

The two token-level senders in ``api/notifications.py`` call
``record_fcm_send`` / ``record_vapid_send`` AFTER sending. Nothing here may
ever raise or slow the send noticeably: every public function swallows its own
errors.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import frappe

DOCTYPE = "Jarz Notification"
STAFF_APP = "staff"
POS_APPS = ("pos", "")  # "" = untagged legacy POS devices
RETENTION_DAYS = 90
DEDUPE_SECONDS = 600
_TOKEN_CHUNK = 50
_PURGE_BATCH = 1000
_PURGE_MAX_BATCHES = 200

# payload key -> doctype, first non-empty wins
_REFERENCE_KEYS = (
	("invoice_id", "Sales Invoice"),
	("invoice_name", "Sales Invoice"),
	("sales_invoice", "Sales Invoice"),
)


# One table for the category filter: (key, exact types, type prefixes), in display
# order. Anything matching none of them is "other".
CATEGORY_TABLE: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
	("orders", ("new_invoice", "invoice_accepted", "invoice_cancelled"), ("invoice_", "courier")),
	(
		"stock",
		(
			"ofd_negative_stock", "negative_stock_reminder", "label_stock_alert",
			"stock_handover", "branch_count_approval", "branch_count_rejected",
		),
		(),
	),  # fmt: skip
	("approvals", ("expense_approval_required", "settlement_reminder"), ()),
	(
		"shift",
		("shift_started", "shift_ended", "shift_close_reminder", "shift_force_closed_open_items"),
		("shift_",),
	),
	("tasks", ("task_notification", "checklist_notification", "followup_daily"), ()),
	("chat", ("chat_waiting",), ()),
)
OTHER_CATEGORY = "other"
CATEGORY_ORDER = tuple(c[0] for c in CATEGORY_TABLE) + (OTHER_CATEGORY,)


def category_for(ntype: str | None) -> str:
	t = (ntype or "").strip()
	for key, exact, prefixes in CATEGORY_TABLE:
		if t in exact or any(t.startswith(p) for p in prefixes):
			return key
	return OTHER_CATEGORY


def category_sql(category: str) -> tuple[str, list[str]]:
	"""SQL condition + params selecting rows of ``category`` ("other" = none of the table)."""
	cat = (category or "").strip()
	if cat == OTHER_CATEGORY:
		parts, params = [], []
		for _key, exact, prefixes in CATEGORY_TABLE:
			if exact:
				parts.append(f"IFNULL(notification_type,'') NOT IN ({', '.join(['%s'] * len(exact))})")
				params.extend(exact)
			for p in prefixes:
				parts.append("LEFT(IFNULL(notification_type,''), %s) <> %s")
				params.extend([str(len(p)), p])
		return "(" + " AND ".join(parts) + ")", params
	for key, exact, prefixes in CATEGORY_TABLE:
		if key == cat:
			parts, params = [], []
			if exact:
				parts.append(f"notification_type IN ({', '.join(['%s'] * len(exact))})")
				params.extend(exact)
			for p in prefixes:
				parts.append("LEFT(notification_type, %s) = %s")
				params.extend([str(len(p)), p])
			return "(" + " OR ".join(parts) + ")", params
	return "1=0", []


def history_key_for(data_payload: dict[str, Any]) -> str:
	"""The key a push is recorded under; ``history_key`` in the payload wins."""
	existing = str((data_payload or {}).get("history_key") or "").strip()
	if existing:
		return existing[:140]
	data = {str(k): ("" if v is None else v) for k, v in (data_payload or {}).items()}
	nid = str(data.get("notification_id") or "").strip()
	ref = str(data.get("invoice_id") or data.get("reference") or data.get("reference_name") or "").strip()
	if nid or ref:
		return build_key(data, "", "")
	title, body = _content(data_payload)
	return build_key(data, title, body)


def with_history_key(data_payload: dict[str, Any]) -> dict[str, Any]:
	"""A COPY of the payload carrying ``history_key``; the original on any problem."""
	try:
		if not isinstance(data_payload, dict):
			return data_payload
		key = history_key_for(data_payload)
		if not key or not isinstance(key, str):
			return data_payload
		out = dict(data_payload)
		out["history_key"] = key
		return out
	except Exception:
		return data_payload


def _skip_in_tests() -> bool:
	"""Skip while tests run (CI runs against the live staging site) unless opted in."""
	try:
		flags = getattr(frappe, "flags", None)
		if getattr(flags, "record_notification_history", False) is True:
			return False
		in_test = getattr(frappe, "in_test", False) or getattr(flags, "in_test", False)
		return bool(in_test)
	except Exception:
		return True


def build_key(data: dict[str, Any], title: str, body: str) -> str:
	nid = str(data.get("notification_id") or "").strip()
	if nid:
		return nid[:140]
	ntype = str(data.get("type") or "").strip()
	ref = str(data.get("invoice_id") or data.get("reference") or data.get("reference_name") or "").strip()
	if ref:
		return f"{ntype}:{ref}"[:140]
	return hashlib.sha1(f"{ntype}{title}{body}".encode()).hexdigest()[:16]


def _reference(data: dict[str, Any]) -> tuple[str, str]:
	ref_dt = str(data.get("reference_doctype") or "").strip()
	ref_name = str(data.get("reference_name") or "").strip()
	if ref_dt and ref_name:
		return ref_dt, ref_name
	for key, doctype in _REFERENCE_KEYS:
		value = str(data.get(key) or "").strip()
		if value:
			return doctype, value
	return "", ""


def _users_for_tokens(tokens: Sequence[str]) -> dict[str, str]:
	"""user -> app for the given FCM tokens.

	A push that reached any of the user's POS (or untagged) devices is a POS row,
	even if it also reached their Staff or Studio app: the POS page shows only
	"pos" / "" rows.
	"""
	result: dict[str, str] = {}
	tokens = [t for t in tokens if t]
	has_app = False
	try:
		has_app = bool(frappe.get_meta("Jarz Mobile Device").has_field("app"))
	except Exception:
		pass
	for i in range(0, len(tokens), _TOKEN_CHUNK):
		rows = frappe.get_all(
			"Jarz Mobile Device",
			filters={"token": ["in", list(tokens[i : i + _TOKEN_CHUNK])]},
			fields=["user", "app"] if has_app else ["user"],
			order_by="modified desc",
		)
		for row in rows:
			user = row.get("user")
			if not user:
				continue
			app = (row.get("app") or "") if has_app else ""
			if user not in result or (result[user] not in POS_APPS and app in POS_APPS):
				result[user] = app
	return result


def _users_for_subscriptions(subscriptions: Sequence[str]) -> dict[str, str]:
	"""user -> "pos" for the given VAPID subscription JSON strings."""
	endpoints: list[str] = []
	for sub in subscriptions:
		try:
			parsed = json.loads(sub) if isinstance(sub, str) else sub
			endpoint = parsed.get("endpoint", "") if isinstance(parsed, dict) else ""
			if endpoint:
				endpoints.append(endpoint)
		except Exception:
			continue
	result: dict[str, str] = {}
	for i in range(0, len(endpoints), _TOKEN_CHUNK):
		rows = frappe.get_all(
			"Jarz Web Push Subscription",
			filters={"endpoint": ["in", endpoints[i : i + _TOKEN_CHUNK]]},
			fields=["user"],
		)
		for row in rows:
			if row.get("user"):
				result[row["user"]] = "pos"
	return result


def _claim(user: str, key: str) -> bool:
	"""True when this (user, key) was not recorded in the last DEDUPE_SECONDS.

	Redis SET NX is the cheap first gate (FCM + VAPID race each other); the DB
	check covers a flushed cache or another bench.
	"""
	try:
		cache = frappe.cache()
		if not cache.set(cache.make_key(f"jarz_notif:{user}:{key}"), 1, nx=True, ex=DEDUPE_SECONDS):
			return False
	except Exception:
		pass
	since = frappe.utils.now_datetime() - timedelta(seconds=DEDUPE_SECONDS)
	return not frappe.db.exists(
		DOCTYPE, {"user": user, "notification_key": key, "sent_at": [">=", since]}
	)


def _record(user_apps: dict[str, str], data_payload: dict[str, Any], title: str, body: str) -> int:
	if not user_apps:
		return 0
	data = {str(k): ("" if v is None else v) for k, v in (data_payload or {}).items()}
	key = str(data.get("history_key") or "").strip()[:140] or build_key(data, title, body)
	ref_dt, ref_name = _reference(data)
	now = frappe.utils.now_datetime()
	payload_json = json.dumps(data, default=str, ensure_ascii=False)
	fields = [
		"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx",
		"user", "app", "notification_type", "title", "body", "data",
		"reference_doctype", "reference_name", "notification_key", "is_read", "sent_at",
	]  # fmt: skip
	values = []
	for user, app in user_apps.items():
		if not _claim(user, key):
			continue
		values.append(
			(
				frappe.generate_hash(length=10), "Administrator", now, now, "Administrator", 0, 0,
				user, app or "", str(data.get("type") or "")[:140], title, body, payload_json,
				ref_dt or None, ref_name or None, key, 0, now,
			)
		)  # fmt: skip
	if not values:
		return 0
	frappe.db.bulk_insert(DOCTYPE, fields, values, ignore_duplicates=True)
	return len(values)


def _content(data_payload: dict[str, Any]) -> tuple[str, str]:
	from jarz_pos.api.notifications import _normalise_fcm_data_payload, _resolve_notification_content

	return _resolve_notification_content(_normalise_fcm_data_payload(data_payload))


def record_fcm_send(tokens: Sequence[str], data_payload: dict[str, Any]) -> int:
	"""Record an FCM send per recipient user. Never raises."""
	try:
		if _skip_in_tests() or not tokens:
			return 0
		title, body = _content(data_payload)
		return _record(_users_for_tokens(tokens), data_payload, title, body)
	except Exception:
		_log("record_fcm_send")
		return 0


def record_vapid_send(subscriptions: Sequence[str], data_payload: dict[str, Any]) -> int:
	"""Record a VAPID web push per recipient user. Never raises."""
	try:
		if _skip_in_tests() or not subscriptions:
			return 0
		title, body = _content(data_payload)
		return _record(_users_for_subscriptions(subscriptions), data_payload, title, body)
	except Exception:
		_log("record_vapid_send")
		return 0


def _log(where: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), f"Notification history: {where}")
	except Exception:
		pass


def purge_old_notifications(days: int = RETENTION_DAYS) -> int:
	"""Daily scheduler job: delete rows older than ``days``, in batches. Never raises."""
	deleted = 0
	try:
		cutoff = frappe.utils.add_days(frappe.utils.now_datetime(), -abs(int(days)))
		for _ in range(_PURGE_MAX_BATCHES):
			frappe.db.sql(
				f"DELETE FROM `tab{DOCTYPE}` WHERE sent_at < %s LIMIT {_PURGE_BATCH}",  # noqa: S608
				(cutoff,),
			)
			batch = frappe.db.sql("SELECT ROW_COUNT()")[0][0]
			frappe.db.commit()
			deleted += int(batch or 0)
			if not batch or batch < _PURGE_BATCH:
				break
	except Exception:
		_log("purge_old_notifications")
	return deleted
