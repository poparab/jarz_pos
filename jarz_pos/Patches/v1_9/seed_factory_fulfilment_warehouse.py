"""Point Jarz POS Settings.factory_fulfilment_warehouse at ``Finished Goods - J`` once.

WHY a patch: a Single ignores the defaults of a field added after it was first
saved, so the new "Factory Finished-Goods Store" link lands empty on every
existing site and the "Ship from factory" switch would stay off until somebody
found the setting. The owner chose that store (2026-12-10), so seed it, but only
when the warehouse really exists, is a usable leaf and the field is still empty:
an operator's own choice (or a deliberate blank after this ran) is never
overwritten, because a patch runs once.
"""

import frappe

SETTINGS = "Jarz POS Settings"
FIELD = "factory_fulfilment_warehouse"
WAREHOUSE = "Finished Goods - J"


def execute():
	if not frappe.db.exists("DocType", SETTINGS):
		return
	if not frappe.get_meta(SETTINGS).has_field(FIELD):
		return
	current = frappe.db.get_single_value(SETTINGS, FIELD)
	if str(current or "").strip():
		return
	row = frappe.db.get_value("Warehouse", WAREHOUSE, ["is_group", "disabled"], as_dict=True)
	if not row or int(row.get("is_group") or 0) or int(row.get("disabled") or 0):
		return
	frappe.db.set_single_value(SETTINGS, FIELD, WAREHOUSE)
