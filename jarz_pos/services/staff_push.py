"""One generic push for the Jarz Staff app (and the POS devices it talks to).

``send_staff_push`` queues the send for after the current transaction commits and
never raises: a push is a courtesy on top of a record that is already saved, so
a failed or missing push must not roll back or break the caller.

Which phones receive it is decided by ``Jarz Mobile Device.app``:

* ``apps=("staff",)``       -- the employee's own phone (Jarz Staff app). Default.
* ``apps=("pos", "")``      -- branch / manager POS devices ("" = untagged legacy rows).
* ``apps=("staff", "pos", "")`` -- both (e.g. an approver who uses either app).

The existing POS pushes are untouched: ``_get_token_targets_for_users`` excludes
``staff`` rows unless ``apps`` names them.

``data`` always carries ``kind`` and ``route`` so the Staff app can deep-link.
The FCM send itself is the one in ``api/notifications.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import frappe

#: ``data.type`` of every payload sent here.
STAFF_NOTIFICATION_TYPE = "staff_notification"
DEFAULT_KIND = "general"
DEFAULT_ROUTE = "/"


def _clean(users: Sequence[str] | None) -> list[str]:
	return sorted({str(u).strip() for u in (users or []) if str(u or "").strip()} - {"Guest"})


def send_staff_push(
	users: Sequence[str],
	title: str,
	body: str,
	data: dict[str, Any] | None = None,
	apps: tuple[str, ...] = ("staff",),
) -> bool:
	"""Queue a push to ``users`` (after commit). Returns True when a job was queued. Never raises."""
	try:
		cleaned = _clean(users)
		if not cleaned or not (title or body):
			return False
		from jarz_pos.api.notifications import outbound_alerts_suppressed

		payload = dict(data or {})
		kind = str(payload.get("kind") or DEFAULT_KIND)
		if outbound_alerts_suppressed(f"staff_push:{kind}"):
			return False
		frappe.enqueue(
			"jarz_pos.services.staff_push.run_staff_push_job",
			queue="short",
			enqueue_after_commit=True,
			users=cleaned,
			title=str(title or ""),
			body=str(body or ""),
			data=payload,
			apps=list(apps),
		)
		return True
	except Exception:
		_safe_log("staff_push_enqueue_failed")
		return False


def run_staff_push_job(
	users: Sequence[str],
	title: str,
	body: str,
	data: dict[str, Any] | None = None,
	apps: Sequence[str] = ("staff",),
) -> dict[str, Any]:
	"""Background-worker entry point (see ``send_staff_push``)."""
	return deliver_staff_push(users, title, body, data, tuple(apps))


def build_payload(title: str, body: str, data: dict[str, Any] | None) -> dict[str, Any]:
	"""The FCM data block: caller's keys plus type/kind/route/title/body/notification_id."""
	now = frappe.utils.now_datetime()
	payload = {k: v for k, v in (data or {}).items() if v is not None}
	kind = str(payload.get("kind") or DEFAULT_KIND)
	payload.update(
		{
			"type": STAFF_NOTIFICATION_TYPE,
			"kind": kind,
			"route": str(payload.get("route") or DEFAULT_ROUTE),
			"title": str(title or ""),
			"body": str(body or ""),
			# One tray entry per event: the shared tag would otherwise collapse
			# two different reminders into the last one.
			"notification_id": f"staff-{kind}-{payload.get('key') or ''}-{int(now.timestamp())}".replace(
				"--", "-"
			),
			"timestamp": now.isoformat(),
		}
	)
	return payload


def deliver_staff_push(
	users: Sequence[str],
	title: str,
	body: str,
	data: dict[str, Any] | None = None,
	apps: tuple[str, ...] = ("staff",),
) -> dict[str, Any]:
	"""Send now (worker side). Best effort: logs and returns, never raises."""
	result: dict[str, Any] = {"ok": True, "status": "skipped", "recipients": 0}
	try:
		from jarz_pos.api import notifications as n

		cleaned = _clean(users)
		result["recipients"] = len(cleaned)
		if not cleaned:
			result["status"] = "skipped_no_recipients"
			return result

		payload = build_payload(title, body, data)
		tokens, platforms = n._get_token_targets_for_users(cleaned, apps=apps)
		if not tokens:
			result["status"] = "skipped_no_tokens"
			return result
		fcm = n._send_fcm_notifications(tokens, payload, platforms=platforms)
		result.update(
			{
				"ok": bool(fcm.get("ok")),
				"status": fcm.get("status"),
				"success_count": fcm.get("success_count", 0),
				"failure_count": fcm.get("failure_count", 0),
			}
		)
		return result
	except Exception:
		_safe_log("staff_push_failed")
		result["ok"] = False
		result["status"] = "failed_exception"
		return result


def _safe_log(title: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), title, defer_insert=True)
	except Exception:
		pass
