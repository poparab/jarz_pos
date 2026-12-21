"""Sold-vs-made jar mix by size over the last 14 completed days.

Feeds ``size_mix_14d`` on the Production Board so the operator sees a size
drifting (the Dec 2026 Medium shortfall was made-share 60% against a sold-share
64%).  The maths is pure; one loader reads two set-based queries.

* sold: branch-warehouse jar sales net of returns; an invoice of
  :data:`ONE_OFF_JARS` or more jars (a MOJ-style one-off) is left out, with its
  returns, the same rule as ``services/demand_rates``.
* made: finished jar qty of submitted ``Manufacture`` Stock Entries.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from jarz_pos.services.demand_rates import ONE_OFF_JARS

WINDOW_DAYS = 14
SIZES = ("Small", "Medium", "Large")


def _num(value: Any) -> float:
	try:
		return float(value)
	except (TypeError, ValueError):
		return 0.0


def compute_size_mix(
	sold_lines: Iterable[Mapping[str, Any]],
	made_lines: Iterable[Mapping[str, Any]],
	size_of: Mapping[str, str],
) -> list[dict[str, Any]]:
	"""``[{size, sold, made, sold_share, made_share}]`` for Medium, Large (+ Small if any).

	``sold_lines``: ``invoice, return_against, is_return, item_code, qty`` (one
	row per invoice x item).  ``made_lines``: ``item_code, qty``.  ``size_of``:
	item_code -> size; items without a size are ignored.
	"""
	lines = [dict(line) for line in sold_lines]
	totals: dict[str, float] = defaultdict(float)
	for line in lines:
		if int(_num(line.get("is_return"))) or _num(line.get("qty")) <= 0:
			continue
		totals[str(line.get("invoice") or "")] += _num(line.get("qty"))
	one_offs = {name for name, jars in totals.items() if jars >= ONE_OFF_JARS}

	sold: dict[str, float] = defaultdict(float)
	for line in lines:
		size = size_of.get(str(line.get("item_code") or ""))
		if not size:
			continue
		root = str(line.get("return_against") or "") if int(_num(line.get("is_return"))) else ""
		if str(line.get("invoice") or "") in one_offs or (root and root in one_offs):
			continue
		sold[size] += _num(line.get("qty"))

	made: dict[str, float] = defaultdict(float)
	for line in made_lines:
		size = size_of.get(str(line.get("item_code") or ""))
		if size:
			made[size] += _num(line.get("qty"))

	sizes = [s for s in SIZES if s in ("Medium", "Large") or sold.get(s) or made.get(s)]
	sold_total = sum(max(0.0, sold.get(s, 0.0)) for s in sizes)
	made_total = sum(max(0.0, made.get(s, 0.0)) for s in sizes)
	out: list[dict[str, Any]] = []
	for size in sizes:
		s_qty = int(round(sold.get(size, 0.0)))
		m_qty = int(round(made.get(size, 0.0)))
		out.append(
			{
				"size": size,
				"sold": s_qty,
				"made": m_qty,
				"sold_share": round(max(0.0, s_qty) / sold_total, 4) if sold_total > 0 else 0.0,
				"made_share": round(max(0.0, m_qty) / made_total, 4) if made_total > 0 else 0.0,
			}
		)
	return out


def load_size_mix(
	branch_warehouses: Sequence[str],
	size_of: Mapping[str, str],
	*,
	today: Any = None,
	window_days: int = WINDOW_DAYS,
) -> list[dict[str, Any]]:
	"""Read both sides over the last ``window_days`` completed days; ``[]`` on error."""
	try:
		import frappe
		from frappe.utils import add_days, getdate, nowdate

		codes = sorted(size_of)
		warehouses = sorted({str(w) for w in branch_warehouses if w})
		if not codes:
			return []
		today_d = getdate(today) if today else getdate(nowdate())
		params = {
			"from_date": add_days(today_d, -int(window_days)),
			"to_date": add_days(today_d, -1),
			"codes": codes,
			"warehouses": warehouses or [""],
		}
		sold = frappe.db.sql(
			"""
			SELECT si.name AS invoice, IFNULL(si.return_against, '') AS return_against,
			       si.is_return AS is_return, sii.item_code AS item_code,
			       SUM(sii.stock_qty) AS qty
			FROM `tabSales Invoice Item` sii
			INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
			WHERE si.docstatus = 1
			  AND si.posting_date BETWEEN %(from_date)s AND %(to_date)s
			  AND sii.warehouse IN %(warehouses)s
			  AND sii.item_code IN %(codes)s
			GROUP BY si.name, si.return_against, si.is_return, sii.item_code
			""",
			params,
			as_dict=True,
		)
		made = frappe.db.sql(
			"""
			SELECT sed.item_code AS item_code, SUM(sed.transfer_qty) AS qty
			FROM `tabStock Entry Detail` sed
			INNER JOIN `tabStock Entry` se ON se.name = sed.parent
			WHERE se.docstatus = 1
			  AND se.purpose = 'Manufacture'
			  AND sed.is_finished_item = 1
			  AND se.posting_date BETWEEN %(from_date)s AND %(to_date)s
			  AND sed.item_code IN %(codes)s
			GROUP BY sed.item_code
			""",
			params,
			as_dict=True,
		)
		return compute_size_mix(sold or [], made or [], size_of)
	except Exception:
		try:
			import frappe

			frappe.log_error(title="JARZ Production Board - size mix read failed", message=frappe.get_traceback())
		except Exception:
			pass
		return []
