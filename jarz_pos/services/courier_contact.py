"""Who is delivering an order, and how to reach them.

The courier on an order is ``Sales Invoice.custom_courier_party_type`` /
``custom_courier_party``, stamped at Out for Delivery (``delivery_handling``):
an Employee for the branch's own riders, a Supplier for a delivery company.
Until 2026-12-10 the Kanban board carried neither, so a dispatcher looking at
an order could not see who had it or call them.

The phone is the rider's own mobile: ``Employee.cell_number`` (then the linked
User's ``mobile_no``), or ``Supplier.mobile_no``. This is staff-facing only;
the public tracking page has its own, stricter rule
(``tracking._courier_identity``: first name only, phone behind a setting).

Everything here is bulk and tolerant: one query per party type for a whole
board, and a failure returns ``{}`` instead of costing the board its load.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import frappe

EMPLOYEE = "Employee"
SUPPLIER = "Supplier"


def _clean(value: Any) -> str:
	return str(value or "").strip()


def _employee_contacts(parties: list[str]) -> dict[str, dict[str, str]]:
	fields = ["name", "employee_name"]
	has_cell = frappe.db.has_column(EMPLOYEE, "cell_number")
	if has_cell:
		fields.append("cell_number")
	fields.append("user_id")
	rows = frappe.get_all(
		EMPLOYEE,
		filters={"name": ["in", parties]},
		fields=fields,
		limit_page_length=0,
		ignore_permissions=True,
	)
	out: dict[str, dict[str, str]] = {}
	missing_phone_users: dict[str, str] = {}
	for row in rows:
		phone = _clean(row.get("cell_number")) if has_cell else ""
		out[row.name] = {"name": _clean(row.get("employee_name")) or row.name, "phone": phone}
		if not phone and _clean(row.get("user_id")):
			missing_phone_users[_clean(row.get("user_id"))] = row.name
	if missing_phone_users:
		users = frappe.get_all(
			"User",
			filters={"name": ["in", list(missing_phone_users)]},
			fields=["name", "mobile_no", "phone"],
			limit_page_length=0,
			ignore_permissions=True,
		)
		for user in users:
			phone = _clean(user.get("mobile_no")) or _clean(user.get("phone"))
			if phone:
				out[missing_phone_users[user.name]]["phone"] = phone
	return out


def _supplier_contacts(parties: list[str]) -> dict[str, dict[str, str]]:
	rows = frappe.get_all(
		SUPPLIER,
		filters={"name": ["in", parties]},
		fields=["name", "supplier_name", "mobile_no"],
		limit_page_length=0,
		ignore_permissions=True,
	)
	return {
		row.name: {
			"name": _clean(row.get("supplier_name")) or row.name,
			"phone": _clean(row.get("mobile_no")),
		}
		for row in rows
	}


def courier_contacts(pairs: Iterable[tuple[Any, Any]]) -> dict[tuple[str, str], dict[str, str]]:
	"""``{(party_type, party): {"name", "phone"}}`` for every courier named in *pairs*.

	A party type other than Supplier is read as an Employee, the same default
	``delivery_handling`` uses. Never raises.
	"""
	by_type: dict[str, set[str]] = {EMPLOYEE: set(), SUPPLIER: set()}
	for party_type, party in pairs or []:
		party = _clean(party)
		if not party:
			continue
		by_type[SUPPLIER if _clean(party_type) == SUPPLIER else EMPLOYEE].add(party)
	out: dict[tuple[str, str], dict[str, str]] = {}
	for party_type, reader in ((EMPLOYEE, _employee_contacts), (SUPPLIER, _supplier_contacts)):
		parties = sorted(by_type[party_type])
		if not parties:
			continue
		try:
			found = reader(parties)
		except Exception:
			frappe.log_error(frappe.get_traceback(), f"courier_contact: {party_type} lookup failed")
			found = {}
		for party in parties:
			out[(party_type, party)] = found.get(party) or {"name": party, "phone": ""}
	return out


def courier_fields(row: Any, contacts: dict[tuple[str, str], dict[str, str]] | None = None) -> dict[str, Any]:
	"""The card keys for one invoice row: ``courier``, ``courier_party_type``,
	``courier_party``, ``courier_phone``. All ``None`` when no courier is assigned.

	*contacts* is a :func:`courier_contacts` result for a whole board; without
	it this looks the one courier up itself.
	"""
	getter = row.get if hasattr(row, "get") else lambda key: getattr(row, key, None)
	party = _clean(getter("custom_courier_party"))
	if not party:
		return {"courier": None, "courier_party_type": None, "courier_party": None, "courier_phone": None}
	party_type = SUPPLIER if _clean(getter("custom_courier_party_type")) == SUPPLIER else EMPLOYEE
	if contacts is None:
		contacts = courier_contacts([(party_type, party)])
	contact = contacts.get((party_type, party)) or {"name": party, "phone": ""}
	return {
		"courier": contact.get("name") or party,
		"courier_party_type": party_type,
		"courier_party": party,
		"courier_phone": contact.get("phone") or None,
	}
