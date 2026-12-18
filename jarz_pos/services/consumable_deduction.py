"""
Automatic consumable stock deduction when a Sales Invoice transitions to "Out for Delivery".

Jars are counted per size from the invoice lines' Item Group: Small (147 ml),
Medium (212 ml, also the "Meduim" typo spelling) and Large (330 ml).

Items deducted per RETAIL order (any ``custom_order_purpose`` other than
"B2B Supply"):
  - covier          : 1 per jar (small + medium + large)
  - colored bag     : ceil(large_qty / 5 + medium_qty / 7 + small_qty / 10)
  - Nylon Inside bag: same count as colored bag

Items deducted per "B2B Supply" order — the jars ship in cartons, so NO covier,
colored bag or Nylon Inside bag:
  - B2B Carton      : ceil(medium_qty / 12 + large_qty / 8 + small_qty / 20)

Tiramisu Bowls (Item Group "Bowl", B2B product) ship one per "30*30 carton", on
either path and ADDITIVE to the jar lines above: 1 x "30*30 carton" per bowl.
Bowls never count in the covier / bag / B2B Carton formulas, and an order of
bowls only is deducted too (it no longer returns early).

Stock is deducted from the shipping branch's own warehouse first (the
``custom_kanban_profile`` POS Profile's warehouse, see ``_get_branch_warehouse``
— since late October 2026 the branches hold and count their consumables), and
whatever the branch cannot cover from the item's central store (resolved per
item via ``jarz_pos.utils.warehouse_utils.resolve_purchase_warehouse`` — see
``_get_warehouse``): ``Consumables - J`` for the Consumable items and
``Raw Material - J`` for ``B2B Carton`` (Item Group "Packaging"). A Material
Issue Stock Entry is created and its name stored on the invoice so it can be
cancelled if the invoice is later cancelled. Branch top-ups from the centre
must be recorded as transfers, or the centre is never reduced for them.

(The 2026-09-06 incident below is about the branch stores of THAT time, which
had never received a consumable. The branch-first order of 2026-12-01 is safe
because ``_build_coverable_lines`` only takes what a Bin actually holds.)

These handlers are registered in hooks.py doc_events["Sales Invoice"].

Production incident (2026-09-06), which is why this file looks the way it
does:

* 167 invoices reached "Out for Delivery" since 2026-08-26; 167 Stock Entries
  were attempted; **0 succeeded**. 169 Stock Entries were found sitting at
  ``docstatus=1`` with **zero GL Entries** — the previous ``_get_warehouse``
  resolved the invoice's POS Profile warehouse (a branch finished-goods
  store), which has never in the site's history received any Consumable-group
  stock, so the negative-stock guard refused every issue.

  The partial write is worse than "nothing posted", and the shape matters if
  you are cleaning it up: ``update_stock_ledger()`` DID write a Stock Ledger
  Entry for the first line (``covier``) on each of those 169 documents — 169
  zero-value rows summing to exactly ``-919`` — and only THEN raised during
  the valuation recompute, before ``make_gl_entries()`` ran. Nothing rolled
  it back, so the request committed the half-written document. ERPNext's
  ``update_bin_qty`` sits after the raising call, so the branch Bins never
  accumulated: they read ``-2 / -5 / -4`` against an SLE sum of ``-919``.
  Bin and ledger disagree by 908 units, and both figures are fiction.
  ``_create_material_issue``'s savepoint is what stops this recurring; the
  169 documents already on disk need their own remediation and are NOT
  repaired by deploying this file.
* ``Nylon Inside bag`` has no ``Bin`` rows anywhere (it has never been
  purchased), so even pointing at the right warehouse is not enough: a naive
  fix would just move the 100% failure rate onto that item and take the two
  good lines down with it, because ERPNext aborts the whole Stock Entry's
  ``make_sl_entries`` on the first row it cannot post. ``_create_material_issue``
  now pre-checks ``Bin.actual_qty`` per line and drops what it cannot cover
  instead of letting one dead item sink the other two.
* ``custom_consumable_stock_entry`` was populated on 0 invoices because it was
  only assigned *after* the call that raised, so
  ``reverse_consumable_deduction_on_cancel`` could never find it. It is now
  persisted the moment the Stock Entry submits successfully.
* The failure was unrecoverable: ``stamp_out_for_delivery_flag`` runs right
  after this hook and sets ``custom_was_out_for_delivery=1`` permanently — the
  very first guard this handler checks — so a bare ``frappe.log_error`` (which
  nobody watches) meant the feature ran at 0% success for 11 days completely
  unnoticed. See ``_notify_deduction_failure`` for the human-visible signal
  added alongside the log.

KNOWN AND DELIBERATE LIMITATION — read before trusting these numbers
--------------------------------------------------------------------
``_notify_deduction_failure`` fires only when NOTHING could be posted. A
partial result — a line dropped for zero stock, or clamped to the quantity on
hand — returns successfully and therefore alerts nobody. Two live consequences:

* ``Nylon Inside bag`` was never purchased centrally, so until 2026-12-01 it
  was dropped on EVERY order — one ``no stock`` Error Log row per order. Drops
  now come from the branch first and are written once per item per day
  (``_log_daily``), so an unstocked item shows as one row listing its orders.
* Once ``Consumables - J`` runs low (covier 7000 on hand against ~89/day, so
  roughly late November 2026 at current volume) the clamp starts under-booking
  consumption silently. The order still ships with the consumables physically
  used; the ledger records less. That is a slower, opposite-signed version of
  the very drift this module was rewritten to stop.

Neither is fixed here. Fixing it properly means alerting on drop/clamp too,
with throttling so ~18 identical alerts a day do not simply retrain everyone to
ignore the new signal as well — which needs its own test design. The operator
action (purchase ``Nylon Inside bag`` into ``Consumables - J``) removes the
first case entirely and is the cheaper half.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from typing import Any, Optional

try:
	import frappe
except Exception:  # pragma: no cover
	frappe = None  # type: ignore

_COUVERT_ITEM = "covier"
_COLORED_BAG_ITEM = "colored bag"
_NYLON_BAG_ITEM = "Nylon Inside bag"
_B2B_CARTON_ITEM = "B2B Carton"
#: The carton one Tiramisu Bowl ships in (Item Group "Consumable"); 1 per bowl.
_BOWL_CARTON_ITEM = "30*30 carton"

#: ``Sales Invoice.custom_order_purpose`` of a wholesale order: its jars ship in
#: cartons, not in retail bags.
_B2B_ORDER_PURPOSE = "B2B Supply"

# Jars per bag / per carton, by size.
_JARS_PER_BAG = {"small": 10, "medium": 7, "large": 5}
_JARS_PER_CARTON = {"small": 20, "medium": 12, "large": 8}

# Float noise guard for ceil(): 3/7 + 4/7 must be 1 bag, not 2.
_CEIL_EPSILON = 1e-9

# ``Error Log.method`` is a Data column -- varchar(140) -- and
# ``BaseDocument._validate_length`` THROWS on overflow rather than truncating.
_ERROR_LOG_TITLE_MAX = 140


def _log(title: str, message: str) -> None:
	"""Write an Error Log row without ever being able to raise.

	Two traps this exists to close, both of which bit this exact module:

	1. ``frappe.log_error(a, b)`` only swaps its arguments when ``"\\n" in a``
	   (see ``frappe/utils/error.py``). A single-line first argument therefore
	   stays the TITLE and is written to ``Error Log.method`` -- varchar(140),
	   validated with a throw, not a truncate. The natural
	   ``f"Consumable deduction: {item} has {n} on hand in {wh} for {inv}..."``
	   is 155 characters, so the drop path would have raised
	   ``CharacterLengthExceededError`` on the very line meant to make a
	   missing item survivable -- outside the savepoint, aborting the whole
	   deduction. Keyword arguments make the mapping explicit and the title is
	   clamped regardless.
	2. This handler is fire-and-forget: it must never raise into
	   ``on_update_after_submit`` or it blocks dispatch. Logging is not worth
	   an order, so a failure to log is swallowed.
	"""
	if frappe is None:  # pragma: no cover - import guard
		return
	try:
		frappe.log_error(
			title=str(title or "consumable_deduction")[:_ERROR_LOG_TITLE_MAX],
			message=str(message or ""),
		)
	except Exception:
		pass


def _log_daily(title: str, header: str, line: str) -> None:
	"""One Error Log row per *title* per day; each later call appends *line* to it.

	A dropped consumable used to write one row per order — 552 identical
	``no stock`` rows for ``Nylon Inside bag`` in 15 days, about 90% of the
	production-area Error Log, burying the failures worth reading. The day's
	first occurrence creates the row (*header* + *line*); the rest append their
	*line*, so the row still lists every affected order for a catch-up entry.

	Never raises: falls back to a plain :func:`_log` row if the lookup or the
	append fails. Two orders racing the first write can produce two rows for
	one day; that is acceptable, the point is dozens, not one per order.
	"""
	if frappe is None:  # pragma: no cover - import guard
		return
	title = str(title or "consumable_deduction")[:_ERROR_LOG_TITLE_MAX]
	try:
		today = frappe.utils.today()
		existing = frappe.db.get_value(
			"Error Log",
			{"method": title, "creation": [">=", today]},
			"name",
		)
		if existing:
			frappe.db.sql(
				"update `tabError Log` set error = concat(ifnull(error, ''), %s), seen = 0 where name = %s",
				("\n" + str(line or ""), existing),
			)
			return
	except Exception:
		pass
	_log(title, f"{header}\n\n{line}")


_SMALL_GROUPS = {"Small"}
_MEDIUM_GROUPS = {"Medium", "Meduim"}  # second spelling is a known data typo
_LARGE_GROUPS = {"Large"}
_BOWL_GROUPS = {"Bowl"}


# ---------------------------------------------------------------------------
# Public hook handlers
# ---------------------------------------------------------------------------


def deduct_consumables_on_ofd(doc: Any, method: str | None = None) -> None:
	"""Create a Material Issue SE for consumables when the invoice first goes Out for Delivery.

	Safe no-op on every subsequent save — guarded by custom_was_out_for_delivery.
	Errors are logged AND surfaced to a human (see ``_notify_deduction_failure``)
	but never re-raised, so a stock shortfall can never block the OFD state
	transition it hangs off of.
	"""
	if not frappe or not doc or not getattr(doc, "name", None):
		return
	try:
		# Guard: already processed on a previous save
		if int(getattr(doc, "custom_was_out_for_delivery", 0) or 0):
			return

		current_state = str(
			getattr(doc, "custom_sales_invoice_state", None)
			or getattr(doc, "sales_invoice_state", None)
			or ""
		).strip()
		if current_state != "Out for Delivery":
			return

		# Guard: SE already created (double-fire safety)
		existing_se = frappe.db.get_value("Sales Invoice", doc.name, "custom_consumable_stock_entry")
		if existing_se:
			return

		small_qty, medium_qty, large_qty = _calc_jar_quantities(doc)
		requested = _requested_consumables(
			bowl_qty=_calc_bowl_quantity(doc),
			small_qty=small_qty,
			medium_qty=medium_qty,
			large_qty=large_qty,
			is_b2b=_is_b2b_supply(doc),
		)
		if not requested:
			return  # no jars or bowls in this order — nothing to deduct

		company = str(getattr(doc, "company", "") or "").strip()
		if not company:
			_log(
				"consumable_deduction: missing company",
				f"Consumable deduction skipped for {doc.name}: invoice has no company.",
			)
			_notify_deduction_failure(doc, reason="The invoice has no company set.")
			return

		se_name = _create_material_issue(
			invoice_name=doc.name,
			company=company,
			lines=requested,
			branch_warehouse=_get_branch_warehouse(doc, company),
		)

		if not se_name:
			_notify_deduction_failure(
				doc,
				reason=(
					"No consumable line had enough stock in its resolved warehouse; " "nothing was deducted."
				),
			)
			return

		doc.custom_consumable_stock_entry = se_name

	except Exception as exc:
		# Both of these MUST be incapable of raising: this handler runs inside
		# on_update_after_submit, so anything escaping here blocks the Out for
		# Delivery transition -- i.e. a bookkeeping failure would stop dispatch.
		# _log swallows its own errors; _notify_deduction_failure is guarded too.
		_log(
			f"consumable_deduction: deduct failed for {getattr(doc, 'name', '?')}",
			frappe.get_traceback(),
		)
		try:
			_notify_deduction_failure(doc, reason=str(exc) or "Unexpected error during consumable deduction.")
		except Exception:
			pass


def reverse_consumable_deduction_on_cancel(doc: Any, method: str | None = None) -> None:
	"""Cancel the consumable Material Issue SE when its parent invoice is cancelled.

	Safe no-op if the invoice never reached Out for Delivery (no SE was created).
	Errors are logged but never re-raised.
	"""
	if not frappe or not doc or not getattr(doc, "name", None):
		return
	try:
		# Read from DB — the doc object may carry a stale in-memory value
		se_name = frappe.db.get_value("Sales Invoice", doc.name, "custom_consumable_stock_entry")
		if not se_name:
			return  # invoice was cancelled before reaching OFD

		_cancel_se_if_submitted(se_name, invoice_name=doc.name)

	except Exception:
		_log(
			f"consumable_deduction: reverse failed for {getattr(doc, 'name', '?')}",
			frappe.get_traceback(),
		)


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _calc_jar_quantities(doc: Any) -> tuple[float, float, float]:
	"""Return (small_qty, medium_qty, large_qty) from the invoice items table."""
	small_qty = 0.0
	medium_qty = 0.0
	large_qty = 0.0
	for item in getattr(doc, "items", []):
		group = str(getattr(item, "item_group", "") or "").strip()
		qty = float(getattr(item, "qty", 0) or 0)
		if group in _SMALL_GROUPS:
			small_qty += qty
		elif group in _MEDIUM_GROUPS:
			medium_qty += qty
		elif group in _LARGE_GROUPS:
			large_qty += qty
	return small_qty, medium_qty, large_qty


def _calc_bowl_quantity(doc: Any) -> float:
	"""Total Tiramisu Bowl qty on the invoice (Item Group "Bowl")."""
	total = 0.0
	for item in getattr(doc, "items", []):
		if str(getattr(item, "item_group", "") or "").strip() in _BOWL_GROUPS:
			total += float(getattr(item, "qty", 0) or 0)
	return total


def _is_b2b_supply(doc: Any) -> bool:
	"""Whether the invoice is a wholesale ("B2B Supply") order."""
	purpose = str(getattr(doc, "custom_order_purpose", "") or "").strip()
	return purpose == _B2B_ORDER_PURPOSE


def _ceil_units(value: float) -> int:
	"""``ceil`` for a sum of jar fractions, immune to float noise; never negative."""
	if value <= _CEIL_EPSILON:
		return 0
	return int(math.ceil(value - _CEIL_EPSILON))


def _requested_consumables(
	*,
	small_qty: float,
	medium_qty: float,
	large_qty: float,
	is_b2b: bool,
	bowl_qty: float = 0.0,
) -> list[tuple[str, float]]:
	"""The ``(item_code, qty)`` lines to issue for one order; ``[]`` for no jars or bowls.

	Retail: one covier per jar, bags by the jars each bag holds per size (the
	Nylon Inside bag is not deducted since 2026-12-19).  B2B Supply: cartons only.  Bowls add one
	"30*30 carton" each on both paths and are not jars for any formula above.
	"""
	bowl_qty = max(0.0, float(bowl_qty or 0))
	lines = _requested_jar_consumables(
		small_qty=small_qty, medium_qty=medium_qty, large_qty=large_qty, is_b2b=is_b2b
	)
	if bowl_qty > 0:
		lines.append((_BOWL_CARTON_ITEM, bowl_qty))
	return lines


def _requested_jar_consumables(
	*,
	small_qty: float,
	medium_qty: float,
	large_qty: float,
	is_b2b: bool,
) -> list[tuple[str, float]]:
	"""The jar-driven lines (covier/bags, or B2B Carton); ``[]`` for no jars."""
	small_qty = max(0.0, float(small_qty or 0))
	medium_qty = max(0.0, float(medium_qty or 0))
	large_qty = max(0.0, float(large_qty or 0))
	jar_qty = small_qty + medium_qty + large_qty
	if jar_qty <= 0:
		return []

	if is_b2b:
		carton_qty = _ceil_units(
			medium_qty / _JARS_PER_CARTON["medium"]
			+ large_qty / _JARS_PER_CARTON["large"]
			+ small_qty / _JARS_PER_CARTON["small"]
		)
		return [(_B2B_CARTON_ITEM, carton_qty)]

	bag_qty = _ceil_units(
		large_qty / _JARS_PER_BAG["large"]
		+ medium_qty / _JARS_PER_BAG["medium"]
		+ small_qty / _JARS_PER_BAG["small"]
	)
	# Nylon Inside bag is no longer deducted per order (owner, 2026-12-19): it is
	# in BRANCH_STOCK.UNTRACKED_ITEMS, expensed when bought and never counted.
	return [
		(_COUVERT_ITEM, jar_qty),
		(_COLORED_BAG_ITEM, bag_qty),
	]


def _get_warehouse(item_code: str, company: str) -> str | None:
	"""The item's CENTRAL store — the fallback after the branch warehouse.

	Since 2026-12-01 the shipping branch's own warehouse is tried first
	(``_get_branch_warehouse``); this resolves where the rest comes from. It is
	never the POS Profile warehouse itself. History: before 2026-09-06 the ONLY
	source was the branch store, which at that time had received zero
	Consumable-group stock, so all 167 deduction attempts since 2026-08-26
	failed on negative stock — a 100% failure rate that ran silently for 11
	days. Branch-first is safe now only because ``_build_coverable_lines``
	takes no more than a Bin actually holds and falls back to this store.

	Real consumable stock lives in ``Consumables - J``, which is exactly the
	warehouse ``Jarz POS Settings.purchase_warehouse_routes`` already maps the
	``Consumable`` item group to (``jarz_pos.setup.purchase_setup.WAREHOUSE_ROUTES``).
	Reusing the existing purchasing resolver —
	:func:`jarz_pos.utils.warehouse_utils.resolve_purchase_warehouse` — instead
	of hardcoding ``"Consumables - J"`` keeps this in step with whatever an
	operator later reconfigures on Jarz POS Settings, and resolution is done
	per item code (this is called once per consumable line) because the items
	are routed to different stores: ``B2B Carton`` is Packaging and resolves to
	``Raw Material - J``, not ``Consumables - J``.

	Returns ``None`` — never raises — when no route can be resolved.
	``resolve_purchase_warehouse`` is written for purchasing, where a blank
	warehouse must hard-stop the transaction (``frappe.throw``); here the
	caller must be able to degrade to "drop this line" without ever blocking
	the Out for Delivery transition.
	"""
	item_code = str(item_code or "").strip()
	company = str(company or "").strip()
	if not item_code or not company:
		return None
	try:
		from jarz_pos.utils.warehouse_utils import resolve_purchase_warehouse

		warehouse = resolve_purchase_warehouse(item_code, company)
		return str(warehouse or "").strip() or None
	except Exception:
		return None


def _get_branch_warehouse(doc: Any, company: str) -> str | None:
	"""The stock warehouse of the branch that ships this order, or ``None``.

	Since late October 2026 the branches hold and count their own consumables
	(weekly branch counts put covier, colored bags and Nylon Inside bags in
	``Nasr city - J`` / ``Dokki - J`` / ``6th of october - J``, at real
	valuation rates), while ``Consumables - J`` held what was left centrally.
	Deducting only from the centre left the branch stock untouched by every
	order and dropped ``Nylon Inside bag`` on every retail order (552 Error
	Log rows in the 15 days to 2026-12-01) although Nasr City had 400 counted.

	The branch is ``custom_kanban_profile`` (falling back to ``pos_profile``)
	via ``get_invoice_branch`` — the operational branch after a transfer,
	not the one frozen at submit. Never raises; a warehouse of another company
	is refused rather than posted into.
	"""
	try:
		from jarz_pos.utils.access_control import get_invoice_branch

		branch = get_invoice_branch(doc)
		if not branch:
			return None
		warehouse = str(frappe.db.get_value("POS Profile", branch, "warehouse") or "").strip()
		if not warehouse:
			return None
		wh_company = str(frappe.db.get_value("Warehouse", warehouse, "company") or "").strip()
		if company and wh_company != company:
			return None
		return warehouse
	except Exception:
		return None


def _bin_actual_qty(item_code: str, warehouse: str) -> float:
	"""Current on-hand qty for *item_code* in *warehouse*, or 0 on any failure."""
	try:
		value = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty")
		return float(value or 0)
	except Exception:
		return 0.0


def _fmt_qty(value: float) -> str:
	return f"{float(value):g}"


# Stock Entry Detail.qty is stored at 3 decimals while a Bin keeps 9. Quantities
# are taken in whole thousandths, rounded DOWN against the Bin: a branch Bin of
# 2.9996 issued as 2.9996 would be saved as 3.000 (more than the branch holds,
# so negative stock fails the whole entry), and the 0.0004 remainder would make
# a zero-qty row on the central store, which ERPNext also refuses.
_QTY_STEP = 1000


def _floor_qty(value: float) -> float:
	return math.floor(float(value or 0) * _QTY_STEP + _CEIL_EPSILON) / _QTY_STEP


def _build_coverable_lines(
	company: str,
	requested: list[tuple[str, float]],
	*,
	invoice_name: str,
	branch_warehouse: str | None = None,
) -> list[dict[str, Any]]:
	"""Take each requested line from the branch first, then the central store.

	Sources, in order: the shipping branch's own warehouse (where the bags
	physically are and are counted weekly — see ``_get_branch_warehouse``),
	then the item's central store from ``_get_warehouse`` (``Consumables - J``
	for consumables, ``Raw Material - J`` for ``B2B Carton``). One line may be
	split across both: 5 bags with 3 at the branch issues 3 there and 2 from
	the centre.

	Deliberately does NOT enable ``allow_negative_stock`` and does NOT force a
	valuation rate to post. Whatever neither source can cover is dropped here,
	before the Stock Entry is ever built, so one unstocked item cannot take the
	others down with it — ERPNext aborts ``make_sl_entries`` for the WHOLE
	document on the first row it cannot post. Each drop is recorded on one
	Error Log row per item per day (``_log_daily``), not one per order.
	"""
	lines: list[dict[str, Any]] = []
	for item_code, qty in requested:
		qty = float(qty or 0)
		if qty <= 0:
			continue

		central = _get_warehouse(item_code, company)
		sources: list[str] = []
		for warehouse in (branch_warehouse, central):
			if warehouse and warehouse not in sources:
				sources.append(warehouse)
		if not sources:
			_log_daily(
				f"consumable_deduction: warehouse unresolved: {item_code}",
				f"{item_code}: no source warehouse could be resolved (no branch warehouse and no "
				f"purchase route); each line below is an order where it was not deducted.",
				f"{invoice_name}: needed {_fmt_qty(qty)}",
			)
			continue

		remaining = _floor_qty(qty)
		seen: list[str] = []
		uom = None
		for warehouse in sources:
			available = _floor_qty(_bin_actual_qty(item_code, warehouse))
			seen.append(f"{_fmt_qty(available)} in {warehouse}")
			if remaining <= 0 or available <= 0:
				continue
			take = min(remaining, available)
			if uom is None:
				uom = frappe.db.get_value("Item", item_code, "stock_uom") or "Nos"
			lines.append(
				{
					"item_code": item_code,
					"qty": take,
					"uom": uom,
					"s_warehouse": warehouse,
				}
			)
			remaining = round(remaining - take, 3)

		if remaining > 0:
			kind = "no stock" if remaining >= qty else "short"
			_log_daily(
				f"consumable_deduction: {kind}: {item_code}",
				f"{item_code} could not be fully deducted (branch first, then {central or 'no central store'}). "
				f"Each line below is one order; stock it where the orders ship from.",
				f"{invoice_name}: needed {_fmt_qty(qty)}, missing {_fmt_qty(remaining)} "
				f"({', '.join(seen)})",
			)
	return lines


def _savepoint_name(invoice_name: str) -> str:
	"""A savepoint identifier safe for any SQL dialect, derived from the invoice name.

	Sales Invoice names contain dashes (``ACC-SINV-2026-00123``), which are not
	safe as a bare SQL identifier, so the name is hashed rather than embedded —
	same approach as ``api.manufacturing._build_submit_savepoint_name`` and
	``services.invoice_return``'s per-request savepoint.
	"""
	token = hashlib.sha1(str(invoice_name or "").encode("utf-8")).hexdigest()[:12]
	return f"consumable_deduction_{token}"


def _create_material_issue(
	*,
	invoice_name: str,
	company: str,
	lines: Sequence[tuple[str, float]],
	branch_warehouse: str | None = None,
) -> str | None:
	"""Build, insert, and submit a Material Issue Stock Entry. Returns the SE name.

	``lines`` is the ``(item_code, qty)`` list from ``_requested_consumables``
	— covier / colored bag / Nylon Inside bag for a retail order, B2B Carton
	for a B2B Supply order.

	Returns ``None`` (never raises for this case) when none of the
	requested lines could be covered by real stock in their resolved
	warehouse — see ``_build_coverable_lines``.

	Any OTHER failure during insert/submit is rolled back to a savepoint taken
	immediately before the Stock Entry is created, so a mid-batch validation
	error can never leave a submitted-but-broken Stock Entry (partial Stock
	Ledger Entries, zero GL Entries) behind — exactly the state 168 orphaned
	Stock Entries were found in on production. The exception is re-raised
	after rollback so the caller's existing log-and-alert handling still
	fires; the rollback itself is defensive so a failure to roll back can
	never mask the original error.
	"""
	requested = [(str(item_code), qty) for item_code, qty in (lines or [])]
	lines = _build_coverable_lines(
		company,
		requested,
		invoice_name=invoice_name,
		branch_warehouse=branch_warehouse,
	)
	if not lines:
		_log_daily(
			"consumable_deduction: nothing coverable",
			"Orders where no consumable line could be covered by stock, so nothing was deducted:",
			f"{invoice_name}: requested {', '.join(f'{c} x{_fmt_qty(q)}' for c, q in requested)}",
		)
		return None

	savepoint = _savepoint_name(invoice_name)
	try:
		frappe.db.savepoint(savepoint)
	except Exception:
		savepoint = ""

	try:
		se = frappe.new_doc("Stock Entry")
		# Stock Entry.company is reqd=1. Leaving it unset makes frappe.new_doc
		# fall back to the SESSION USER's default company, which is a different
		# question from "which company is this invoice for". Two ways that bites,
		# both ending in the same alert-only zero deduction this fix exists to
		# end: no default set for the acting user -> MandatoryError on insert;
		# or a default that differs from the invoice's company -> the warehouse
		# was routed for the invoice's company but is validated against another,
		# and ERPNext throws "Warehouse does not belong to Company". The whole
		# premise here is that the warehouse now matches -- so the company that
		# it was matched FOR has to be stated outright.
		se.company = company
		se.stock_entry_type = "Material Issue"
		se.posting_date = frappe.utils.today()
		se.set_posting_time = 1
		se.remarks = f"Auto consumable deduction for Sales Invoice {invoice_name}"

		for line in lines:
			se.append("items", line)

		se.flags.ignore_permissions = True
		se.insert()
		se.flags.ignore_permissions = True
		se.submit()

		# Persist the link the moment the Stock Entry exists, inside this same
		# guarded block. The pre-fix code set this AFTER returning from here,
		# so every one of the 167 production failures (which raised inside
		# submit()'s update_stock_ledger) never wrote it at all — which is
		# exactly why reverse_consumable_deduction_on_cancel could never find
		# an SE to reverse.
		frappe.db.set_value(
			"Sales Invoice",
			invoice_name,
			"custom_consumable_stock_entry",
			se.name,
			update_modified=False,
		)
		return se.name
	except Exception:
		if savepoint:
			try:
				frappe.db.rollback(save_point=savepoint)
			except Exception:
				# A failed rollback must not mask the original error re-raised below.
				pass
		raise


def _notify_deduction_failure(doc: Any, *, reason: str) -> None:
	"""Surface a failed/partial consumable deduction to a human.

	A bare ``frappe.log_error`` is why 167/167 production attempts failed for
	11 days completely unnoticed — nobody watches the Error Log. This mirrors
	the two operator-alert conventions already established in this app rather
	than inventing a third:

	* ``services.label_stock.run_label_stock_alerts`` — one ``Notification
	  Log`` row per recipient (``type="Alert"``, linked to the source
	  document).
	* ``utils.realtime.publish_invoice_event`` / ``publish_to_branches`` —
	  realtime events addressed to the users assigned to the invoice's branch
	  POS Profile, never a bare ``publish_realtime`` (falls through to the
	  site-wide ``all`` room) and never ``user="*"`` (addresses a room nobody
	  joins — see the module docstring in ``utils/realtime.py``).

	Never raises, and deliberately never ``frappe.throw``: a failed or
	partial deduction must not be allowed to block the Out for Delivery
	transition it hangs off of — the order still has to go out.
	"""
	if not frappe or not doc or not getattr(doc, "name", None):
		return
	try:
		from jarz_pos.utils.access_control import get_invoice_branch, get_users_for_pos_profiles
		from jarz_pos.utils.realtime import publish_invoice_event

		branch = get_invoice_branch(doc)
		recipients = get_users_for_pos_profiles([branch]) if branch else []

		subject = f"Consumable stock deduction failed: {doc.name}"
		message = f"{reason} No consumables were deducted for this delivery — check stock manually."

		for user in recipients:
			try:
				note = frappe.new_doc("Notification Log")
				note.subject = subject
				note.email_content = message
				note.for_user = user
				note.type = "Alert"
				note.document_type = "Sales Invoice"
				note.document_name = doc.name
				note.flags.ignore_permissions = True
				note.insert(ignore_permissions=True)
			except Exception:
				continue

		try:
			from jarz_pos.constants import WS_EVENTS

			event = getattr(WS_EVENTS, "CONSUMABLE_DEDUCTION_FAILED", "jarz_pos_consumable_deduction_failed")
		except Exception:
			event = "jarz_pos_consumable_deduction_failed"

		publish_invoice_event(
			event,
			{"invoice": doc.name, "reason": reason},
			doc,
		)
	except Exception:
		_log(
			f"consumable_deduction: failure alert itself failed for {getattr(doc, 'name', '?')}",
			frappe.get_traceback(),
		)


def _cancel_se_if_submitted(se_name: str, *, invoice_name: str) -> None:
	"""Cancel a submitted Stock Entry; warn if already cancelled; skip if not found."""
	docstatus = frappe.db.get_value("Stock Entry", se_name, "docstatus")
	if docstatus is None:
		_log(
			"consumable_deduction: SE not found",
			f"Consumable SE {se_name} not found while reversing {invoice_name}.",
		)
		return
	if int(docstatus) == 2:
		# Already cancelled — nothing to do
		return
	if int(docstatus) != 1:
		_log(
			"consumable_deduction: unexpected SE status",
			f"Consumable SE {se_name} is in unexpected docstatus {docstatus} for {invoice_name}.",
		)
		return

	se = frappe.get_doc("Stock Entry", se_name)
	se.flags.ignore_permissions = True
	se.cancel()
