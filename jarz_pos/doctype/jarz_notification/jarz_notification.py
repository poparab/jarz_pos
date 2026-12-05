import frappe
from frappe.model.document import Document


class JarzNotification(Document):
	"""One push a user was sent. Written by services.notification_history only."""


def on_doctype_update():
	# Every history read is "this user, newest first": the composite index
	# serves the filter and the ordering together.
	try:
		frappe.db.add_index("Jarz Notification", ["user", "sent_at"])
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Jarz Notification index")
