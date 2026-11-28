"""Brand Facts aligned with the Approved Facts Registry as of 28 Nov 2026.

Abdelrahman approved the alignment on 28 Nov 2026, holding back every claim
about cream, cream cheese or fats until the kitchen's whipping cream and cream
cheese pack labels are checked (it now uses low-calorie whipping cream and light
cream cheese). What it applies:

* 7 layers in every active flavour, Tiramisu and Molten Cake included (11 Nov);
  the Lotus name is blocked (23 Nov), so no fact names it;
* Approved: natural colour, natural cocoa butter (11 Nov), the closed jar with
  little air, real vanilla and the brand-wide natural wordings that name no
  ingredient (14 Nov), French butter (17 Nov);
* On Hold, waiting on the pack labels: natural cream cheese, French cream
  cheese, no hydrogenated oils, the ingredient cost multiples. "Palm oil claims"
  is left as it is (Retired);
* Retired: glass versus plastic (11 Nov) and a moderator-override fact that a
  thawed jar is "exactly as freshly made" (thawing stays HOLD, "Fresh from
  frozen" is retired).

Rows are found by their old topic and changed in place (status, wording,
history kept); new rows are inserted when their topic is missing. Re-runnable:
a second run finds nothing left to change.

``chat_drafts.DEFAULT_FACTS`` / ``DEFAULT_NOT_APPROVED`` carry the same rows; a
test pins them to :func:`apply` over the earlier patches.
"""

import frappe

DOCTYPE = "Jarz Brand Fact"
REGISTRY = "Jarz Approved Facts Registry"
REVIEWED = "2026-11-28"
ALIGNED = f"{REGISTRY}; alignment approved by Abdelrahman 28 Nov 2026"
PACK_LABELS = "Waiting on whipping cream and cream cheese pack labels, 28 Nov 2026."


def _approved(ar, en, source, on, notes=""):
	return {
		"status": "Approved",
		"fact_ar": ar,
		"fact_en": en,
		"source": source,
		"approved_by": "Abdelrahman",
		"approved_on": on,
		"last_reviewed": REVIEWED,
		"notes": notes,
	}


def _held(topic, notes, status="On Hold"):
	return {
		"topic": topic,
		"status": status,
		"fact_ar": "",
		"fact_en": "",
		"source": ALIGNED,
		"last_reviewed": REVIEWED,
		"notes": notes,
	}


#: ``(old topic, values)``: rows changed in place. ``values["topic"]`` renames the row.
UPDATES = [
	(
		"Layers: cheesecakes",
		{
			"topic": "7 layers",
			**_approved(
				"7 طبقات",
				"7 layers in every flavour: Blueberry, Chocolate Hazelnut, Strawberry, Pistachio, Mango, "
				"Red Velvet, Tiramisu and Molten Cake [always the numeral 7; layer names only from a "
				"Layer order fact, never invented]",
				f"{REGISTRY} (11 Sep 2026; Tiramisu and Molten Cake 11 Nov 2026)",
				"2026-11-11",
				"The Lotus name is blocked since 23 Nov 2026: never name it.",
			),
		},
	),
	(
		"Layers: Tiramisu and Molten Cake",
		_approved(
			"7 طبقات",
			"7 layers in Tiramisu and Molten Cake too [always the numeral 7; no layer names]",
			f"{REGISTRY} (11 Nov 2026)",
			"2026-11-11",
		),
	),
	(
		"Layer count for Tiramisu and Molten Cake",
		_held(
			"Layer names for a flavour without a Layer order fact",
			"7 layers is approved for every flavour (own row). Layer names are fixed only where a Layer "
			"order fact exists; a flavour without one gets no invented layer names.",
		),
	),
	(
		"Natural or no artificial colour",
		{
			"topic": "Natural colour",
			**_approved(
				"ألوان طبيعية",
				'Natural colour [never "100%", a percentage, a named supplier or a health frame]',
				f"{REGISTRY} (11 Nov 2026)",
				"2026-11-11",
			),
		},
	),
	(
		"Natural cocoa butter, natural cream cheese, nut content",
		_held(
			"Nut content",
			'No nut amount or comparison. "Highest nut content in the market" is a superlative and also '
			"closed. Natural cocoa butter is approved and natural cream cheese is held (own rows).",
		),
	),
	(
		"Glass versus plastic (microplastics, safer)",
		_held(
			"Glass versus plastic (microplastics, safer)",
			"Retired 11 Nov 2026: never said. Never say plastic is harmful or that Jarz is safer.",
			status="Retired",
		),
	),
	(
		"Closes without air, keeps longer because of the lid",
		{
			"topic": "Closed jar, little air",
			**_approved(
				"بنملا البرطمان لحد الغطا تقريبًا، أقل من نص سنتي، فالهوا اللي جوه قليل جدًا / "
				"البرطمان المقفول بيحافظ عليه وما بينشفش في التلاجة",
				"We fill each jar almost to the lid, so there's very little air inside; the closed jar keeps "
				'it from drying out in the fridge [only within the 7 fridge days; never "sealed", '
				'"airtight", "vacuum", "air-free", "no air" or «من غير هوا», never «طازة», never a longer '
				"life, never the reason there are no preservatives]",
				f"{REGISTRY} (14 Nov 2026, tested in the kitchen)",
				"2026-11-14",
			),
		},
	),
	(
		"Natural ingredients",
		{
			"fact_en": "Natural ingredients; also «Jarz طبيعي», «طبيعي لحد الفانيليا» "
			'[every flavour; never "100% natural", "all-natural", «طبيعية 100%» or any percentage, never '
			'"organic", "chemical-free" or "clean", never a health, diet or kids-safety frame, never call '
			"another dessert fake or chemical; never single out the cream or the cream cheese]",
			"source": f"Owner approval in chat 2026-10-29; widened brand-wide in the {REGISTRY} (14 Nov 2026)",
			"last_reviewed": REVIEWED,
			"notes": "Fixed wordings only. «كل اللي بنستخدمه طبيعي» is left out while the cream and cream "
			f"cheese claims are held. {PACK_LABELS} Natural colour and natural cocoa butter have their own rows.",
		},
	),
]

#: The moderator-override fact on production, matched by the start of its topic.
THAWED_PREFIX = "Once thawed it is exactly as freshly made"
THAWED = {
	"status": "Retired",
	"source": ALIGNED,
	"last_reviewed": REVIEWED,
	"notes": 'Retired 28 Nov 2026: thawing stays HOLD and "Fresh from frozen" is retired in the registry. '
	'Use the "Storage: fridge" (7 days from delivery) and "Storage: freezer" (3 months) facts.',
}

NEW_FACTS = [
	{
		"topic": "Natural cocoa butter",
		"category": "Ingredients and claims",
		**_approved(
			"زبدة كاكاو طبيعية",
			'Natural cocoa butter [only Chocolate Hazelnut and Molten Cake; never "100%", a percentage, '
			'"Belgian", a named brand or supplier, or a health frame]',
			f"{REGISTRY} (11 Nov 2026)",
			"2026-11-11",
		),
	},
	{
		"topic": "Real vanilla",
		"category": "Ingredients and claims",
		**_approved(
			"فانيليا حقيقية",
			"Real vanilla [an ingredient fact only; never the switch story, never a cost figure]",
			f"{REGISTRY} (14 Nov 2026)",
			"2026-11-14",
		),
	},
	{
		"topic": "French butter",
		"category": "Ingredients and claims",
		**_approved(
			"الزبدة الفرنسي",
			"French butter [origin only; never a named brand or supplier; the butter only, never the "
			"cream cheese]",
			f"{REGISTRY} (17 Nov 2026)",
			"2026-11-17",
		),
	},
	{"category": "Ingredients and claims", **_held("Natural cream cheese", PACK_LABELS)},
	{"category": "Ingredients and claims", **_held("French cream cheese", PACK_LABELS)},
	{"category": "Ingredients and claims", **_held("No hydrogenated oils", PACK_LABELS)},
	{
		"category": "Ingredients and claims",
		**_held(
			"Ingredient cost multiples (butter, cream, cream cheese)",
			f"{PACK_LABELS} They compare the butter, cream and cream cheese with the regular kind.",
		),
	},
]


def apply(rows):
	"""*rows* (Brand Fact dicts) as this patch leaves them. Pure."""
	updates = dict(UPDATES)
	out = []
	for row in rows:
		topic = row.get("topic") or ""
		if topic in updates:
			row = {**row, **updates[topic]}
		elif topic.startswith(THAWED_PREFIX) and row.get("status") == "Approved":
			row = {**row, **THAWED}
		out.append(row)
	topics = {r.get("topic") for r in out}
	return out + [dict(r) for r in NEW_FACTS if r["topic"] not in topics]


def _write(name, values):
	doc = frappe.get_doc(DOCTYPE, name)
	doc.update(values)
	doc.save(ignore_permissions=True)


def execute():
	if not frappe.db.exists("DocType", DOCTYPE):
		return
	changed = []
	for old, values in UPDATES:
		name = frappe.db.get_value(DOCTYPE, {"topic": old}, "name")
		if not name:
			continue
		new = values.get("topic", old)
		if new != old and frappe.db.exists(DOCTYPE, {"topic": new}):
			continue
		current = frappe.db.get_value(DOCTYPE, name, list(values), as_dict=True) or {}
		if all(str(current.get(k) or "") == str(v or "") for k, v in values.items()):
			continue
		_write(name, values)
		changed.append(new)
	for name in frappe.get_all(
		DOCTYPE, filters={"topic": ["like", THAWED_PREFIX + "%"], "status": "Approved"}, pluck="name"
	):
		_write(name, THAWED)
		changed.append(THAWED_PREFIX)
	for row in NEW_FACTS:
		if frappe.db.exists(DOCTYPE, {"topic": row["topic"]}):
			continue
		frappe.get_doc({"doctype": DOCTYPE, **row}).insert(ignore_permissions=True)
		changed.append(row["topic"])
	if changed:
		from jarz_pos.services.chat_settings import clear_draft_context_cache

		clear_draft_context_cache()
	print(f"registry_alignment_nov_2026: {len(changed)} row(s) written: {changed}")
