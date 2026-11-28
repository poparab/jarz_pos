"""Brand instructions: flavour names in English script (owner, 28 Nov 2026).

Jarz Chat Settings' brand instructions told the model to write flavours "the
Egyptian way" in Arabic replies (بلوبيري، مانجا، لوتس ...). The system prompt
now says flavour names are always written in English script, and the Lotus name
is blocked. Only that sentence is rewritten, and only while it still reads as
it did, so an instruction staff have rewritten since is left alone. Re-runnable.
"""

import frappe

SETTINGS = "Jarz Chat Settings"
FIELD = "brand_instructions"

OLD = (
	"write flavours the Egyptian way (بلوبيري، فراولة، لوتس، مانجا، تيراميسو، فستق، مولتن، ريد فيلفت، "
	"شوكلاته بندق، تشيز كيك) and sizes وسط / كبير"
)
NEW = (
	"still write flavour names in English script (Blueberry, Strawberry, Mango, Tiramisu, Pistachio, "
	"Molten Cake, Red Velvet, Chocolate Hazelnut, Cheesecake), never «مانجا» or «التيراميسو»; sizes "
	"are وسط / كبير"
)


def updated_instructions(text):
	"""*text* with the old flavour sentence rewritten, or ``None`` when it is not there. Pure."""
	text = str(text or "")
	return text.replace(OLD, NEW) if OLD in text else None


def execute():
	if not frappe.db.exists("DocType", SETTINGS):
		return
	if not frappe.get_meta(SETTINGS).get_field(FIELD):
		return
	new = updated_instructions(frappe.db.get_single_value(SETTINGS, FIELD))
	if new is None:
		print("brand_instructions_english_flavour_names: nothing to rewrite")
		return
	frappe.db.set_single_value(SETTINGS, FIELD, new)
	frappe.clear_document_cache(SETTINGS, SETTINGS)
	from jarz_pos.services.chat_settings import clear_draft_context_cache

	clear_draft_context_cache()
	print("brand_instructions_english_flavour_names: rewrote the flavour-name sentence")
