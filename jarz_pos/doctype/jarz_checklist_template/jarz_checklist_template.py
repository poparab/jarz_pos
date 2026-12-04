# Copyright (c) 2026, Abdelrahman Mamdouh and contributors
# For license information, please see license.txt

"""A recurring checkpoint definition (feature ``checklists``).

The rules (period maths, who may do what) live in
``jarz_pos.services.checklists`` and are enforced by ``jarz_pos.api.checklists``,
the only intended writer. This controller keeps a template saved from Desk
well-formed: a title, a schedule that matches its frequency, a target.
"""

from __future__ import annotations

import frappe
from frappe.model.document import Document
from frappe.utils import flt

from jarz_pos.services import checklists as cl


class JarzChecklistTemplate(Document):
	def validate(self):
		# A blank Float is stored as 0: infer "has a bound" from a non-zero value
		# typed in Desk; the API sets the flags explicitly.
		self.has_reading_min = 1 if (self.has_reading_min or flt(self.reading_min)) else 0
		self.has_reading_max = 1 if (self.has_reading_max or flt(self.reading_max)) else 0
		self.title = " ".join(str(self.title or "").split())[: cl.TITLE_MAX_LENGTH]
		if not self.created_by_user:
			self.created_by_user = frappe.session.user
		error = cl.template_error(
			{
				"title": self.title,
				"frequency": self.frequency,
				"weekdays": self.weekdays,
				"weekday": self.weekday,
				"month_day": self.month_day,
				"once_date": self.once_date,
				"target_type": self.target_type,
				"locations": [r.location for r in self.get("locations") or []],
				"users": [r.user for r in self.get("users") or []],
				"response_type": self.response_type,
				"reading_min": cl.bound(self.reading_min, self.has_reading_min),
				"reading_max": cl.bound(self.reading_max, self.has_reading_max),
			}
		)
		if error:
			frappe.throw(frappe._(error))

	def on_update(self):
		# Keep the open items in step with the edit (delete + regenerate on a
		# schedule / target / activation change, refresh on a text-only edit).
		# Runs for Desk saves and for api.checklists alike; never blocks a save.
		try:
			cl.sync_items_after_save(self, self.get_doc_before_save())
		except Exception:
			frappe.log_error(frappe.get_traceback(), "checklists: item sync after template save failed")
