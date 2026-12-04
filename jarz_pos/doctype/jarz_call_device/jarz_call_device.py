"""One phone that runs the POS app, and what its call tracking is doing.

Written only by ``jarz_pos.api.order_calls.report_call_device`` (a heartbeat the
app sends), so managers can see why a branch login is not uploading calls.
"""

from __future__ import annotations

from frappe.model.document import Document


class JarzCallDevice(Document):
	pass
