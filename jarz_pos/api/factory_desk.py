"""Factory Desk till endpoints: RETIRED (feature factory-desk, owner 2026-12-10).

``/api/method/jarz_pos.api.factory_desk.get_desk_till_status``
``/api/method/jarz_pos.api.factory_desk.record_desk_till_count``  (POST)
``/api/method/jarz_pos.api.factory_desk.get_desk_till_counts``

The owner decided the desk has no cash account of its own: its cash goes to the
company's regular cash account, InstaPay and wallets to their usual accounts.
These endpoints stay only for the app build that shipped with the till (902):
the status answers ``can_count: false`` so its menu entry hides, and a count is
refused with a clear sentence instead of a 404.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import factory_desk as _desk


@frappe.whitelist()
def get_desk_till_status() -> dict[str, Any]:
	"""Always empty with ``can_count: false`` (the desk has no till)."""
	return _desk.till_status()


@frappe.whitelist(methods=["POST"])
def record_desk_till_count(
	counted_amount: Any = None, remarks: str | None = None, client_request_id: str | None = None
) -> dict[str, Any]:
	"""Refused: the desk has no till to count."""
	return _desk.record_till_count(counted_amount, remarks=remarks, client_request_id=client_request_id)


@frappe.whitelist()
def get_desk_till_counts(limit: Any = 20) -> list[dict[str, Any]]:
	"""Always empty (the desk has no till)."""
	return _desk.till_counts(limit)
