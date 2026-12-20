"""Staff assistant: re-key the learned aliases the way the assistant now keys them (owner review, 20 Dec 2026).

``normalize_alias`` now folds Arabic letter variants (أ إ آ -> ا, ى -> ي, ة -> ه, ؤ -> و, ئ -> ي), and for production,
inventory-count and stock-transfer wording it drops standalone numbers ("53 تشوكليت هازل نت وسط" names a flavour and
a size, 53 is the quantity said that day). Rows written before that carry the old key, so the same wording learned
twice never merged. This re-keys every row and merges the rows that now collide: hits are summed and the latest row
(by ``last_used``) keeps its item and unit. A row whose key becomes empty is removed. Re-runnable: a second run finds
every key already normalised and changes nothing.
"""

import frappe

ALIAS = "Jarz Assistant Alias"
FIELDS = ["name", "source_text", "kind", "supplier", "item_code", "uom", "hits", "last_used", "modified"]


def plan(rows, normalise):
	"""``(updates, deletes)`` for alias ``rows``: ``updates`` is ``[(name, {field: value})]``, ``deletes`` a list of names. Pure."""
	groups = {}
	for row in rows:
		key = normalise(row.get("source_text"), row.get("kind"))
		groups.setdefault((key, row.get("kind"), row.get("supplier") or None), []).append(row)
	updates, deletes = [], []
	for (key, _kind, _supplier), group in groups.items():
		if not key:
			deletes += [r["name"] for r in group]
			continue
		group = sorted(group, key=lambda r: (str(r.get("last_used") or ""), str(r.get("modified") or "")), reverse=True)
		keeper, rest = group[0], group[1:]
		changes = {}
		if keeper.get("source_text") != key:
			changes["source_text"] = key
		if rest:
			changes["hits"] = sum(int(r.get("hits") or 0) for r in group) or 1
			deletes += [r["name"] for r in rest]
		if changes:
			updates.append((keeper["name"], changes))
	return updates, deletes


def execute():
	if not frappe.db.exists("DocType", ALIAS):
		return
	from jarz_pos.services.assistant import normalize_alias

	rows = frappe.get_all(ALIAS, fields=FIELDS, limit_page_length=0)
	updates, deletes = plan(rows, normalize_alias)
	for name in deletes:
		frappe.db.delete(ALIAS, {"name": name})
	for name, changes in updates:
		frappe.db.set_value(ALIAS, name, changes, update_modified=False)
	print(f"assistant_alias_fold: {len(updates)} re-keyed or merged, {len(deletes)} removed of {len(rows)}")
