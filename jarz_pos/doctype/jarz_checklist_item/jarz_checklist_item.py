# Copyright (c) 2026, Abdelrahman Mamdouh and contributors
# For license information, please see license.txt

"""One occurrence of a checklist template for one target in one period.

Written only by ``jarz_pos.services.checklists`` (generation, deterministic
``CHI-<md5>`` name so concurrent generators cannot double-insert) and
``jarz_pos.api.checklists`` (completion). Nothing to enforce here.
"""

from frappe.model.document import Document


class JarzChecklistItem(Document):
	pass
