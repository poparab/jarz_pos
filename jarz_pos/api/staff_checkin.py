"""Jarz Staff app: the employee's own check-in, history and attendance.

Thin transport over :mod:`jarz_pos.services.staff_checkin`. The employee is ALWAYS
resolved from the session user inside the service (``resolve_employee_for_user``,
Active only); no endpoint here accepts an employee id.

Refusals come back as ``{"ok": False, "code": ..., "message": ...}`` (not an
exception) so the Arabic UI can map the code; success is ``{"ok": True, ...}``.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import staff_checkin as svc


@frappe.whitelist()
def get_checkin_state() -> dict[str, Any]:
	"""Next action, last punch, today's shift and what this employee may do."""
	return svc.get_checkin_state()


@frappe.whitelist(methods=["POST"])
def check(
	log_type: str,
	latitude: float | None = None,
	longitude: float | None = None,
	accuracy: float | None = None,
	client_time: str | None = None,
) -> dict[str, Any]:
	"""Record a check-in / check-out at SERVER time through the normal Employee Checkin path."""
	return svc.check(log_type, latitude, longitude, accuracy, client_time)


@frappe.whitelist()
def get_my_checkins(from_date: str, to_date: str) -> dict[str, Any]:
	"""My punches between two dates (newest first, at most 93 days)."""
	return svc.get_my_checkins(from_date, to_date)


@frappe.whitelist()
def get_my_attendance(month: str | None = None) -> dict[str, Any]:
	"""My month, one row per day, from the same derivation the managers' board uses."""
	return svc.get_my_attendance(month)
