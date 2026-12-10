"""Factory Desk till: the weekly count that replaces a shift (feature factory-desk).

``/api/method/jarz_pos.api.factory_desk.get_desk_till_status``
``/api/method/jarz_pos.api.factory_desk.record_desk_till_count``  (POST)
``/api/method/jarz_pos.api.factory_desk.get_desk_till_counts``

The desk has no shift (owner, 2026-12-10), so nothing closes its drawer every
night. Courier cash for desk orders lands in the "Factory Desk" till, held by
the factory manager and handed to the owner by cash transfer; once a week a
manager counts it here. The difference posts to the same Cash Over/Short
account a branch close uses. All rules live in ``services/factory_desk.py``.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import factory_desk as _desk


@frappe.whitelist()
def get_desk_till_status() -> dict[str, Any]:
	"""``{till_account, balance, last_count: {date, counted, difference, by} | null,
	days_since_count, can_count}``.

	``can_count``: JARZ Manager / System Manager / Administrator, or a
	line-manager-tier user who is a permanent desk member. Someone who may not
	see the till gets the same keys, empty, and ``can_count: false``.
	"""
	return _desk.till_status()


@frappe.whitelist(methods=["POST"])
def record_desk_till_count(
	counted_amount: Any, remarks: str | None = None, client_request_id: str | None = None
) -> dict[str, Any]:
	"""Record a till count; a non-zero difference posts one Cash Over/Short Journal Entry.

	Returns ``{name, posting_date, expected_amount, counted_amount, difference,
	journal_entry, remarks, counted_by, counted_by_name, till_account,
	deduplicated}``. A retry with the same ``client_request_id`` returns the first
	count with ``deduplicated: true`` and books nothing.
	"""
	return _desk.record_till_count(counted_amount, remarks=remarks, client_request_id=client_request_id)


@frappe.whitelist()
def get_desk_till_counts(limit: Any = 20) -> list[dict[str, Any]]:
	"""The desk till's counts, newest first (at most 100)."""
	return _desk.till_counts(limit)
