"""Custom fields for courier remote check-out (idempotent, after_migrate).

``Employee.custom_checkout_anywhere``  -- a flagged employee's Check Out is
accepted outside every geofence (a courier ends the day wherever the last
delivery was). Check In is never widened by it.
``Employee Checkin.custom_remote_checkout`` / ``custom_checkout_distance_m`` --
what the geofence measured, written only for a flagged employee's Check Out.

Same mechanism as ``checkin_device_setup``: one ``create_custom_fields`` call per
field, failures logged and never raised, safe on a bench without HRMS.
"""

from __future__ import annotations

from jarz_pos.setup.roster_setup import _ensure_fields


def ensure_staff_checkin_fields() -> dict[str, list[str]]:
	log: dict[str, list[str]] = {"created": [], "existing": []}

	_ensure_fields(
		"Employee",
		[
			{
				"fieldname": "custom_checkout_anywhere",
				"label": "May Check Out Anywhere",
				"fieldtype": "Check",
				"insert_after": "custom_checkin_any_branch",
				"description": (
					"Couriers: a Check Out is accepted outside every branch radius, and flagged as a "
					"remote check-out with the measured distance. Check In is still geofenced."
				),
			},
		],
		log,
	)

	_ensure_fields(
		"Employee Checkin",
		[
			{
				"fieldname": "custom_remote_checkout",
				"label": "Remote Check Out",
				"fieldtype": "Check",
				"insert_after": "custom_log_type_note",
				"read_only": 1,
				"in_list_view": 1,
				"description": "Check Out accepted outside the branch radius (employee may check out anywhere).",
			},
			{
				"fieldname": "custom_checkout_distance_m",
				"label": "Check Out Distance (m)",
				"fieldtype": "Float",
				"insert_after": "custom_remote_checkout",
				"read_only": 1,
				"precision": "1",
				"description": "Metres from the rostered branch (or the nearest one) at the moment of Check Out.",
			},
		],
		log,
	)
	return log
