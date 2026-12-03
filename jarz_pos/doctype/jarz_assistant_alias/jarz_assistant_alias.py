"""A learned phrase-to-item alias for the staff assistant.

``source_text`` is stored normalised (lower-case, single spaces, stripped) by the
assistant service, which is the only writer.
"""

from frappe.model.document import Document


class JarzAssistantAlias(Document):
	pass
