"""Manager endpoints for courier route optimisation.

Thin transport only: the planning lives in
:mod:`jarz_pos.services.delivery_routing` (I/O) and
:mod:`jarz_pos.services.delivery_route_solver` (pure).

Who may call
------------
The same people who can watch the live courier map (``jarz_courier``'s
``COURIER_MAP_VIEWER``): ``ROLES.LINE_MANAGER_TIER`` here carries exactly that
membership (Administrator, System Manager, JARZ Manager and both spellings of the
line-manager role). A courier sees their own route through
``jarz_courier.api.run.get_my_run``, never through this module -- reading another
courier's position-anchored ETAs is a supervisor action. Branch scoping is the
live map's too: the caller's POS Profiles, never widened.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _

from jarz_pos.constants import ROLES
from jarz_pos.services import delivery_routing
from jarz_pos.utils import access_control

_PARTY_TYPES = ("Employee", "Supplier")


def _ensure_manager() -> None:
	roles = {str(role or "").strip() for role in frappe.get_roles(frappe.session.user)}
	if roles.isdisjoint(ROLES.LINE_MANAGER_TIER):
		frappe.throw(_("Only a manager can view courier routes"), frappe.PermissionError)


@frappe.whitelist(allow_guest=False)
def get_courier_route(party_type: str, party: str) -> dict[str, Any]:
	"""The optimised round and per-order arrival times for one courier's orders in hand."""
	_ensure_manager()
	party_type = str(party_type or "").strip()
	party = str(party or "").strip()
	if party_type not in _PARTY_TYPES or not party:
		frappe.throw(_("A courier party type and party are required"))
	try:
		branches = list(access_control.get_user_pos_profiles() or [])
		route = delivery_routing.plan_courier_route(party_type, party, branches)
		return {"success": True, "route": route}
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "courier route failed")
		return {"success": False, "error": str(exc)}


@frappe.whitelist(allow_guest=False)
def suggest_courier(invoice_id: str, branch: str | None = None) -> dict[str, Any]:
	"""Rank the couriers who could take this order, cheapest added round first."""
	_ensure_manager()
	name = str(invoice_id or "").strip()
	if not name:
		frappe.throw(_("Invoice is required"))
	try:
		row = _load_invoice(name)
		access_control.ensure_profile_scoped_invoice_access(row, action_label="ranking couriers")
		resolved = str(branch or "").strip() or access_control.get_invoice_branch(row)
		if not resolved:
			frappe.throw(_("This order has no branch"))
		allowed = set(access_control.get_user_pos_profiles() or [])
		if resolved not in allowed:
			frappe.throw(_("You are not assigned to branch {0}").format(resolved), frappe.PermissionError)
		payload = delivery_routing.suggest_for_invoice(row, resolved)
		return {"success": True, **payload}
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "courier suggestion failed")
		return {"success": False, "error": str(exc)}


def _load_invoice(name: str) -> dict[str, Any]:
	from jarz_pos.services import tracking

	fields = [
		"name",
		"docstatus",
		"shipping_address_name",
		"customer_address",
		"custom_kanban_profile",
		"pos_profile",
		*tracking._slot_fields_present(),
	]
	rows = frappe.get_all("Sales Invoice", filters={"name": name}, fields=fields, limit_page_length=1)
	if not rows:
		frappe.throw(_("Sales Invoice {0} not found").format(name))
	return rows[0]


def _parse_invoice_list(invoices: Any) -> list[str]:
	if isinstance(invoices, str):
		text = invoices.strip()
		if not text:
			return []
		try:
			invoices = json.loads(text)
		except ValueError:
			frappe.throw(_("The new order must be a list of invoices"))
	if not isinstance(invoices, list | tuple):
		frappe.throw(_("The new order must be a list of invoices"))
	return [str(name or "").strip() for name in invoices if str(name or "").strip()]


def _courier_args(party_type: str, party: str) -> tuple[str, str]:
	party_type = str(party_type or "").strip()
	party = str(party or "").strip()
	if party_type not in _PARTY_TYPES or not party:
		frappe.throw(_("A courier party type and party are required"))
	return party_type, party


@frappe.whitelist(allow_guest=False, methods=["POST"])
def set_courier_stop_order(party_type: str, party: str, invoices: Any) -> dict[str, Any]:
	"""A manager puts a courier's stops in their own order (locked until reset).

	``invoices``: the courier's Out-for-Delivery orders, every one, in the wanted
	order (JSON list). Scoped to the caller's branches like the live map.
	"""
	_ensure_manager()
	party_type, party = _courier_args(party_type, party)
	wanted = _parse_invoice_list(invoices)
	if not wanted:
		frappe.throw(_("Send the orders in the new order, or reset to the automatic order"))
	branches = list(access_control.get_user_pos_profiles() or [])
	route = delivery_routing.set_manual_stop_order(party_type, party, wanted, branches)
	frappe.db.commit()
	return {"success": True, "route": route}


@frappe.whitelist(allow_guest=False, methods=["POST"])
def reset_courier_stop_order(party_type: str, party: str) -> dict[str, Any]:
	"""Hand a courier's stop order back to the route planner."""
	_ensure_manager()
	party_type, party = _courier_args(party_type, party)
	branches = list(access_control.get_user_pos_profiles() or [])
	route = delivery_routing.set_manual_stop_order(party_type, party, [], branches)
	frappe.db.commit()
	return {"success": True, "route": route}
