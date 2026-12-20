"""A learned phrase-to-item alias for the staff assistant.

``source_text`` is stored normalised (lower-case, Arabic letter variants folded, single spaces, stripped) by the
assistant service, which is the only writer. A row of kind ``supplier`` maps a supplier's wording on a bill to the
``supplier`` link and has no item.
"""

import frappe
from frappe import _
from frappe.model.document import Document


class JarzAssistantAlias(Document):
	def validate(self):
		if self.kind == "supplier":
			if not self.supplier:
				frappe.throw(_("A supplier alias needs the supplier"))
		elif not self.item_code:
			frappe.throw(_("Item Code is required"))
