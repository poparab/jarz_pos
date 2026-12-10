"""Factory Desk setup (feature factory-desk, owner 2026-12-10).

1. ``POS Profile.custom_profile_type``. The fixture defines it, but fixtures sync
   at the very END of a migrate, after this post_model_sync patch, so the patch
   creates the field itself (same record name as the fixture, so the later sync
   updates it rather than colliding).
2. Every existing profile becomes ``Branch``. The column default would fill new
   rows, but an existing row can come back empty (a column added without its
   default on some backends, or a restore from before the field), and an empty
   type must never be read as anything but a branch. Raw SQL so ``modified``
   stays untouched and nobody's open form turns stale.
3. ``services.factory_desk.ensure_factory_desk``: the disabled "Factory Desk"
   profile on the factory store and its "Factory Desk" cash till. Create-only;
   also re-run by an after_migrate hook, so a site whose factory store is set
   later still gets its desk on the next migrate.

``Jarz POS Settings.factory_desk_enabled`` needs no seeding: a Single ignores a
new field's default, but this one's default is off, and an unsaved Check reads
as off (``services.factory_desk.setting_on``).
"""

import frappe


def execute():
	from jarz_pos.services import factory_desk
	from jarz_pos.utils import branches

	factory_desk.ensure_profile_type_field()
	try:
		has_column = bool(frappe.db.has_column("POS Profile", branches.PROFILE_TYPE_FIELD))
	except Exception:
		has_column = False
	if has_column:
		frappe.db.sql(
			"""UPDATE `tabPOS Profile` SET `custom_profile_type` = %s
			WHERE IFNULL(`custom_profile_type`, '') = ''""",
			(branches.TYPE_BRANCH,),
		)
	branches.clear_cache()
	factory_desk.ensure_factory_desk()
