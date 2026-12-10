"""Ship from factory: everything the app needs, so nothing needs Frappe Desk.

``/api/method/jarz_pos.api.factory_fulfilment.get_factory_fulfilment_config``
``/api/method/jarz_pos.api.factory_fulfilment.set_factory_fulfilment_warehouse``

The app shows the "Ship from factory" switch on a B2B Supply cart only when
``enabled and allowed``. The server re-checks both on ``create_pos_invoice``;
this endpoint only spares the cashier a switch that would be refused. A JARZ
Manager also picks the factory store here (owner: manageable from the app).
"""

from __future__ import annotations

import frappe

from jarz_pos.services import factory_fulfilment as _factory


@frappe.whitelist()
def get_factory_fulfilment_config() -> dict:
	"""The switch's state for the caller.

	``{"enabled": bool, "warehouse": str | None, "allowed": bool,
	"can_configure": bool, "warehouse_options": [{"name", "warehouse_name"}]}``

	``enabled``: the setting names a store that exists, is enabled and is not a
	group. ``warehouse`` is that store (None when not enabled, so the app never
	labels a switch with a store it cannot use). ``allowed``: the caller holds a
	manager role or B2B Sales Rep. ``can_configure``: JARZ Manager / System
	Manager / Administrator; ``warehouse_options`` (enabled leaf warehouses of the
	default company) is filled only for them, empty otherwise. Never raises; any
	failure reads as off.
	"""
	warehouse = _factory.get_factory_warehouse()
	try:
		enabled = bool(warehouse) and _factory.warehouse_problem(warehouse, _factory.default_company()) is None
	except Exception:
		enabled = False
	can_configure = _factory.can_configure_factory_fulfilment()
	return {
		"enabled": enabled,
		"warehouse": warehouse if enabled else None,
		"allowed": _factory.can_use_factory_fulfilment(),
		"can_configure": can_configure,
		"warehouse_options": _factory.warehouse_options() if can_configure else [],
	}


@frappe.whitelist(methods=["POST"])
def set_factory_fulfilment_warehouse(warehouse: str | None = None) -> dict:
	"""Point "Ship from factory" at ``warehouse`` (empty turns it off); returns the new config.

	JARZ Manager / System Manager / Administrator only. Refused while booked,
	undispatched factory orders still carry the current store.
	"""
	_factory.set_factory_warehouse(warehouse)
	return get_factory_fulfilment_config()
