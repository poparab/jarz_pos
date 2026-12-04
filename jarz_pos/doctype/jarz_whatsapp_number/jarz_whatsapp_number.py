"""An extra WhatsApp Business number (one per branch) the chat inbox talks through.

The main number lives in Jarz Chat Settings and is never a row here. A row is
created by hand, or automatically by ``jarz_pos.services.chat_wa_accounts`` the
first time Meta's webhook names an unknown ``phone_number_id``.
"""

import frappe
from frappe import _
from frappe.model.document import Document


class JarzWhatsAppNumber(Document):
	def validate(self):
		pid = str(self.phone_number_id or "").strip()
		if not pid.isdigit():
			frappe.throw(_("Phone Number ID must be digits only."))
		self.phone_number_id = pid
		from jarz_pos.services.chat_settings import get_chat_settings

		main = str(get_chat_settings(refresh=True).get("whatsapp_phone_number_id") or "").strip()
		if main and pid == main:
			frappe.throw(_("This is the main number's id. Set the main number in Jarz Chat Settings."))

	def on_update(self):
		from jarz_pos.services import chat_wa_accounts

		chat_wa_accounts.clear_cache()
		if self.has_value_changed("pos_profile") and frappe.db.has_column(
			"Jarz Chat Conversation", "business_pos_profile"
		):
			# Chats keep the branch they were opened under; re-point them in one statement.
			frappe.db.sql(
				"update `tabJarz Chat Conversation` set business_pos_profile = %s where business_number = %s",
				(self.pos_profile or None, self.name),
			)

	def on_trash(self):
		if frappe.db.exists("Jarz Chat Conversation", {"business_number": self.name}):
			frappe.throw(_("Conversations use this number. Disable it instead of deleting it."))
