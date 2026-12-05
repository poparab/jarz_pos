"""An employee's own request for days off (feature ``staff-app``).

Filed from the Jarz Staff app through ``jarz_pos.api.staff.request_day_off`` and
decided by a JARZ Manager. Approval writes the roster: one
``Jarz Roster Day Off`` per day via ``services.roster.set_day_off``.

Desk access is System Manager only, like the other management DocTypes; the
API writes with ``ignore_permissions`` after the rule checks in
``jarz_pos.services.staff_self_service``.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate


class JarzDayOffRequest(Document):
	def validate(self):
		if self.from_date and self.to_date and getdate(self.to_date) < getdate(self.from_date):
			frappe.throw(_("To Date cannot be before From Date."))
