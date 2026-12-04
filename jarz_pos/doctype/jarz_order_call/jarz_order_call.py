"""One phone call between staff and the customer of a delivery order.

Created only by ``jarz_pos.api.order_calls.log_order_calls`` (the POS app reads
the phone's call log and reports it). It answers one question: did staff call
the customer before the order was dispatched?
"""

from __future__ import annotations

from frappe.model.document import Document


class JarzOrderCall(Document):
	pass
