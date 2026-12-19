"""Brand Facts approved 19 Dec 2026: calories for the other flavours, net weight per jar.

The owner approved recipe-based figures (BOM calculation, about +-10-15%, not a lab
test) for the chat AI to give customers:

* "Calories per jar: <flavour>" for Blueberry Cheesecake, Strawberry Cheesecake,
  Chocolate Hazelnut, Pistachio, Red Velvet and Molten Cake (Mango and Tiramisu are
  already approved and are not touched);
* "Net weight per jar": the net dessert weight of each jar, and nothing else in grams.

The On Hold row "Nutrition beyond the approved calories ..." is renamed in place
(it keeps its status and history) to what stays closed: protein, fat, sugar
numbers and health benefits. Nothing else in the table is touched. Re-runnable:
the renamed row is found by its new topic, an inserted row by its topic.

``chat_drafts.DEFAULT_FACTS`` / ``DEFAULT_NOT_APPROVED`` carry the same rows; a
test pins them to :func:`apply` over the earlier patches.
"""

import frappe

DOCTYPE = "Jarz Brand Fact"
SOURCE = "Recipe calculation (BOM), approved by Abdelrahman 19 Dec 2026"
APPROVED_ON = "2026-12-19"
REVIEWED = "2026-12-19"
_NEVER = (
	'[plain figures only; never "low calorie", «قليل السعرات», "light", "diet", "guilt-free", '
	"a comparison, a weight or body frame]"
)

#: ``(old topic, new topic, notes)``: the held row, narrowed once more.
NARROWED = [
	(
		"Nutrition beyond the approved calories (other flavours' calories, protein, sugar numbers, health benefits)",
		"Nutrition beyond calories and net weight (protein, fat, sugar numbers, health benefits)",
		"Calories per jar (every flavour) and the net weight per jar are approved (own rows, recipe "
		"calculation, 19 Dec 2026). Protein, fat and sugar numbers and any health benefit stay "
		"closed: a team member confirms. Never «قليل السعرات» / low calorie.",
	),
]


def _half_up(value):
	return int(value + 0.5)


def _calorie_fact(topic, name_ar, name_en, medium, large):
	m_each, l_each = _half_up(medium / 2), _half_up(large / 3)
	return {
		"topic": f"Calories per jar: {topic}",
		"category": "Allergens and nutrition",
		"status": "Approved",
		"fact_ar": f"{name_ar}: الوسط {medium} سعر حراري، يعني حصتين، كل حصة {m_each}. "
		f"والكبير {large} سعر حراري، يعني 3 حصص، كل حصة {l_each}",
		"fact_en": f"{name_en}: Medium {medium} kcal (2 servings, {m_each} kcal each), Large {large} kcal "
		f"(3 servings, {l_each} kcal each) " + _NEVER,
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": APPROVED_ON,
		"last_reviewed": REVIEWED,
		"notes": "Recipe-based estimate (about +-10-15%, not a lab test). Per jar = calories per "
		"serving x servings.",
	}


NEW_FACTS = [
	_calorie_fact("Blueberry Cheesecake", "بلوبيري", "Blueberry Cheesecake", 515, 760),
	_calorie_fact("Strawberry Cheesecake", "فراولة", "Strawberry Cheesecake", 515, 760),
	_calorie_fact("Chocolate Hazelnut", "شوكولاتة بندق", "Chocolate Hazelnut", 620, 900),
	_calorie_fact("Pistachio", "بيستاشيو", "Pistachio", 630, 910),
	_calorie_fact("Red Velvet", "ريد فيلفت", "Red Velvet", 470, 700),
	_calorie_fact("Molten Cake", "مولتن كيك", "Molten Cake", 485, 730),
	{
		"topic": "Net weight per jar",
		"category": "Sizes",
		"status": "Approved",
		"fact_ar": "الوزن الصافي: الوسط 159 جرام والكبير 234 جرام، ما عدا مانجو 145 و204 جرام، "
		"تيراميسو 121 و170 جرام، ومولتن كيك 120 و180 جرام",
		"fact_en": "Net weight: Medium 159 g, Large 234 g; Mango 145 g / 204 g, Tiramisu 121 g / 170 g, "
		"Molten Cake 120 g / 180 g [net dessert weight only; never a weight or body-frame claim, "
		"never per-layer grams]",
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": APPROVED_ON,
		"last_reviewed": REVIEWED,
		"notes": "Recipe-based net weight of the dessert in the jar, not including the glass.",
	},
]


def apply(rows):
	"""*rows* (Brand Fact dicts) as this patch leaves them: held topic renamed, new rows last. Pure."""
	renames = {old: (new, notes) for old, new, notes in NARROWED}
	out = []
	for row in rows:
		if row.get("topic") in renames:
			new, notes = renames[row["topic"]]
			row = {**row, "topic": new, "notes": notes, "source": SOURCE}
		out.append(row)
	topics = {r.get("topic") for r in out}
	return out + [dict(r) for r in NEW_FACTS if r["topic"] not in topics]


def execute():
	if not frappe.db.exists("DocType", DOCTYPE):
		return
	changed = 0
	for old, new, notes in NARROWED:
		name = frappe.db.get_value(DOCTYPE, {"topic": old}, "name")
		if not name or frappe.db.exists(DOCTYPE, {"topic": new}):
			continue
		doc = frappe.get_doc(DOCTYPE, name)
		doc.topic = new
		doc.notes = notes
		doc.source = SOURCE
		doc.last_reviewed = REVIEWED
		doc.save(ignore_permissions=True)
		changed += 1
	for row in NEW_FACTS:
		if frappe.db.exists(DOCTYPE, {"topic": row["topic"]}):
			continue
		frappe.get_doc({"doctype": DOCTYPE, **row}).insert(ignore_permissions=True)
		changed += 1
	if changed:
		from jarz_pos.services.chat_settings import clear_draft_context_cache

		clear_draft_context_cache()
	print(f"nutrition_weights_dec_2026: {changed} row(s) written")
