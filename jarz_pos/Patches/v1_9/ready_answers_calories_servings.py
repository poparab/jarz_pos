"""Saved replies that still carry the outdated calories or a people-per-jar answer.

Some sites hold Ready Answers rows written before the 27-28 Nov 2026 facts:

* "Calories" listed old estimates for every flavour (Mango 310 / 405, Lotus
  named). Only Mango Cheesecake and Tiramisu may be stated now, with the new
  figures. The row gets the built-in "Calories" wording.
* "Sizes" said a Medium feeds one person and a Large one or two. The approved
  fact is servings (Medium 2, Large 3); people per jar stays closed.

A row is rewritten only while it still holds that outdated text, so a reply
staff have rewritten since is left alone. Re-runnable.
"""

import frappe

SETTINGS = "Jarz Chat Settings"

#: The outdated "Calories" reply named every flavour; these all appear in it.
OLD_CALORIES_MARKERS = ("310", "405", "Lotus")

#: ``(outdated line, approved line)`` inside the "Sizes" reply.
SIZES_LINES = [
	("الوسط 212 ML: يكفي فرد", "الوسط 212 ML: حصتين"),
	("الكبير 330 ML: لفرد بيحب الحلو أو اتنين يتقسموه", "الكبير 330 ML: 3 حصص"),
]


def _default(topic):
	from jarz_pos.services.chat_drafts import DEFAULT_READY_ANSWERS

	return next(r for r in DEFAULT_READY_ANSWERS if r["topic"] == topic)


def updated_row(row):
	"""``{field: value}`` to write on a Ready Answers *row*, or ``{}``. Pure."""
	topic = " ".join(str(row.get("topic") or "").split()).casefold()
	answer = str(row.get("answer") or "")
	if topic == "calories" and all(m in answer for m in OLD_CALORIES_MARKERS):
		new = _default("Calories")
		return {"answer": new["answer"], "when_to_use": new["when_to_use"]}
	if topic == "sizes" and any(old in answer for old, _new in SIZES_LINES):
		for old, new in SIZES_LINES:
			answer = answer.replace(old, new)
		return {"answer": answer}
	return {}


def execute():
	if not frappe.db.exists("DocType", SETTINGS):
		return
	field = frappe.get_meta(SETTINGS).get_field("ready_answers")
	if not field:
		return
	child = field.options
	rows = frappe.get_all(
		child,
		filters={"parent": SETTINGS, "parenttype": SETTINGS, "parentfield": "ready_answers"},
		fields=["name", "topic", "answer", "when_to_use"],
	)
	changed = []
	for row in rows:
		values = updated_row(row)
		if values:
			frappe.db.set_value(child, row["name"], values, update_modified=True)
			changed.append(row["topic"])
	if changed:
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		from jarz_pos.services.chat_settings import clear_draft_context_cache

		clear_draft_context_cache()
	print(f"ready_answers_calories_servings: rewrote {changed or 'nothing'}")
