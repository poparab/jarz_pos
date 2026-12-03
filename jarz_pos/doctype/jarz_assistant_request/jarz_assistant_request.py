"""One staff assistant request: the input, the AI draft, and what it became.

The assistant API (``jarz_pos.api.assistant``) is the only writer; staff reach
their own rows only through it.
"""

from frappe.model.document import Document


class JarzAssistantRequest(Document):
	pass
