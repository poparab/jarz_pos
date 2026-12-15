# Copyright (c) 2026, Abdelrahman Mamdouh and contributors
# For license information, please see license.txt

"""A label a Task Board card can carry ("Hot chocolate launch", "Purchasing").

Who may create / rename / recolour / disable a tag is enforced by
``jarz_pos.api.tasks.save_tag``; this controller only keeps the record tidy.
"""

import re

import frappe
from frappe.model.document import Document

DEFAULT_COLOR = "#6B7280"
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


class JarzTaskTag(Document):
	def validate(self):
		self.tag_name = " ".join(str(self.tag_name or "").split())
		if not self.tag_name:
			frappe.throw(frappe._("Tag name is required"))
		color = str(self.color or "").strip()
		self.color = color.upper() if _HEX.match(color) else DEFAULT_COLOR
