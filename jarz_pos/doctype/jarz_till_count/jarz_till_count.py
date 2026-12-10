"""Jarz Till Count -- a weekly count of a till that has no shift (the Factory Desk).

A branch drawer is counted at every shift close. The Factory Desk has no shift
(owner, 2026-12-10), so its till is counted here instead, from the app
(``api/factory_desk.record_desk_till_count``). The record keeps what the books
expected, what was counted and the difference; the difference itself is booked
by ONE Journal Entry against Cash Over/Short, linked in ``journal_entry``. A
plain (not submittable) record with a JE link, like Branch Weekly Count: the
money lives in the Journal Entry, so there is nothing here to submit or cancel.
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

DEFAULT_NAMING_SERIES = "JTC-.#####"


class JarzTillCount(Document):
	def before_insert(self):
		if not self.naming_series:
			self.naming_series = DEFAULT_NAMING_SERIES

	def validate(self):
		if not self.posting_date:
			self.posting_date = frappe.utils.today()
		if frappe.utils.flt(self.counted_amount) < 0:
			frappe.throw(_("The counted cash cannot be negative."))
		# The difference is derived, never typed: a stored figure that disagrees
		# with its own expected/counted pair would misstate the Journal Entry.
		self.difference = frappe.utils.flt(
			frappe.utils.flt(self.counted_amount) - frappe.utils.flt(self.expected_amount), 2
		)
