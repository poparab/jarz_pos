"""Repoint Sales Invoice.custom_fulfilment_warehouse from Link to Small Text.

WHY: ``tabSales Invoice`` sits at InnoDB's 65,535-byte row limit (memory
sales-invoice-at-mariadb-row-limit), so the first release of this field as a
``Link`` (varchar 140) failed on staging with MariaDB 1118 during migrate. The
field is now ``Small Text`` (a TEXT column, stored off-row); the warehouse is
validated in ``services/factory_fulfilment`` instead of by Link integrity.

A failed migrate can leave the Custom Field row behind as ``Link``. Fixture sync
and ``Custom Field`` updates would then keep retrying the same varchar ALTER, so
this runs BEFORE model sync and fixes the row in place. It touches only the
Custom Field record (never the table): the ALTER that failed added no column,
and the fixture sync that follows adds the TEXT column.
"""

import frappe

NAME = "Sales Invoice-custom_fulfilment_warehouse"


def execute():
	if not frappe.db.exists("Custom Field", NAME):
		return
	fieldtype = frappe.db.get_value("Custom Field", NAME, "fieldtype")
	if fieldtype == "Small Text":
		return
	frappe.db.set_value(
		"Custom Field",
		NAME,
		{"fieldtype": "Small Text", "options": ""},
		update_modified=False,
	)
	frappe.clear_cache(doctype="Sales Invoice")
