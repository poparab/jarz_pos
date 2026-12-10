"""Ship from factory: everything the app needs, so nothing needs Frappe Desk.

``/api/method/jarz_pos.api.factory_fulfilment.get_factory_fulfilment_config``
``/api/method/jarz_pos.api.factory_fulfilment.set_factory_fulfilment_warehouse``
``/api/method/jarz_pos.api.factory_fulfilment.set_factory_desk_enabled``

The app shows the "Ship from factory" switch on a B2B Supply cart only when
``enabled and allowed``. The server re-checks both on ``create_pos_invoice``;
this endpoint only spares the cashier a switch that would be refused. A JARZ
Manager also picks the factory store here (owner: manageable from the app).

Factory Desk (feature factory-desk): the same config carries the desk's state,
and a JARZ Manager switches the desk on and off here.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import factory_desk as _desk
from jarz_pos.services import factory_fulfilment as _factory


@frappe.whitelist()
def get_factory_fulfilment_config() -> dict:
	"""The switch's state for the caller.

	``{"enabled": bool, "warehouse": str | None, "allowed": bool,
	"can_configure": bool, "warehouse_options": [{"name", "warehouse_name"}],
	"desk_enabled": bool, "desk_profile": str | None, "desk_member": bool}``

	``enabled``: the setting names a store that exists, is enabled and is not a
	group. ``warehouse`` is that store (None when not enabled, so the app never
	labels a switch with a store it cannot use). ``allowed``: the caller holds a
	manager role or B2B Sales Rep. ``can_configure``: JARZ Manager / System
	Manager / Administrator; ``warehouse_options`` (enabled leaf warehouses of the
	default company) is filled only for them, empty otherwise. Never raises; any
	failure reads as off.

	``desk_enabled``: the Factory Desk switch is on and its profile is enabled.
	``desk_profile``: the desk to book on (None while off). ``desk_member``: the
	caller would pass the desk's branch guard (a member, or Administrator). When
	``desk_enabled`` the app hides the phase-1 switch on branches: the server
	refuses it there for new orders.
	"""
	warehouse = _factory.get_factory_warehouse()
	try:
		enabled = bool(warehouse) and _factory.warehouse_problem(warehouse, _factory.default_company()) is None
	except Exception:
		enabled = False
	can_configure = _factory.can_configure_factory_fulfilment()
	try:
		desk = _desk.config_keys()
	except Exception:
		desk = {"desk_enabled": False, "desk_profile": None, "desk_member": False}
	return {
		"enabled": enabled,
		"warehouse": warehouse if enabled else None,
		"allowed": _factory.can_use_factory_fulfilment(),
		"can_configure": can_configure,
		"warehouse_options": _factory.warehouse_options() if can_configure else [],
		**desk,
	}


@frappe.whitelist(methods=["POST"])
def set_factory_fulfilment_warehouse(warehouse: str | None = None) -> dict:
	"""Point "Ship from factory" at ``warehouse`` (empty turns it off); returns the new config.

	JARZ Manager / System Manager / Administrator only. Refused while booked,
	undispatched factory orders still carry the current store.
	"""
	_factory.set_factory_warehouse(warehouse)
	return get_factory_fulfilment_config()


@frappe.whitelist(methods=["POST"])
def set_factory_desk_enabled(enabled: Any = None) -> dict:
	"""Switch the Factory Desk on or off; returns the new config.

	JARZ Manager / System Manager / Administrator only. Switching off is refused
	while desk orders have not gone Out for Delivery yet (the message names how
	many). Every change leaves an Info comment on Jarz POS Settings.
	"""
	_desk.set_desk_enabled(enabled)
	return get_factory_fulfilment_config()
