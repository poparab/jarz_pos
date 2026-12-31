from frappe.model.document import Document


class JarzFactoryHoldRelease(Document):
	"""One flavour of one factory order, held only up to ``keep_qty`` jars.

	Written only by ``services.factory_holds``. No row means the jars stay on the
	factory shelf for the order, which is the default.
	"""
