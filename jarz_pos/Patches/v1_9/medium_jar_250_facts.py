"""The Medium jar is 250 ml (was 212): size, Medium calories and Medium net weight.

Owner, 26 Dec 2026. The 250 ml jar holds the recipes made official on 25 Dec 2026, so
the approved Medium figures move with the recipe (approved figure x new recipe / old
recipe, same ingredient values, +-10-15 %, not a lab test). Mango and Tiramisu use the
starting layers and are corrected once the first batch is weighed. Large is unchanged.

Every change is an exact text swap, so a row staff have rewritten since is left alone.
Re-runnable. ``chat_drafts.DEFAULT_FACTS`` / ``DEFAULT_READY_ANSWERS`` carry the same
wording; a test pins the facts to :func:`apply` over the earlier patches.
"""

import frappe

DOCTYPE = "Jarz Brand Fact"
SETTINGS = "Jarz Chat Settings"
SOURCE = "Recipe calculation, 250 ml Medium jar; Abdelrahman asked for the change 26 Dec 2026"
ON = "2026-12-26"

#: ``flavour topic -> (old kcal, new kcal)`` of one Medium jar (2 servings).
MEDIUM_KCAL = {
	"Blueberry Cheesecake": (515, 550),
	"Strawberry Cheesecake": (515, 550),
	"Chocolate Hazelnut": (620, 685),
	"Pistachio": (630, 695),
	"Red Velvet": (470, 525),
	"Molten Cake": (485, 725),
	"Mango Cheesecake": (250, 270),
	"Tiramisu": (280, 300),
}

OLD_WEIGHT_AR = (
	"الوزن الصافي: الوسط 159 جرام والكبير 234 جرام، ما عدا مانجو 145 و204 جرام، "
	"تيراميسو 121 و170 جرام، ومولتن كيك 120 و180 جرام"
)
NEW_WEIGHT_AR = (
	"الوزن الصافي: الوسط 170 جرام والكبير 234 جرام، ما عدا الوسط في ريد فيلفت وشوكولاتة بندق وبيستاشيو 176 جرام، "
	"مانجو 156 و204 جرام، تيراميسو 129 و170 جرام، ومولتن كيك 180 جرام للحجمين"
)
OLD_WEIGHT_EN = (
	"Net weight: Medium 159 g, Large 234 g; Mango 145 g / 204 g, Tiramisu 121 g / 170 g, "
	"Molten Cake 120 g / 180 g ["
)
NEW_WEIGHT_EN = (
	"Net weight: Medium 170 g, Large 234 g; Medium Red Velvet, Chocolate Hazelnut and Pistachio 176 g; "
	"Mango 156 g / 204 g, Tiramisu 129 g / 170 g, Molten Cake 180 g in both sizes ["
)


def _half_up(value):
	return int(value + 0.5)


def _kcal_swaps(old, new):
	was, now = _half_up(old / 2), _half_up(new / 2)
	return [
		(
			f"الوسط {old} سعر حراري، يعني حصتين، كل حصة {was}.",
			f"الوسط {new} سعر حراري، يعني حصتين، كل حصة {now}.",
		),
		(
			f"Medium {old} kcal (2 servings, {was} kcal each)",
			f"Medium {new} kcal (2 servings, {now} kcal each)",
		),
	]


SIZE_SWAP = ("212 ML", "250 ML")

#: ``fact topic -> [(old text, new text)]``.
FACT_SWAPS = {
	"Sizes": [SIZE_SWAP],
	"Net weight per jar": [(OLD_WEIGHT_AR, NEW_WEIGHT_AR), (OLD_WEIGHT_EN, NEW_WEIGHT_EN)],
	**{f"Calories per jar: {flavour}": _kcal_swaps(*kcal) for flavour, kcal in MEDIUM_KCAL.items()},
}

#: The same for the saved replies.
ANSWER_SWAPS = {
	"Sizes": [SIZE_SWAP],
	"Calories": _kcal_swaps(*MEDIUM_KCAL["Mango Cheesecake"]) + _kcal_swaps(*MEDIUM_KCAL["Tiramisu"]),
}


def _swap(text, swaps):
	text = str(text or "")
	for old, new in swaps:
		text = text.replace(old, new)
	return text


def updated_fact(row):
	"""``{field: value}`` to write on a Brand Fact *row*, or ``{}``. Pure."""
	swaps = FACT_SWAPS.get(row.get("topic"), [])
	out = {}
	for field in ("fact_ar", "fact_en"):
		new = _swap(row.get(field), swaps)
		if new != str(row.get(field) or ""):
			out[field] = new
	return out


def updated_answer(row):
	"""The new text of a Ready Answers *row*, or ``None`` when nothing changes. Pure."""
	new = _swap(row.get("answer"), ANSWER_SWAPS.get(row.get("topic"), []))
	return new if new != str(row.get("answer") or "") else None


def apply(rows):
	"""*rows* (Brand Fact dicts) as this patch leaves them. Pure."""
	return [{**row, **updated_fact(row)} for row in rows]


def execute():
	changed = []
	if frappe.db.exists("DocType", DOCTYPE):
		for name in frappe.get_all(DOCTYPE, filters={"topic": ["in", list(FACT_SWAPS)]}, pluck="name"):
			doc = frappe.get_doc(DOCTYPE, name)
			values = updated_fact(doc.as_dict())
			if not values:
				continue
			doc.update({**values, "source": SOURCE, "approved_on": ON, "last_reviewed": ON})
			doc.save(ignore_permissions=True)
			changed.append(doc.topic)
	field = frappe.db.exists("DocType", SETTINGS) and frappe.get_meta(SETTINGS).get_field("ready_answers")
	if field:
		rows = frappe.get_all(
			field.options,
			filters={"parent": SETTINGS, "parenttype": SETTINGS, "parentfield": "ready_answers"},
			fields=["name", "topic", "answer"],
		)
		for row in rows:
			answer = updated_answer(row)
			if answer is not None:
				frappe.db.set_value(field.options, row["name"], "answer", answer)
				changed.append(f"reply {row['topic']}")
	if changed:
		frappe.clear_document_cache(SETTINGS, SETTINGS)
		from jarz_pos.services.chat_settings import clear_draft_context_cache

		clear_draft_context_cache()
	print(f"medium_jar_250_facts: updated {changed or 'nothing'}")
