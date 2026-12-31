"""Branch replenishment maths — how many jars the factory sends each branch.

The Production Board answers *what should we make*.  This module answers the
question after it: **what should leave the factory store today, and for whom**.

Why it is per branch rather than per item.  Sales are recorded on
``Sales Invoice Item.warehouse``, and over the last 30 days the three selling
branches took 1,466 / 768 / 418 jars.  A branch that sells three times as much
needs three times the cover, so a company-wide velocity divided evenly is not a
plan — it is a way of starving the busiest shop while the quiet one fills up.
Every number below is therefore computed from **that branch's own** sales at
**that branch's own** warehouse.

Layering rule, same as ``production_planning`` and ``subassembly_planning``:
everything here is a pure function over plain numbers and plain mappings.  No
``frappe`` import, no database read, no write.  ``api/replenishment.py`` does
the resolving and calls in here for every number it reports.

Three conventions are load-bearing and each one is a bug this codebase has
already shipped somewhere else:

* **Negative stock never inflates a requirement.**  ERPNext permits negative
  ``Bin`` quantities and 26 branch bins are negative right now (Nasr city
  Chocolate Hazelnut Large is at -55) because the branches have been selling
  stock that was never booked in.  A negative on-hand is a *counting error*,
  never demand: subtracting it would add a phantom hole on top of real sales
  and ship 55 jars nobody asked for.  It is floored to zero for the arithmetic
  and reported separately as ``stock_is_negative`` so somebody counts the shelf.
* **The factory is always emptied, and it cannot send what it does not
  have.**  Every free jar in the factory store goes out, even past a branch's
  cover target (owner, 2026-12-01); a jar the factory does not have is never
  planned, and what a branch still needs is stated as ``short_by`` rather than
  quietly dropped.  Jars on a pending handover are already promised and are
  not free.
* **Branches end even, by days of cover.**  The factory's jars go to the
  lowest shop first (:func:`fill_to_equal_cover`), and shop-to-shop moves then
  level what the factory could not (:func:`plan_branch_moves`).
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Optional

#: Below this, a quantity is float noise rather than a jar.  Same value the
#: production planner uses so the two agree at the boundary.
QTY_EPSILON = 1e-9

#: Sales rates are reported to 3 decimals ("2.133 jars/day"); days of cover to
#: one ("4.7 days").  Enough to act on, without rendering 0.30000000000000004
#: at somebody deciding what to load into a van.
RATE_PRECISION = 3
COVER_PRECISION = 1

#: Warehouse types that are never a selling branch.  ``Transit`` is the
#: ERPNext type on ``Goods In Transit`` — stock in it is mid-journey, not on a
#: shelf somebody can sell from.  WIP and Rejected are excluded too, but via
#: ``production_planning.is_non_sellable_warehouse`` which is injected by the
#: caller rather than copied here (see :func:`select_selling_warehouses`).
NON_SELLING_WAREHOUSE_TYPES = ("Transit",)

#: The same idea for warehouses whose ``warehouse_type`` was never filled in —
#: on this site most of them are blank, so the type alone would let
#: ``Raw Material - J`` and ``Consumables - J`` in as "branches" and suggest
#: shipping finished jars into the flour store.  Lower-cased substrings,
#: matched against the type and the name together.
NON_SELLING_WAREHOUSE_NAME_HINTS = (
	"transit",
	"raw material",
	"raw materials",
	"consumable",
	"packaging",
	"stores",
	"quarantine",
	"sample",
	"scrap",
)


#: Item Group -> jar size.  ``Meduim`` is a known spelling on this site's data
#: (see ``services/consumable_deduction``); the carton guide on the phone packs
#: by size, so a jar whose size is unknown has to say so rather than guess.
JAR_SIZE_BY_GROUP = {
	"small": "small",
	"medium": "medium",
	"meduim": "medium",
	"large": "large",
}


def jar_size(item_group: Any) -> str:
	"""``small`` / ``medium`` / ``large`` from the Item Group, ``""`` otherwise."""
	return JAR_SIZE_BY_GROUP.get(str(item_group or "").strip().lower(), "")


# ── Scalars ─────────────────────────────────────────────────────────────


def to_float(value: Any, default: float = 0.0) -> float:
	"""``float()`` that degrades instead of raising on ``None``/junk."""
	try:
		return float(value)
	except (TypeError, ValueError):
		return default


def countable(value: Any) -> float:
	"""The part of an on-hand quantity that may be counted against demand.

	A negative ``Bin`` quantity contributes nothing.  It does not, and must
	not, add to what has to be sent — see the module docstring.
	"""
	return max(0.0, to_float(value, 0.0))


def coerce_days(value: Any, *, default: int, minimum: int, maximum: int) -> int:
	"""A day count from an HTTP query string, clamped to something sane.

	Blank, junk and zero all mean "not specified" and fall back to ``default``:
	a ``cover_days`` of 0 would suppress every suggestion, which is never what
	an empty field is trying to say.
	"""
	try:
		days = int(float(value))
	except (TypeError, ValueError):
		return default
	if days <= 0:
		return default
	return max(minimum, min(days, maximum))


def whole_jars(value: Any) -> int:
	"""Round a quantity down to countable units.

	Jars are sold in ``Nos``; half a jar cannot be put in a van.  Used for
	supply (what the factory has), never for demand — demand rounds *up*, see
	:func:`suggested_qty`.
	"""
	return max(0, int(math.floor(countable(value) + QTY_EPSILON)))


# ── Per-item, per-branch arithmetic ─────────────────────────────────────


def sells_per_day(*, qty_sold: Any, sales_days: Any) -> float:
	"""This branch's own daily sales rate for one jar.

	``qty_sold`` is the **net** quantity that left this warehouse over the
	window (returns carry a negative qty on a submitted Sales Invoice and so
	net themselves out).  A net-negative item — more returned than sold — is
	reported as a rate of zero rather than a negative one: "sells less than
	nothing per day" is not a demand signal anybody can act on.
	"""
	days = to_float(sales_days, 0.0)
	if days <= 0:
		return 0.0
	return round(max(0.0, to_float(qty_sold, 0.0)) / days, RATE_PRECISION)


def days_of_cover(*, on_hand: Any, rate: Any) -> float | None:
	"""Days this branch's shelf covers at its own selling rate.

	``None`` — not a sentinel — when the branch never sells the item.  The
	stored ``jarz_days_of_stock`` field writes ``999`` for that case, which
	makes "never sold here" and "huge pile" indistinguishable downstream.

	Stock at or below zero covers ``0.0`` days, never a negative number: "-17
	days of cover" means nothing to somebody loading a van.  The raw ``on_hand``
	travels beside this figure so the hole itself stays visible.
	"""
	rate = to_float(rate, 0.0)
	if rate <= 0:
		return None
	on_hand = to_float(on_hand, 0.0)
	if on_hand <= 0:
		return 0.0
	return round(on_hand / rate, COVER_PRECISION)


def suggested_qty(*, rate: Any, cover_days: Any, on_hand: Any) -> int:
	"""Whole jars to send so this branch holds ``cover_days`` of its own sales.

	``max(0, rate * cover_days - max(on_hand, 0))``, rounded **up** to a whole
	jar.  Rounding up because a shelf holding 5.6 days' worth of demand needs 6
	jars, and rounding down here is a shop that runs out on the last afternoon.

	The ``max(on_hand, 0)`` is the negative-stock floor and it is the whole
	reason this function exists as its own testable unit: with 26 negative bins
	on site, subtracting the raw figure would turn a counting error into a van
	load.  The epsilon keeps ``0.4 * 35`` (which floats to 14.000000000000002)
	from asking for a 15th jar nobody needs.
	"""
	target = to_float(rate, 0.0) * to_float(cover_days, 0.0)
	deficit = target - countable(on_hand)
	if deficit <= QTY_EPSILON:
		return 0
	return max(0, int(math.ceil(deficit - QTY_EPSILON)))


# ── Allocation ──────────────────────────────────────────────────────────

#: A shop-to-shop move smaller than this is not worth a trip.  Below it the
#: plan leaves the two shelves as they are.
MIN_MOVE_JARS = 3

#: A move is only suggested between two shops whose cover differs by at least
#: this many days.  Closer than that, the shops are already even enough and a
#: van trip would only shuffle jars.
MIN_MOVE_GAP_DAYS = 2


#: Below this many jars a day across every branch, a jar's sales history is too
#: thin to steer by (a new flavour sold twice in eight weeks): its jars are
#: levelled by count instead, so one early sale does not pull the whole batch
#: to one shop.
MIN_HISTORY_RATE = 0.2

#: A branch with no sales of a jar the other branches do sell is planned as if
#: it sold this share of the average selling branch.  Without it a branch with
#: no history -- a new shop, a jar it has not stocked yet -- would get none of
#: the factory's jars and have every jar on its shelf suggested away.
NO_HISTORY_RATE_SHARE = 0.25


def planning_rates(rates: Mapping[str, Any]) -> dict[str, float]:
	"""The jars/day each branch is planned on, from its real sales rate.

	The real rate where a branch sells the jar; :data:`NO_HISTORY_RATE_SHARE` of
	the average seller where it does not; and 1 for every branch when the jar
	has under :data:`MIN_HISTORY_RATE` of sales across all of them (level by
	count).  Only the plan uses these: the screen shows ``sells_per_day`` (itself
	the demand planning rate, retail + cafe, when ``services/demand_rates`` is on).
	"""
	clean = {str(k): max(0.0, to_float(v, 0.0)) for k, v in (rates or {}).items()}
	if not clean:
		return {}
	if sum(clean.values()) < MIN_HISTORY_RATE - QTY_EPSILON:
		return {key: 1.0 for key in clean}
	sellers = [rate for rate in clean.values() if rate > QTY_EPSILON]
	floor = NO_HISTORY_RATE_SHARE * (sum(sellers) / len(sellers))
	return {key: (rate if rate > QTY_EPSILON else floor) for key, rate in clean.items()}


def fill_to_equal_cover(
	entries: Mapping[str, Mapping[str, Any]],
	available: Any,
) -> dict[str, int]:
	"""Hand out **every** jar in ``available`` so the branches end up even.

	``entries`` is ``{warehouse: {"stock": jars it will hold, "rate": jars/day}}``;
	the return is ``{warehouse: whole jars to send}`` and always sums to exactly
	``whole_jars(available)``.

	**The factory is always emptied** (owner, 2026-12-01): a jar left in the
	factory store is a jar no customer can buy, so the whole pile goes out even
	when that takes a branch past its cover target.  The cover target still
	decides what a branch *needs* (``suggested_qty`` / ``short_by``, now 7 days
	of cover); it never caps what it is sent.

	**Lowest cover first, one jar at a time.**  Each jar goes to the branch with
	the fewest days of cover at that moment (stock / sales rate).  That is
	water-filling: the emptiest shop is raised first, then it and the next one
	rise together, so every branch ends at the same number of days — the
	proportional split it replaces gave a shop that started high just as big a
	share as one that started empty (2026-11-30: Lotus Large went 30 / 4 / 2,
	leaving Nasr City on 8 days and 6th of October on 17).

	The ``rate`` here is already the *planning* rate (:func:`planning_rates`): a
	branch that does not sell the jar is given a floor of
	:data:`NO_HISTORY_RATE_SHARE` of the average selling branch, so it still
	receives jars, just later than the shops that really sell it.  When the
	whole chain sells the jar under :data:`MIN_HISTORY_RATE`, every branch is
	planned at 1 and the jars are levelled by count.  Only a caller that passes a
	raw ``rate`` of 0 for every branch gets the by-count fallback from here, and
	a branch with a raw 0 beside a branch with a positive rate gets nothing.
	``stock`` may be negative (a branch that owes more jars than it holds, or is
	below its cafe buffer): it is simply the lowest cover and is served first.
	"""
	keys = sorted(str(k) for k in (entries or {}))
	out = {key: 0 for key in keys}
	pool = whole_jars(available)
	if not keys or pool <= 0:
		return out

	rate = {key: max(0.0, to_float((entries[key] or {}).get("rate"), 0.0)) for key in keys}
	stock = {key: to_float((entries[key] or {}).get("stock"), 0.0) for key in keys}
	if sum(rate.values()) <= QTY_EPSILON:
		rate = {key: 1.0 for key in keys}

	heap = [
		(stock[key] / rate[key], -rate[key], key)
		for key in keys
		if rate[key] > QTY_EPSILON
	]
	heapq.heapify(heap)
	for _ in range(pool):
		_cover, neg_rate, key = heapq.heappop(heap)
		out[key] += 1
		heapq.heappush(heap, ((stock[key] + out[key]) / rate[key], neg_rate, key))
	return out


# ── Warehouse selection ─────────────────────────────────────────────────


def is_selling_warehouse(
	warehouse: Any,
	warehouse_type: Any = None,
	*,
	is_group: Any = 0,
	disabled: Any = 0,
) -> bool:
	"""Whether this warehouse is a shop that sells jars to customers.

	A selling warehouse is non-group, not disabled, and not one of the
	factory-side stores.  The rule is stated by exclusion rather than by a list
	of branch names on purpose: hard-coding ``Nasr city - J`` means the next
	branch to open is invisible to this screen until somebody edits Python.

	WIP and Rejected are **not** decided here — the caller injects
	``production_planning.is_non_sellable_warehouse`` for those (see
	:func:`select_selling_warehouses`) so that rule keeps exactly one
	definition in the codebase.
	"""
	if int(to_float(is_group, 0.0)) or int(to_float(disabled, 0.0)):
		return False

	name = str(warehouse or "").strip()
	if not name:
		return False

	wtype = str(warehouse_type or "").strip()
	if wtype in NON_SELLING_WAREHOUSE_TYPES:
		return False

	haystack = f"{wtype} {name}".lower()
	return not any(hint in haystack for hint in NON_SELLING_WAREHOUSE_NAME_HINTS)


def select_selling_warehouses(
	rows: Sequence[Mapping[str, Any]],
	*,
	source_warehouse: Any,
	also_excluded: Callable[[Any, Any], bool] | None = None,
	branch_labels: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
	"""Turn raw ``Warehouse`` rows into the branches this plan ships to.

	``rows`` are ``{name, warehouse_type, is_group, disabled}``.  The factory
	store itself is dropped — it is the source, and a plan telling the factory
	to ship to the factory is noise.

	``also_excluded`` is the WIP/Rejected predicate, injected rather than
	reimplemented: ``production_planning.is_non_sellable_warehouse`` is the one
	definition of that rule in this codebase and it lives in a module that
	imports ``frappe``, which this one must not.  Injection keeps both true.

	``branch_labels`` maps a warehouse to the operational branch name (from the
	POS Profile).  When a warehouse has no profile the label falls back to the
	warehouse name with its company abbreviation stripped, which is exactly the
	``Branch`` record name on this site ("Nasr city - J" -> "Nasr city").
	"""
	source = str(source_warehouse or "").strip()
	labels = {str(k): str(v) for k, v in (branch_labels or {}).items()}

	out: list[dict[str, Any]] = []
	for row in rows or []:
		name = str(row.get("name") or row.get("warehouse") or "").strip()
		if not name or name == source:
			continue
		# A warehouse an enabled POS Profile sells from IS a branch, and that
		# is a far better answer than any rule about names.  It is also
		# self-maintaining: opening a branch means creating its profile, and
		# the plan picks the new shop up with no code change.  The name-based
		# exclusion below is only the fallback for a site that has no profiles
		# yet -- keeping it as the primary rule would have quietly hidden a
		# future branch called something like "Maadi Stores - J", because
		# "stores" is one of the factory-side hints.
		if labels:
			if name not in labels:
				continue
			if int(to_float(row.get("is_group"), 0.0)) or int(to_float(row.get("disabled"), 0.0)):
				continue
		elif not is_selling_warehouse(
			name,
			row.get("warehouse_type"),
			is_group=row.get("is_group"),
			disabled=row.get("disabled"),
		):
			continue
		if also_excluded is not None and also_excluded(name, row.get("warehouse_type")):
			continue
		out.append({"warehouse": name, "branch": labels.get(name) or strip_abbr(name)})

	out.sort(key=lambda entry: (entry["branch"].lower(), entry["warehouse"].lower()))
	return out


def strip_abbr(warehouse: Any) -> str:
	"""``"Nasr city - J"`` -> ``"Nasr city"``.

	ERPNext suffixes every warehouse with " - <company abbr>".  Only the last
	segment is removed, and only when something is left over, so a warehouse
	genuinely named "- J" is returned unchanged rather than blanked.
	"""
	name = str(warehouse or "").strip()
	head, sep, _tail = name.rpartition(" - ")
	return head.strip() if sep and head.strip() else name


# ── Payload composition ─────────────────────────────────────────────────


def build_branch_item_row(
	item: Mapping[str, Any],
	*,
	on_hand: Any,
	qty_sold: Any,
	sales_days: int,
	cover_days: int,
	reserved: Any = 0,
	incoming: Any = 0,
	outgoing: Any = 0,
	demand: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""One jar, at one branch: what is there, what sells, what it needs.

	``demand`` is this branch x jar's entry from ``services/demand_rates`` (in-stock
	rate split into retail and cafe, plus the cafe buffer).  When given,
	``sells_per_day`` *is* its ``planning_rate`` (retail + cafe) and the extra
	figures travel beside it; the buffer is jars held back on the shelf for a
	cafe order, so it is added to what the branch needs.  Without it the row is
	the old ``qty_sold / sales_days`` one.

	``send_now`` / ``short_by`` / ``available_at_source`` are filled in later by
	:func:`apply_allocation`, because what this branch receives is not knowable
	until every branch's stock of the same jar is known.

	``on_hand`` is the Bin.  ``reserved`` is the jars already sold on an invoice
	whose Delivery Note has not posted yet: a POS invoice here never moves stock
	(``update_stock=0``), the Delivery Note at dispatch does, so until then a sold
	jar is still in the Bin.  Those jars belong to a customer, not to the shelf,
	so the row's ``on_hand`` - the "Has" the screen shows - is the Bin minus
	them.  ``shelf_qty`` keeps the raw Bin.

	``incoming`` is the jars already on a pending handover to this branch (from
	the factory or another shop).  A pending handover moves no stock until the
	branch confirms it, so without this the branch would be asked for the same
	jars twice; they count towards what it needs, not towards "Has".
	``outgoing`` is the mirror image: jars this branch has already been asked
	to hand to another shop.  They are still on its shelf but no longer its.
	"""
	shelf_value = to_float(on_hand, 0.0)
	reserved_value = max(0.0, to_float(reserved, 0.0))
	incoming_value = max(0.0, to_float(incoming, 0.0))
	outgoing_value = max(0.0, to_float(outgoing, 0.0))
	on_hand_value = shelf_value - reserved_value
	if demand:
		rate = round(max(0.0, to_float(demand.get("planning_rate"), 0.0)), RATE_PRECISION)
		buffer_value = max(0.0, to_float(demand.get("cafe_buffer"), 0.0))
	else:
		rate = sells_per_day(qty_sold=qty_sold, sales_days=sales_days)
		buffer_value = 0.0
	# Same rule as :func:`suggested_qty`, against the free stock: jars already
	# sold are owed on top of the cover target.  The negative floor applies to
	# the Bin (a counting error), not to the reservation: a branch holding 3
	# with 5 sold really is 2 jars short.  (Unlike :func:`level_stock`, the
	# Bin is floored first here: ``suggested_qty`` is the production signal
	# and keeps its established contract.)
	deficit = (
		to_float(rate, 0.0) * to_float(cover_days, 0.0)
		+ buffer_value
		- (countable(shelf_value) - reserved_value + incoming_value - outgoing_value)
	)
	suggested = 0 if deficit <= QTY_EPSILON else int(math.ceil(deficit - QTY_EPSILON))
	row = {
		"item_code": str(item.get("item_code") or ""),
		"item_name": str(item.get("item_name") or item.get("item_code") or ""),
		"stock_uom": str(item.get("stock_uom") or ""),
		"item_group": str(item.get("item_group") or ""),
		"jar_size": jar_size(item.get("item_group")),
		"on_hand": on_hand_value,
		"shelf_qty": shelf_value,
		"reserved_qty": reserved_value,
		"incoming_qty": incoming_value,
		"outgoing_qty": outgoing_value,
		# Reported, never subtracted.  This is the flag that says "go count
		# this shelf", and it is the only place the raw negative does any work.
		"stock_is_negative": shelf_value < 0,
		"sells_per_day": rate,
		"days_of_cover": days_of_cover(on_hand=on_hand_value, rate=rate),
		"target_days": int(cover_days),
		"suggested_qty": suggested,
		"available_at_source": 0.0,
		"send_now": 0,
		"short_by": 0,
		# Filled by :func:`plan_branch_moves` once the factory's share is known.
		"spare_qty": 0,
		"move_in": [],
		"move_out": [],
		"cover_after_days": None,
	}
	if demand:
		# Additive: older clients ignore these, ``sells_per_day`` stays the
		# figure the screen shows.
		row["retail_rate"] = round(to_float(demand.get("retail_rate"), 0.0), RATE_PRECISION)
		row["cafe_rate"] = round(to_float(demand.get("cafe_rate"), 0.0), RATE_PRECISION)
		row["cafe_buffer"] = buffer_value
		row["in_stock_days"] = int(to_float(demand.get("in_stock_days"), 0.0))
	return row


def cafe_buffer(row: Mapping[str, Any]) -> float:
	"""Jars the branch keeps on the shelf for a typical cafe order (0 if none)."""
	return max(0.0, to_float(row.get("cafe_buffer"), 0.0))


def level_stock(row: Mapping[str, Any]) -> float:
	"""What the branch will hold once what is already coming arrives.

	``max(0, Bin + incoming) - reserved - outgoing``.  Only the stock part is
	floored, and only after what is coming is added: Bin -10 with 15 coming
	holds 5 jars, not 15, while a negative Bin on its own is a counting error
	and never demand.

	Jars already sold (or promised to another shop) are owed for real, so they
	may take the figure **below 0**.  Flooring that at 0 hid the debt until a
	load was on its way: Dokki with 1 Mango Medium and 16 sold was offered 27 as
	if it owed nothing, then once those 27 were sent the 15 came back and the
	screen held 8 more for Dokki, so branch-by-branch sending left jars in the
	factory (2026-12-31).  Unfloored, sending a branch exactly what it was
	offered leaves every other offer unchanged (a miscounted Bin aside).
	"""
	stock = to_float(row.get("shelf_qty"), 0.0) + max(0.0, to_float(row.get("incoming_qty"), 0.0))
	return (
		max(0.0, stock)
		- max(0.0, to_float(row.get("reserved_qty"), 0.0))
		- max(0.0, to_float(row.get("outgoing_qty"), 0.0))
	)


def levelling_stock(row: Mapping[str, Any]) -> float:
	"""The stock a branch is levelled on: :func:`level_stock` less its cafe buffer.

	May be negative: a shop that owes more jars than it holds, or holds less than
	its cafe buffer, is "below zero" and is served first.
	"""
	return level_stock(row) - cafe_buffer(row)


def physical_free(row: Mapping[str, Any]) -> float:
	"""Jars on this shelf now that belong to nobody else.

	The Bin (negative floored) less jars sold and not dispatched, less jars
	already promised to another shop on a pending handover.  The only stock a
	branch can give away: jars still on their way to it are not on the shelf.
	"""
	return (
		countable(row.get("shelf_qty"))
		- max(0.0, to_float(row.get("reserved_qty"), 0.0))
		- max(0.0, to_float(row.get("outgoing_qty"), 0.0))
	)


def is_worth_showing(row: Mapping[str, Any]) -> bool:
	"""Whether a row carries any signal at all.

	Every jar crossed with every branch is mostly zeroes — an item a branch has
	never stocked and never sold says nothing and would bury the rows that do.
	A row survives when it needs stock, has stock, sells, or is being sent or
	moved something: anything an operator could act on or query.
	"""
	return bool(
		int(row.get("suggested_qty") or 0) > 0
		or to_float(row.get("on_hand"), 0.0) != 0.0
		or to_float(row.get("sells_per_day"), 0.0) > 0
		or int(row.get("send_now") or 0) > 0
		or row.get("move_in")
		or row.get("move_out")
	)


def apply_allocation(
	rows_by_warehouse: Mapping[str, Mapping[str, dict[str, Any]]],
	source_available: Mapping[str, Any],
) -> None:
	"""Fill ``available_at_source`` / ``send_now`` / ``short_by``, in place.

	``rows_by_warehouse`` is ``{warehouse: {item_code: row}}``.  Allocation runs
	once **per item across all branches** — the only level at which "who is
	lowest" is visible — and hands out the factory's whole stock of the jar
	(see :func:`fill_to_equal_cover`).
	"""
	item_codes = {code for rows in rows_by_warehouse.values() for code in rows.keys()}

	for code in item_codes:
		available = countable(source_available.get(code))
		present = {warehouse: rows[code] for warehouse, rows in rows_by_warehouse.items() if code in rows}
		rates = planning_rates({warehouse: row["sells_per_day"] for warehouse, row in present.items()})
		entries = {
			warehouse: {"stock": levelling_stock(row), "rate": rates[warehouse]} for warehouse, row in present.items()
		}
		granted = fill_to_equal_cover(entries, available)
		for warehouse, rows in rows_by_warehouse.items():
			row = rows.get(code)
			if row is None:
				continue
			send_now = int(granted.get(warehouse, 0))
			row["available_at_source"] = available
			row["send_now"] = send_now
			# Stated, not hidden: what this branch still needs once the
			# factory is empty.  That number is the signal to *produce*.
			row["short_by"] = max(0, int(row["suggested_qty"]) - send_now)


def plan_branch_moves(
	rows_by_warehouse: Mapping[str, Mapping[str, dict[str, Any]]],
	labels: Mapping[str, str],
) -> list[dict[str, Any]]:
	"""Even the branches out between themselves once the factory is empty.

	Runs after :func:`apply_allocation`.  Per jar, every branch's stock after
	the factory's load (``level_stock + send_now``) is compared on **days of
	cover**, and jars move from the shops above the common level to the shops
	below it until all are equal.  This replaces "a branch gives only what it
	holds above its own cover target", which never moved a jar when every
	shop was low (2026-11-30: Dokki on 13.8 days of Chocolate Hazelnut Large,
	Nasr City on 4.1, and no move suggested).

	Three guards keep it to moves worth a trip:

	* the receiver is below its cover target — a shop that already has enough
	  is not topped up from another shop;
	* the giver has at least :data:`MIN_MOVE_GAP_DAYS` more cover than the
	  receiver;
	* a move is at least :data:`MIN_MOVE_JARS` jars.

	A giver only gives jars physically on its shelf now (:func:`physical_free`),
	never jars still on their way to it.  The neediest receiver is served first, from the
	giver with the most cover, which keeps a move to as few vans as possible.
	Fills ``spare_qty``, ``move_in``, ``move_out`` and ``cover_after_days`` in
	place and returns the flat list.
	"""
	moves: list[dict[str, Any]] = []
	item_codes = sorted({code for rows in rows_by_warehouse.values() for code in rows})
	for code in item_codes:
		present = {warehouse: rows[code] for warehouse, rows in rows_by_warehouse.items() if code in rows}
		after: dict[str, float] = {}
		real_rate: dict[str, float] = {}
		for warehouse, row in present.items():
			row["spare_qty"] = 0
			after[warehouse] = levelling_stock(row) + int(row.get("send_now") or 0)
			real_rate[warehouse] = max(0.0, to_float(row.get("sells_per_day"), 0.0))
		rate = planning_rates(real_rate)
		# A shop that neither sells the jar nor holds any takes no part in
		# levelling between shops: nobody would deliver its share, so counting
		# it would only lower everyone else's level.
		levelled = [w for w in present if real_rate[w] > QTY_EPSILON or after[w] > QTY_EPSILON]

		total_rate = sum(rate[w] for w in levelled)
		total_stock = sum(max(0.0, after[w]) for w in levelled)
		if total_rate > QTY_EPSILON and total_stock > QTY_EPSILON:
			level = total_stock / total_rate
			days = {w: (after[w] / rate[w]) if rate[w] > QTY_EPSILON else math.inf for w in present}

			capacity: dict[str, int] = {}
			for warehouse in levelled:
				row = present[warehouse]
				surplus = after[warehouse] - rate[warehouse] * level
				give = min(
					int(math.floor(surplus + QTY_EPSILON)),
					whole_jars(physical_free(row) - cafe_buffer(row)),
				)
				if give > 0:
					capacity[warehouse] = give
					row["spare_qty"] = give

			need: dict[str, int] = {}
			for warehouse in levelled:
				row = present[warehouse]
				# Only a shop that really sells the jar is topped up from
				# another shop; one with no history is fed by the factory.
				if real_rate[warehouse] <= QTY_EPSILON:
					continue
				if days[warehouse] >= int(row.get("target_days") or 0) - QTY_EPSILON:
					continue
				gap = int(math.floor(rate[warehouse] * level - after[warehouse] + QTY_EPSILON))
				if gap > 0:
					need[warehouse] = gap

			for to_wh in sorted(need, key=lambda w: (days[w], -need[w], w)):
				for from_wh in sorted(capacity, key=lambda w: (-days[w], w)):
					if need[to_wh] <= 0:
						break
					if days[from_wh] - days[to_wh] < MIN_MOVE_GAP_DAYS - QTY_EPSILON:
						break
					give = min(need[to_wh], capacity[from_wh])
					if give < MIN_MOVE_JARS:
						continue
					capacity[from_wh] -= give
					need[to_wh] -= give
					after[from_wh] -= give
					after[to_wh] += give
					# The gap guard is checked on the shelves as they now are.
					for moved in (from_wh, to_wh):
						days[moved] = after[moved] / rate[moved] if rate[moved] > QTY_EPSILON else math.inf
					to_row = present[to_wh]
					line = {
						"item_code": code,
						"item_name": to_row.get("item_name") or code,
						"jar_size": to_row.get("jar_size") or "",
						"from_warehouse": from_wh,
						"from_branch": labels.get(from_wh) or strip_abbr(from_wh),
						"to_warehouse": to_wh,
						"to_branch": labels.get(to_wh) or strip_abbr(to_wh),
						"qty": give,
					}
					to_row["move_in"].append({k: line[k] for k in ("from_warehouse", "from_branch", "qty")})
					present[from_wh]["move_out"].append(
						{"to_warehouse": to_wh, "to_branch": line["to_branch"], "qty": give}
					)
					moves.append(line)

		for warehouse, row in present.items():
			# Real jars on the shelf, buffer included.
			row["cover_after_days"] = days_of_cover(
				on_hand=after[warehouse] + cafe_buffer(row), rate=real_rate[warehouse]
			)
	return moves


def summarise(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
	"""The four numbers a branch card shows above its item list."""
	return {
		"items_below_cover": sum(1 for row in rows if int(row.get("suggested_qty") or 0) > 0),
		"total_suggested": float(sum(int(row.get("suggested_qty") or 0) for row in rows)),
		"total_send_now": float(sum(int(row.get("send_now") or 0) for row in rows)),
		"negative_bins": sum(1 for row in rows if row.get("stock_is_negative")),
	}


def split_pending(
	pending: Mapping[tuple[str, str, str], Any] | None,
	source_warehouse: Any,
) -> tuple[dict[str, float], dict[tuple[str, str], float], dict[tuple[str, str], float]]:
	"""Pending handovers -> (factory out per item, branch out, branch in).

	``pending`` is keyed ``(from_warehouse, to_warehouse, item_code)``.  Jars on
	a pending handover are still in the giver's Bin but already promised, so
	they come off the giver (the factory's free pile, or a shop's spare) and
	onto the receiver's ``incoming``.  Kept exact (not whole jars) so the
	board's free figure is the one ``submit_transfer`` checks against.
	"""
	source = str(source_warehouse or "").strip()
	factory_out: dict[str, float] = {}
	branch_out: dict[tuple[str, str], float] = {}
	branch_in: dict[tuple[str, str], float] = {}
	for (from_wh, to_wh, code), qty in (pending or {}).items():
		jars = countable(qty)
		if jars <= QTY_EPSILON:
			continue
		if source and from_wh == source:
			factory_out[code] = factory_out.get(code, 0) + jars
		else:
			branch_out[(from_wh, code)] = branch_out.get((from_wh, code), 0) + jars
		branch_in[(to_wh, code)] = branch_in.get((to_wh, code), 0) + jars
	return factory_out, branch_out, branch_in


def build_plan(
	*,
	generated_on: str,
	company: str | None,
	source_warehouse: str | None,
	cover_days: int,
	sales_days: int,
	items: Sequence[Mapping[str, Any]],
	branches: Sequence[Mapping[str, Any]],
	source_available: Mapping[str, Any],
	on_hand: Mapping[tuple[str, str], Any],
	sold: Mapping[tuple[str, str], Any],
	notice: str | None = None,
	pending_moves: Mapping[tuple[str, str, str], Any] | None = None,
	reserved: Mapping[tuple[str, str], Any] | None = None,
	rates: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
	"""The whole endpoint payload, from plain data.  No database, no frappe.

	``on_hand`` and ``sold`` are keyed ``(warehouse, item_code)`` — the two
	batched reads in ``api/replenishment.py`` produce exactly that shape.
	``rates`` is ``services.demand_rates`` output keyed the same way; a branch x
	jar found in it is planned on its ``planning_rate`` (a missing one on the old
	``sold / sales_days`` rate).  ``pending_moves`` is every pending handover into a branch, from the factory
	or from another branch (see :func:`split_pending`).

	Every ``send_now`` line is directly the shape
	``jarz_pos.api.transfer.submit_transfer`` expects
	(``{"item_code": ..., "qty": ...}``), so the screen hands this payload
	straight to the existing write path rather than growing a second one.
	"""
	catalogue = [item for item in (items or []) if str(item.get("item_code") or "").strip()]
	factory_out, branch_out, branch_in = split_pending(pending_moves, source_warehouse)

	# The factory's free pile: its Bin less what pending handovers already
	# promised.  A negative Bin is floored, never treated as stock.
	free_at_source = {
		str(code): max(0.0, countable(qty) - factory_out.get(str(code), 0))
		for code, qty in (source_available or {}).items()
	}

	rows_by_warehouse: dict[str, dict[str, dict[str, Any]]] = {}
	for branch in branches or []:
		warehouse = str(branch.get("warehouse") or "").strip()
		if not warehouse:
			continue
		rows_by_warehouse[warehouse] = {
			str(item["item_code"]): build_branch_item_row(
				item,
				on_hand=on_hand.get((warehouse, str(item["item_code"]))),
				qty_sold=sold.get((warehouse, str(item["item_code"]))),
				sales_days=sales_days,
				cover_days=cover_days,
				reserved=(reserved or {}).get((warehouse, str(item["item_code"]))),
				incoming=branch_in.get((warehouse, str(item["item_code"]))),
				outgoing=branch_out.get((warehouse, str(item["item_code"]))),
				demand=(rates or {}).get((warehouse, str(item["item_code"]))),
			)
			for item in catalogue
		}

	apply_allocation(rows_by_warehouse, free_at_source)
	labels = {
		str(b.get("warehouse") or "").strip(): str(b.get("branch") or "").strip()
		or strip_abbr(b.get("warehouse"))
		for b in branches or []
		if str(b.get("warehouse") or "").strip()
	}
	branch_moves = plan_branch_moves(rows_by_warehouse, labels)

	branch_payloads: list[dict[str, Any]] = []
	for branch in branches or []:
		warehouse = str(branch.get("warehouse") or "").strip()
		if not warehouse:
			continue
		rows = [row for row in rows_by_warehouse.get(warehouse, {}).values() if is_worth_showing(row)]
		rows.sort(
			key=lambda row: (
				-int(row.get("send_now") or 0),
				-int(row.get("suggested_qty") or 0),
				-to_float(row.get("sells_per_day"), 0.0),
				str(row.get("item_name") or ""),
			)
		)
		branch_payloads.append(
			{
				"warehouse": warehouse,
				"branch": str(branch.get("branch") or strip_abbr(warehouse)),
				"items": rows,
				"summary": summarise(rows),
			}
		)

	every_row = [row for payload in branch_payloads for row in payload["items"]]
	summary = summarise(every_row)
	summary["branches"] = len(branch_payloads)
	summary["total_short_by"] = float(sum(int(row.get("short_by") or 0) for row in every_row))
	# Jars no branch was given.  Zero whenever there is at least one branch:
	# the factory is always emptied.
	sent: dict[str, int] = {}
	for row in every_row:
		sent[row["item_code"]] = sent.get(row["item_code"], 0) + int(row.get("send_now") or 0)
	summary["left_in_factory"] = float(
		sum(max(0, whole_jars(qty) - sent.get(code, 0)) for code, qty in free_at_source.items())
	)

	return {
		"generated_on": generated_on,
		"company": company,
		"cover_days": int(cover_days),
		"sales_days": int(sales_days),
		"source": {
			"warehouse": source_warehouse,
			# Free jars: the Bin less pending handovers out of the factory.
			"available": {str(code): qty for code, qty in free_at_source.items()},
			"pending_out": {str(code): float(qty) for code, qty in factory_out.items()},
		},
		"branches": branch_payloads,
		# Shop-to-shop moves that even the branches out once the factory is
		# empty.  Suggestions: each one is sent through ``submit_transfer`` as a
		# pending handover the receiving branch confirms, the same path every
		# branch transfer takes.  Moves already requested and still pending are
		# not suggested again.
		"branch_moves": branch_moves,
		"summary": summary,
		"notice": notice,
	}
