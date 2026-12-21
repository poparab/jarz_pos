"""Demand rates per warehouse x item: what a shelf really sells, cafes split out.

Shared by the Send-to-Branches planner (``api/replenishment``) and, later, the
production round.  The maths is pure (plain dicts in, plain dicts out, stdlib
only) so it tests without a site; one loader reads the data in two set-based
queries and one wrapper ties them together.

Why not ``sales / 56``?  Audit 2026-12-21 (production data, 30 days):

* **Stock-outs censor the rate.**  A jar that sat at 0 for two weeks "sold
  nothing" for those days, so sales / calendar days understates real demand
  (Mango Medium Dokki 2.3 vs 3.5 a day counting only in-stock days).  The rate
  here divides by *in-stock days*: days the item ended the day above 0 in that
  warehouse, or sold that day.
* **Cafes are lumpy, not smooth.**  A cafe orders 20-38 jars every few days; a
  one-off order (MOJ, 150 jars) is not a rate at all.  So the rate is split:
  ``retail_rate`` (everyone but cafes), ``cafe_rate`` (cafes, one-offs left
  out) and ``cafe_buffer`` (a typical single cafe order, held on the shelf).
* **56 days lags a growing business** (sales doubled in 3 months): 28 days.

Output per ``(warehouse, item_code)``::

    {"retail_rate", "cafe_rate", "cafe_buffer", "plain_rate",
     "in_stock_days", "planning_rate"}

``planning_rate = retail_rate + cafe_rate``.  ``plain_rate`` is the old-style
figure on the new window (all customers, net sales / window days), kept so a
screen can show what changed.

Definitions (all tunable constants below)

* window: the last :data:`WINDOW_DAYS` completed days (ends yesterday).
* in-stock day: end-of-day ``qty_after_transaction`` > 0, or net sales > 0.
  Stock history is the Stock Ledger's running balance, never a sum of
  ``actual_qty`` (a Stock Reconciliation row has ``actual_qty = 0``).
* retail rate: retail sales / max(in-stock days, :data:`MIN_INSTOCK_DAYS`),
  capped at :data:`RATE_CAP_FACTOR` x (retail sales / window days).  With fewer
  than :data:`MIN_INSTOCK_DAYS` in-stock days *and* under
  :data:`FEW_SALES_JARS` sold, the window says nothing: fall back to the plain
  :data:`FALLBACK_DAYS`-day rate.
* cafe: a customer whose group is in :data:`B2B_GROUPS`, or with at least
  :data:`CAFE_MIN_INVOICES` submitted invoices of :data:`CAFE_MIN_JARS`+ jars in
  the last :data:`CAFE_LOOKBACK_DAYS` days.
* one-off: an invoice of :data:`ONE_OFF_JARS`+ jars in total.  Left out of every
  rate and of the buffer.
* cafe buffer: the 75th percentile (rounded up) of a cafe's single-invoice
  quantity of this item at this warehouse over the last :data:`BUFFER_DAYS` days;
  0 when there are fewer than :data:`BUFFER_MIN_LINES` such lines.
"""

from __future__ import annotations

import datetime
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

WINDOW_DAYS = 28
FALLBACK_DAYS = 56
MIN_INSTOCK_DAYS = 7
FEW_SALES_JARS = 7
RATE_CAP_FACTOR = 1.5

CAFE_LOOKBACK_DAYS = 90
CAFE_MIN_INVOICES = 2
CAFE_MIN_JARS = 20
ONE_OFF_JARS = 100
#: Customer groups that are cafes/wholesale by definition (same set as
#: ``api/b2b_analytics``).
B2B_GROUPS = ("B2B", "Distributor")

BUFFER_DAYS = 56
BUFFER_MIN_LINES = 3
BUFFER_PERCENTILE = 0.75

RATE_PRECISION = 3

Key = tuple[str, str]


def _num(value: Any) -> float:
	try:
		return float(value)
	except (TypeError, ValueError):
		return 0.0


def _day(value: Any) -> datetime.date | None:
	if isinstance(value, datetime.datetime):
		return value.date()
	if isinstance(value, datetime.date):
		return value
	if value:
		try:
			return datetime.datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
		except ValueError:
			return None
	return None


# ── Pure maths ──────────────────────────────────────────────────────────


def percentile_ceil(values: Sequence[float], fraction: float) -> int:
	"""Linear-interpolated percentile of ``values``, rounded up to a whole jar."""
	data = sorted(_num(v) for v in values)
	if not data:
		return 0
	position = (len(data) - 1) * max(0.0, min(1.0, fraction))
	low = int(math.floor(position))
	high = min(low + 1, len(data) - 1)
	value = data[low] + (data[high] - data[low]) * (position - low)
	return int(math.ceil(value - 1e-9))


def capped_rate(
	*,
	sales: Any,
	in_stock_days: int,
	window_days: int = WINDOW_DAYS,
	long_sales: Any = 0,
	long_days: int = FALLBACK_DAYS,
) -> float:
	"""Jars/day from window ``sales``: in-stock divisor (floor 7), cap 1.5 x plain.

	Falls back to ``long_sales / long_days`` when the window is both too short
	in stock and too thin in sales to mean anything.
	"""
	sales = max(0.0, _num(sales))
	if window_days <= 0:
		return 0.0
	if in_stock_days < MIN_INSTOCK_DAYS and sales < FEW_SALES_JARS:
		return max(0.0, _num(long_sales)) / long_days if long_days > 0 else 0.0
	plain = sales / window_days
	rate = sales / max(in_stock_days, MIN_INSTOCK_DAYS)
	return min(rate, RATE_CAP_FACTOR * plain)


def detect_cafes(invoices: Iterable[Mapping[str, Any]]) -> set[str]:
	"""Customers that count as cafes.

	``invoices`` are non-return invoices of the last 90 days, each
	``{"customer", "customer_group", "jars"}`` (``jars`` = the invoice's total).
	"""
	cafes: set[str] = set()
	big: dict[str, int] = defaultdict(int)
	for inv in invoices:
		customer = str(inv.get("customer") or "")
		if not customer:
			continue
		if str(inv.get("customer_group") or "") in B2B_GROUPS:
			cafes.add(customer)
		if _num(inv.get("jars")) >= CAFE_MIN_JARS:
			big[customer] += 1
	cafes.update(c for c, n in big.items() if n >= CAFE_MIN_INVOICES)
	return cafes


def _eod_series(
	opening: float, points: Mapping[datetime.date, float], days: Sequence[datetime.date]
) -> list[float]:
	"""End-of-day balance per day, carrying the last known balance forward."""
	out: list[float] = []
	last = opening
	for day in days:
		if day in points:
			last = points[day]
		out.append(last)
	return out


def compute_demand_rates(
	sales_lines: Iterable[Mapping[str, Any]],
	stock_points: Iterable[Mapping[str, Any]],
	*,
	today: Any,
	window_days: int = WINDOW_DAYS,
) -> dict[Key, dict[str, Any]]:
	"""Per ``(warehouse, item_code)`` demand figures; see the module docstring.

	``sales_lines``: one row per invoice x warehouse x item over the last
	:data:`CAFE_LOOKBACK_DAYS` days: ``warehouse, item_code, posting_date,
	invoice, customer, customer_group, is_return, qty``.
	``stock_points``: end-of-day balances ``warehouse, item_code, day, qty``; a
	row dated the day before the window opens carries the opening balance.
	"""
	today_d = _day(today) or datetime.date.today()
	window_days = max(1, int(window_days))
	win_to = today_d - datetime.timedelta(days=1)
	win_from = today_d - datetime.timedelta(days=window_days)
	long_from = today_d - datetime.timedelta(days=FALLBACK_DAYS)
	buffer_from = today_d - datetime.timedelta(days=BUFFER_DAYS)
	days = [win_from + datetime.timedelta(days=i) for i in range(window_days)]

	lines = [dict(line) for line in sales_lines]
	for line in lines:
		line["_day"] = _day(line.get("posting_date"))
		line["_qty"] = _num(line.get("qty"))

	# Invoice totals (positive lines of non-return invoices) -> cafes, one-offs.
	totals: dict[str, float] = defaultdict(float)
	meta: dict[str, Mapping[str, Any]] = {}
	for line in lines:
		if int(_num(line.get("is_return"))) or line["_qty"] <= 0:
			continue
		name = str(line.get("invoice") or "")
		totals[name] += line["_qty"]
		meta[name] = line
	cafes = detect_cafes(
		{
			"customer": meta[n].get("customer"),
			"customer_group": meta[n].get("customer_group"),
			"jars": jars,
		}
		for n, jars in totals.items()
	)
	one_offs = {n for n, jars in totals.items() if jars >= ONE_OFF_JARS}

	retail_win: dict[Key, float] = defaultdict(float)
	cafe_win: dict[Key, float] = defaultdict(float)
	all_win: dict[Key, float] = defaultdict(float)
	retail_long: dict[Key, float] = defaultdict(float)
	cafe_lines: dict[Key, list[float]] = defaultdict(list)
	sold_days: dict[Key, dict[datetime.date, float]] = defaultdict(lambda: defaultdict(float))
	keys: set[Key] = set()

	for line in lines:
		day = line["_day"]
		if day is None:
			continue
		key = (str(line.get("warehouse") or ""), str(line.get("item_code") or ""))
		keys.add(key)
		qty = line["_qty"]
		in_window = win_from <= day <= win_to
		if in_window:
			sold_days[key][day] += qty
			all_win[key] += qty
		if str(line.get("invoice") or "") in one_offs:
			continue
		is_cafe = str(line.get("customer") or "") in cafes
		if in_window:
			(cafe_win if is_cafe else retail_win)[key] += qty
		if day >= long_from and not is_cafe:
			retail_long[key] += qty
		if is_cafe and day >= buffer_from and qty > 0 and not int(_num(line.get("is_return"))):
			cafe_lines[key].append(qty)

	openings: dict[Key, float] = {}
	points: dict[Key, dict[datetime.date, float]] = defaultdict(dict)
	before = win_from - datetime.timedelta(days=1)
	for row in stock_points:
		day = _day(row.get("day"))
		if day is None:
			continue
		key = (str(row.get("warehouse") or ""), str(row.get("item_code") or ""))
		keys.add(key)
		if day <= before:
			openings[key] = _num(row.get("qty"))
		else:
			points[key][day] = _num(row.get("qty"))

	out: dict[Key, dict[str, Any]] = {}
	for key in keys:
		eod = _eod_series(openings.get(key, 0.0), points.get(key, {}), days)
		sold = sold_days.get(key, {})
		in_stock = sum(1 for day, balance in zip(days, eod) if balance > 0 or sold.get(day, 0.0) > 0)
		retail = capped_rate(
			sales=retail_win.get(key, 0.0),
			in_stock_days=in_stock,
			window_days=window_days,
			long_sales=retail_long.get(key, 0.0),
		)
		cafe = max(0.0, cafe_win.get(key, 0.0)) / window_days
		lines_for_buffer = cafe_lines.get(key, [])
		buffer = (
			percentile_ceil(lines_for_buffer, BUFFER_PERCENTILE)
			if len(lines_for_buffer) >= BUFFER_MIN_LINES
			else 0
		)
		out[key] = {
			"retail_rate": round(retail, RATE_PRECISION),
			"cafe_rate": round(cafe, RATE_PRECISION),
			"cafe_buffer": buffer,
			"plain_rate": round(max(0.0, all_win.get(key, 0.0)) / window_days, RATE_PRECISION),
			"in_stock_days": in_stock,
			"planning_rate": round(retail + cafe, RATE_PRECISION),
		}
	return out


# ── Data loader (two set-based queries) ─────────────────────────────────


def _log_failure(title: str, message: str) -> None:
	import frappe

	try:
		frappe.log_error(title=title[:140], message=message)
	except Exception:
		try:
			frappe.logger().error(f"{title}: {message}")
		except Exception:
			return


def load_demand_inputs(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	*,
	today: Any = None,
	window_days: int = WINDOW_DAYS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
	"""Read sales lines (90 days) and end-of-day stock points (window + opening).

	Raises on a database error; :func:`get_demand_rates` is the fail-soft wrapper.
	"""
	import frappe
	from frappe.utils import add_days, getdate, nowdate

	warehouses = sorted({str(w) for w in warehouses if w})
	item_codes = sorted({str(c) for c in item_codes if c})
	if not warehouses or not item_codes:
		return [], []
	today_d = getdate(today) if today else getdate(nowdate())
	win_to = add_days(today_d, -1)
	win_from = add_days(today_d, -int(window_days))
	before = add_days(win_from, -1)
	sales_from = add_days(today_d, -max(CAFE_LOOKBACK_DAYS, FALLBACK_DAYS))
	params = {
		"warehouses": warehouses,
		"codes": item_codes,
		"sales_from": sales_from,
		"win_to": win_to,
		"win_from": win_from,
		"before": before,
	}

	sales = frappe.db.sql(
		"""
		SELECT sii.warehouse AS warehouse, sii.item_code AS item_code,
		       si.posting_date AS posting_date, si.name AS invoice,
		       si.customer AS customer, IFNULL(c.customer_group, '') AS customer_group,
		       si.is_return AS is_return, SUM(sii.stock_qty) AS qty
		FROM `tabSales Invoice Item` sii
		INNER JOIN `tabSales Invoice` si ON si.name = sii.parent
		LEFT JOIN `tabCustomer` c ON c.name = si.customer
		WHERE si.docstatus = 1
		  AND si.posting_date BETWEEN %(sales_from)s AND %(win_to)s
		  AND sii.warehouse IN %(warehouses)s
		  AND sii.item_code IN %(codes)s
		GROUP BY sii.warehouse, sii.item_code, si.posting_date, si.name,
		         si.customer, c.customer_group, si.is_return
		""",
		params,
		as_dict=True,
	)
	# One row per warehouse x item x day: the last ledger entry of that day.
	# Everything before the window collapses onto ``before`` (the opening
	# balance).  The running balance, not a sum of ``actual_qty``.
	stock = frappe.db.sql(
		"""
		SELECT t.warehouse AS warehouse, t.item_code AS item_code, t.day AS day, t.qty AS qty
		FROM (
		    SELECT sle.warehouse, sle.item_code,
		           CASE WHEN sle.posting_date < %(win_from)s THEN %(before)s
		                ELSE sle.posting_date END AS day,
		           sle.qty_after_transaction AS qty,
		           ROW_NUMBER() OVER (
		               PARTITION BY sle.warehouse, sle.item_code,
		                   CASE WHEN sle.posting_date < %(win_from)s THEN %(before)s
		                        ELSE sle.posting_date END
		               ORDER BY sle.posting_date DESC, sle.posting_time DESC, sle.creation DESC
		           ) AS rn
		    FROM `tabStock Ledger Entry` sle
		    WHERE sle.is_cancelled = 0
		      AND sle.warehouse IN %(warehouses)s
		      AND sle.item_code IN %(codes)s
		      AND sle.posting_date <= %(win_to)s
		) t
		WHERE t.rn = 1
		""",
		params,
		as_dict=True,
	)
	return list(sales or []), list(stock or [])


def get_demand_rates(
	warehouses: Sequence[str],
	item_codes: Sequence[str],
	*,
	today: Any = None,
	window_days: int = WINDOW_DAYS,
) -> dict[Key, dict[str, Any]]:
	"""Demand figures for every warehouse x item that has any history.

	Fails soft: a database error logs and returns ``{}`` so the caller can fall
	back to its old rate.  Keys with no sales and no stock are simply absent.
	"""
	try:
		from frappe.utils import getdate, nowdate

		sales, stock = load_demand_inputs(warehouses, item_codes, today=today, window_days=window_days)
		return compute_demand_rates(
			sales, stock, today=today or getdate(nowdate()), window_days=window_days
		)
	except Exception:
		try:
			import frappe

			trace = frappe.get_traceback()
		except Exception:
			trace = ""
		_log_failure("JARZ Demand Rates - read failed", f"warehouses={list(warehouses)}\n{trace}")
		return {}
