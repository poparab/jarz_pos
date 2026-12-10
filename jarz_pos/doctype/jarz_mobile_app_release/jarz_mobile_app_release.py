from __future__ import annotations

from frappe.model.document import Document  # type: ignore[import]


class JarzMobileAppRelease(Document):
	"""Per-app update floor for the Staff, Studio and Courier Android apps.

	One row per app (named by ``app``). No row means that app is ungated. The
	POS app keeps its floor on Jarz POS Settings and is not represented here.
	Rows are written by ``jarz_pos.api.app_release.publish_android_release``.
	"""
