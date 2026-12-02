"""Create the ``JARZ Side Tester`` Role (Feature: handover-one-side).

A holder may switch the Stock Transfer screen to act as ONE handover side (the
factory or a single branch) through ``act_as``. The role is created here with
desk access and assigned to nobody: the owner grants it in Desk. Idempotent.
"""

import frappe

from jarz_pos.constants import ROLES


def execute():
	role = ROLES.JARZ_SIDE_TESTER
	if frappe.db.exists("Role", role):
		return
	frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1, "disabled": 0}).insert(
		ignore_permissions=True
	)
