"""Jarz Label Swap -- a record-only log of our label wasted by a customer-label swap.

A branch peeled OUR label off a finished jar and put the customer's on.  Stock
is already right (the BOM consumed our label), so this posts no Stock Entry and
no GL: it only counts the waste (qty, value).
"""

from __future__ import annotations

import frappe
from frappe import _
from frappe.model.document import Document

DEFAULT_NAMING_SERIES = "JLSW-.#####"


class JarzLabelSwap(Document):
	def before_insert(self):
		if not self.naming_series:
			self.naming_series = DEFAULT_NAMING_SERIES

	def validate(self):
		if not self.posting_date:
			self.posting_date = frappe.utils.today()
		if int(self.qty or 0) <= 0:
			frappe.throw(_("Qty must be greater than zero."))
		if frappe.utils.getdate(self.posting_date) > frappe.utils.getdate(frappe.utils.today()):
			frappe.throw(_("Posting Date cannot be in the future."))
