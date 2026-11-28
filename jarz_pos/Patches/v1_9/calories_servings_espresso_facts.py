"""Brand Facts approved 27-28 Nov 2026: calories (Mango, Tiramisu), servings, espresso.

The Approved Facts Registry now clears:

* calories per jar, stated to customers for Mango Cheesecake and Tiramisu only;
* servings: every Medium jar is 2 servings, every Large jar 3;
* a full shot of espresso in every Tiramisu jar.

Two On Hold rows are narrowed to what stays closed (their topic is renamed, the
row keeps its status and history), and four Approved rows are added. Nothing
else in the table is touched. Re-runnable: a renamed row is found by its new
topic and an inserted row by its topic, so a second run (or an edit made in
Desk since) changes nothing.

``chat_drafts.DEFAULT_FACTS`` / ``DEFAULT_NOT_APPROVED`` carry the same rows; a
test pins them to :func:`apply` over the v1_9 seed.
"""

import frappe

DOCTYPE = "Jarz Brand Fact"
SOURCE = "Jarz Approved Facts Registry, Abdelrahman 27–28 Nov 2026"
REVIEWED = "2026-11-28"
_NEVER = (
	'[plain figures only; never "low calorie", «قليل السعرات», "light", "diet", "guilt-free", '
	"a comparison, a weight or body frame]"
)

#: ``(old topic, new topic, notes)``: what stays On Hold once the new rows exist.
NARROWED = [
	(
		"Nutrition figures and health benefits (calories, protein, sugar numbers)",
		"Nutrition beyond the approved calories (other flavours' calories, protein, sugar numbers, health benefits)",
		"Calories are approved for Mango Cheesecake and Tiramisu only (their own rows). Any other "
		"flavour's calories, a protein or sugar number and any health benefit stay closed: a team "
		"member confirms. Never «قليل السعرات» / low calorie.",
	),
	(
		"Servings per jar (how many people a jar serves)",
		"How many people a jar feeds (beyond the servings per jar)",
		"The servings per jar are approved (own row: Medium 2, Large 3). How many people or guests a "
		"jar feeds is not: give the servings, ask the headcount and recommend a size or a bundle.",
	),
]

NEW_FACTS = [
	{
		"topic": "Servings per jar",
		"category": "Sizes",
		"status": "Approved",
		"fact_ar": "الوسط حصتين والكبير 3 حصص",
		"fact_en": "Every Medium jar is 2 servings and every Large jar is 3 servings "
		"[servings only: never how many people or guests a jar feeds]",
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": "2026-11-27",
		"last_reviewed": REVIEWED,
	},
	{
		"topic": "Calories per jar: Mango Cheesecake",
		"category": "Allergens and nutrition",
		"status": "Approved",
		"fact_ar": "Mango: الوسط 250 سعر حراري، يعني حصتين، كل حصة 125. "
		"والكبير 345 سعر حراري، يعني 3 حصص، كل حصة 115",
		"fact_en": "Mango Cheesecake: Medium 250 kcal (2 servings, 125 kcal each), Large 345 kcal "
		"(3 servings, 115 kcal each) " + _NEVER,
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": "2026-11-28",
		"last_reviewed": REVIEWED,
		"notes": "Per jar = calories per serving × servings, as on the jar label. Only Mango and "
		"Tiramisu may be stated; every other flavour's figure stays with the team.",
	},
	{
		"topic": "Calories per jar: Tiramisu",
		"category": "Allergens and nutrition",
		"status": "Approved",
		"fact_ar": "Tiramisu: الوسط 280 سعر حراري، يعني حصتين، كل حصة 140. "
		"والكبير 390 سعر حراري، يعني 3 حصص، كل حصة 130",
		"fact_en": "Tiramisu: Medium 280 kcal (2 servings, 140 kcal each), Large 390 kcal "
		"(3 servings, 130 kcal each) " + _NEVER,
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": "2026-11-28",
		"last_reviewed": REVIEWED,
		"notes": "Per jar = calories per serving × servings, as on the jar label.",
	},
	{
		"topic": "Espresso in Tiramisu",
		"category": "Ingredients and claims",
		"status": "Approved",
		"fact_ar": "شوت اسبريسو كامل في كل برطمان",
		"fact_en": "A full shot of espresso in every jar [Tiramisu only, Medium and Large; never a "
		"caffeine amount, a ml figure, a named bean, roaster or brand, or an energy or alertness claim]",
		"source": SOURCE,
		"approved_by": "Abdelrahman",
		"approved_on": "2026-11-27",
		"last_reviewed": REVIEWED,
	},
]


def apply(rows):
	"""*rows* (Brand Fact dicts) as this patch leaves them: renamed held topics, new rows last. Pure."""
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
	print(f"calories_servings_espresso_facts: {changed} row(s) written")
