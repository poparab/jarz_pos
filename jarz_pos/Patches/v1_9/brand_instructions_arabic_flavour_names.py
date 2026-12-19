"""Brand instructions: flavour names in Arabic script in Arabic replies (owner, 19 Dec 2026).

``brand_instructions_english_flavour_names`` (28 Nov 2026) rewrote a sentence of the
brand instructions to say "still write flavour names in English script". The owner
now wants the opposite: an Arabic reply says every flavour in Arabic. The sentence
that patch wrote is rewritten, and only while it still reads exactly as it did, so
an instruction staff have changed since is left alone. Re-runnable.
"""

import frappe

from jarz_pos.Patches.v1_9.brand_instructions_english_flavour_names import FIELD, NEW, SETTINGS

OLD = NEW
REPLACEMENT = (
	"write flavour names in Arabic script (بلوبيري، فراولة، مانجو، تيراميسو، بيستاشيو، مولتن كيك، "
	"ريد فيلفت، شوكولاتة بندق، تشيز كيك), never «نوتيلا»; in English replies write the English names; sizes "
	"are وسط / كبير"
)


def updated_instructions(text):
	"""*text* with the English-script sentence rewritten, or ``None`` when it is not there. Pure."""
	text = str(text or "")
	return text.replace(OLD, REPLACEMENT) if OLD in text else None


def execute():
	if not frappe.db.exists("DocType", SETTINGS):
		return
	if not frappe.get_meta(SETTINGS).get_field(FIELD):
		return
	new = updated_instructions(frappe.db.get_single_value(SETTINGS, FIELD))
	if new is None:
		print("brand_instructions_arabic_flavour_names: nothing to rewrite")
		return
	frappe.db.set_single_value(SETTINGS, FIELD, new)
	frappe.clear_document_cache(SETTINGS, SETTINGS)
	from jarz_pos.services.chat_settings import clear_draft_context_cache

	clear_draft_context_cache()
	print("brand_instructions_arabic_flavour_names: rewrote the flavour-name sentence")
