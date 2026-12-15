"""Post-dispatch order returns — the corrective counterpart to cancellation.

Cancellation voids an order that never left the branch. Once an order has been
dispatched, voiding it is not an option: stock has moved, a courier may be
holding cash, a partner may already have been paid commission. Reversing all of
that by flipping the source invoice to ``docstatus 2`` would rewrite history and
silently strand every downstream balance — which is exactly why
``events.sales_invoice.block_cancel_if_dispatched`` refuses to allow it.

So a return never touches the source invoice's docstatus. It posts *new*
documents that reverse the parts that need reversing:

* a **Sales Return Delivery Note** puts the stock back. This is not optional and
  not interchangeable with the credit note: POS invoices are created with
  ``update_stock = 0`` (see ``services.invoice_creation``), so stock moves
  exclusively through Delivery Notes. A credit note alone would credit revenue
  while leaving the goods written off.
* a **Credit Note** (``is_return`` Sales Invoice) reverses the revenue and puts
  a credit on the customer's account.
* **Journal Entries** move whatever money already moved, which depends entirely
  on how far through the money lifecycle the order got — see ``_money_state``.

Two things are operator decisions rather than derivable facts, so the caller
supplies them:

``pay_courier_for_trip``
    A failed delivery still cost the courier a trip. Whether they are paid for
    it is a commercial call, so the freight accrual is reversed only on request.

``refund_mode``
    Money already collected either goes back now (a Payment Entry out of branch
    cash, which needs an open shift) or stays as a credit on the customer.

Partial returns are supported per line (item + quantity) for B2B orders; the
document graph is identical, only the inputs shrink.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

import frappe
from frappe import _
from frappe.utils import flt

from jarz_pos.services.delivery_handling import (
	_find_existing_je_by_tag,
	_get_courier_outstanding_account,
	_get_partner_settlement_account,
	_tag_journal_entry,
	get_delivery_partner_supplier,
	update_submitted_sales_invoice_fields,
)
from jarz_pos.utils.access_control import (
	ClosedShiftError,
	ShiftRequiredError,
	ensure_open_shift_for_invoice,
	ensure_profile_scoped_invoice_access,
	get_invoice_branch,
)
from jarz_pos.utils.account_utils import (
	get_company_receivable_account,
	get_creditors_account,
	get_freight_expense_account,
	get_pos_cash_account,
	validate_account_exists,
)
from jarz_pos.utils.employee_link import EMPLOYEE_ORDER_PURPOSE
from jarz_pos.utils.invoice_utils import normalize_woo_order_id

# ── Journal Entry dedup types ────────────────────────────────────────────────
# Deliberately distinct from every forward-flow token (OFD, COURIER_*,
# PARTNER_*, SALES_PARTNER_SETTLEMENT) so a return can never be mistaken for a
# dispatch posting or vice versa.
JE_AR_KNOCKOFF = "RETURN_AR_KNOCKOFF"
JE_COURIER_OUTSTANDING = "RETURN_COURIER_OUTSTANDING"
JE_FREIGHT_REVERSAL = "RETURN_FREIGHT_REVERSAL"
JE_PARTNER_REVERSAL = "RETURN_PARTNER_REVERSAL"

# ── Money states ─────────────────────────────────────────────────────────────
MONEY_UNPAID = "unpaid"
MONEY_COURIER_OUTSTANDING = "courier_outstanding"
MONEY_COURIER_SETTLED = "courier_settled"
MONEY_PREPAID = "prepaid"

# ── Refund modes ─────────────────────────────────────────────────────────────
REFUND_NOW = "refund_now"
REFUND_CUSTOMER_CREDIT = "customer_credit"
REFUND_MODES = {REFUND_NOW, REFUND_CUSTOMER_CREDIT}

RETURN_TYPES = {"Customer Return", "Failed Delivery", "Damaged", "Wrong Item"}

# ── What happens to the goods ────────────────────────────────────────────────
# A return always brings the goods back on a Sales Return Delivery Note — that is
# what reverses the cost of the sale. Whether they are SELLABLE afterwards is a
# separate fact: a jar that came back melted must not sit in the freezer count as
# stock. ``waste`` posts a Material Issue straight after the return Delivery Note,
# so the sale is fully reversed and the loss is booked where it belongs — the
# Stock Adjustment Account, which ``api.business_reports.get_stock_adjustments``
# already reads as waste.
GOODS_RESTOCK = "restock"
GOODS_WASTE = "waste"
GOODS_CONDITIONS = {GOODS_RESTOCK, GOODS_WASTE}

#: Return types whose goods are unsellable unless the caller says otherwise. The
#: app's dialog has no goods question yet, so picking "Damaged" is how an operator
#: says it today; an explicit ``goods_condition`` always wins over the type.
_WASTE_RETURN_TYPES = {"Damaged"}

#: Leads the write-off Stock Entry's remarks, followed by the invoice and credit
#: note names — which is how the entry is found again from either document.
WASTE_REMARKS_PREFIX = "Damaged return write-off"

#: Operational states from which a return makes sense — the order left the branch.
_RETURNABLE_STATES = {"out_for_delivery", "delivered", "completed"}

#: Every alias the operational board state has been stored under. The board
#: itself probes exactly this order (``api.kanban._get_state_field_options``), so
#: anything writing a state has to agree with it.
_STATE_FIELD_ALIASES = (
	"custom_sales_invoice_state",
	"sales_invoice_state",
	"custom_state",
	"state",
)

#: Column a fully-returned order lands in. Must match the ``Returned`` option on
#: ``Sales Invoice-custom_sales_invoice_state`` in ``fixtures/custom_field.json``;
#: the board derives its columns from that field's options.
RETURNED_BOARD_STATE = "Returned"

#: Currency comparison tolerance, matching the settlement helpers.
_TOL = 0.005


# ─────────────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────────────


def returns_enabled() -> bool:
	"""Master switch (``Jarz POS Settings.enable_invoice_returns``).

	Off by default. This is the rollback lever: flipping it needs no deploy and
	no restart, so a bad return release can be stopped in seconds.
	"""
	try:
		return bool(int(frappe.db.get_single_value("Jarz POS Settings", "enable_invoice_returns") or 0))
	except Exception:
		return False


def _state_key(value: Any) -> str:
	return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _invoice_state(inv: Any) -> str:
	return _state_key(
		inv.get("custom_sales_invoice_state")
		or inv.get("sales_invoice_state")
		or inv.get("custom_state")
		or inv.get("state")
		or ""
	)


def _board_state_fields() -> list[str]:
	"""Whichever of the board-state aliases this site actually carries.

	Returned in probe order, so a site with more than one of them keeps every
	copy in step — the board reads the first one it finds and other callers may
	read a different one.
	"""
	try:
		meta = frappe.get_meta("Sales Invoice")
	except Exception:
		return []
	return [field for field in _STATE_FIELD_ALIASES if meta.get_field(field)]


def _coerce_bool(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_lines(lines: Any) -> list[dict[str, Any]]:
	"""Normalise the requested return lines to ``[{si_detail, qty}]``."""
	if not lines:
		return []
	if isinstance(lines, str):
		try:
			lines = json.loads(lines)
		except Exception:
			return []
	parsed: list[dict[str, Any]] = []
	for row in lines or []:
		if not isinstance(row, dict):
			continue
		si_detail = str(row.get("si_detail") or row.get("name") or "").strip()
		qty = flt(row.get("qty"))
		if si_detail and qty > 0:
			parsed.append({"si_detail": si_detail, "qty": qty})
	return parsed


def _returned_qty_by_row(invoice_name: str) -> dict[str, float]:
	"""Quantity already returned per source invoice row.

	Summed from prior credit notes rather than recomputed, so a second partial
	return sees what the first one took.
	"""
	source_rows = (
		frappe.get_all(
			"Sales Invoice Item",
			filters={"parent": invoice_name, "parenttype": "Sales Invoice"},
			pluck="name",
			limit_page_length=0,
		)
		or []
	)
	if not source_rows:
		return {}

	# `sales_invoice_item` is only ever populated on return rows (set by
	# ERPNext's make_return_doc), so this counts credit notes and nothing else.
	return_rows = (
		frappe.get_all(
			"Sales Invoice Item",
			filters={"sales_invoice_item": ["in", source_rows], "docstatus": 1},
			fields=["sales_invoice_item", "qty"],
			limit_page_length=0,
		)
		or []
	)

	returned: dict[str, float] = {}
	for row in return_rows:
		key = row.get("sales_invoice_item")
		if not key:
			continue
		# Credit-note rows carry negative qty; report the magnitude.
		returned[key] = returned.get(key, 0.0) + abs(flt(row.get("qty")))
	return returned


def _completes_the_order(inv: Any, requested: dict[str, float], returned_before: dict[str, float]) -> bool:
	"""Whether *requested* brings every line of *inv* fully back.

	The single source of truth for "is this the last return on this order",
	shared by the tax rule in :func:`_build_credit_note` and the status stamp in
	:func:`_stamp_return_state`. They have to agree: if the tax rule thought the
	order was complete and the status stamp did not, the delivery charge would be
	credited on an order still marked partially returned, and the *next* return
	would credit it again.
	"""
	for row in inv.items:
		sold = flt(row.qty)
		done = flt(returned_before.get(row.name)) + flt(requested.get(row.name, 0.0))
		if done < sold - _TOL:
			return False
	return True


def _fixed_charges_already_credited(invoice_name: str) -> dict[tuple[str, str], float]:
	"""Absolute fixed-amount charge already credited per (account, description).

	Only ``Actual`` rows are tracked. Percentage rows need no bookkeeping — they
	are recomputed from the credit note's own net total, so they scale with the
	goods automatically.
	"""
	credited: dict[tuple[str, str], float] = {}
	prior_notes = (
		frappe.get_all(
			"Sales Invoice",
			filters={"return_against": invoice_name, "docstatus": 1},
			pluck="name",
			limit_page_length=0,
		)
		or []
	)
	if not prior_notes:
		return credited
	for row in (
		frappe.get_all(
			"Sales Taxes and Charges",
			filters={"parent": ["in", prior_notes], "parenttype": "Sales Invoice", "charge_type": "Actual"},
			fields=["account_head", "description", "tax_amount"],
			limit_page_length=0,
		)
		or []
	):
		key = (row.get("account_head") or "", row.get("description") or "")
		credited[key] = credited.get(key, 0.0) + abs(flt(row.get("tax_amount")))
	return credited


def _original_delivery_note(invoice_name: str) -> str | None:
	"""The submitted, non-return Delivery Note this invoice shipped on."""
	rows = (
		frappe.get_all(
			"Delivery Note Item",
			filters={"against_sales_invoice": invoice_name, "docstatus": 1},
			fields=["parent"],
			limit_page_length=20,
		)
		or []
	)
	for row in rows:
		parent = row.get("parent")
		if not parent:
			continue
		if not int(frappe.db.get_value("Delivery Note", parent, "is_return") or 0):
			return parent
	return None


def _unsettled_courier_transactions(invoice_name: str) -> list[dict[str, Any]]:
	try:
		return (
			frappe.get_all(
				"Courier Transaction",
				filters={"reference_invoice": invoice_name},
				fields=[
					"name",
					"party_type",
					"party",
					"amount",
					"shipping_amount",
					"status",
					"delivery_partner",
					"is_partner_order",
					"partner_fee",
					"partner_settled",
				],
				limit_page_length=20,
			)
			or []
		)
	except Exception:
		return []


def _cash_courier_row(transactions: list[dict[str, Any]]) -> dict[str, Any] | None:
	"""The dispatch row that put this order's CASH on a carrier, if there is one.

	Only a cash-on-delivery dispatch writes a positive ``amount``. An order paid
	online, sent before its payment was confirmed, or switched to an online
	collection after dispatch carries ``amount`` 0 — so this row answers "who holds
	the money" and nothing else. Who is owed a TRIP FEE is a different question with
	a different answer: see :func:`_courier_fee_position`.
	"""
	return next((t for t in transactions or [] if flt(t.get("amount")) > _TOL), None)


#: Dispatch tags the own-courier freight accrual is posted under (see
#: ``delivery_handling._create_shipping_expense_to_creditors_je``).
_FREIGHT_ACCRUAL_JE_TYPES = ("COURIER_EXPENSE", "OFD")
_PARTNER_FEE_ACCRUAL_JE_TYPE = "PARTNER_FEE_ACCRUAL"


def _fee_accrual_exists(inv: Any, je_types: tuple[str, ...]) -> bool:
	return any(_find_existing_je_by_tag(inv.company, inv.name, je_type) for je_type in je_types)


def _courier_fee_position(inv: Any, transactions: list[dict[str, Any]]) -> dict[str, Any] | None:
	"""Who is owed a trip fee for this order, and how much of it still stands.

	The fee used to be looked up on the row that carried the order's cash
	(``amount > 0``). That row does not exist on an order with no cash on the
	carrier — paid online, sent unconfirmed, on account — so those orders read as
	having no courier at all: the "pay the courier for the trip" switch was hidden,
	the app sent "yes", and the courier was paid for an order that had been pulled
	back before it left the shop. The fee is found on its own terms here.

	Returns ``None`` when no fee stands, otherwise a dict shaped like a Courier
	Transaction row (``party_type``, ``party``, ``delivery_partner``,
	``is_partner_order``) with the two amounts NETTED across every row:

	``shipping_amount``
	    What our own courier is still owed AND HAS NOT BEEN PAID YET — the net of
	    his rows that are still open. Netted so a second partial return cannot
	    reverse a fee the first one already took back. A fee he has already been
	    paid (its row is Settled) is not reported: taking it back means collecting
	    cash from him, which no settlement screen can do — a lone negative row is
	    closed by the per-invoice button without a posting, shown as "pay courier"
	    by the preview and refused by the batch sweep. Until settlement can collect
	    from a courier, a paid fee stays paid; see :func:`_courier_fee_already_paid`.
	``partner_fee``
	    What the delivery partner company still bills for the trip. Netted across
	    every row, billed or not: a partner is settled by a weekly bill that sums
	    its unbilled rows, so a negative row simply lowers the next bill.

	Only one position is returned, the partner's first. An order re-dispatched from
	a partner to our own courier nets the partner fee out at the re-dispatch, so
	both standing at once is not a state dispatch produces.

	A fee is only reported when its dispatch accrual can be found, because the
	reversal is that accrual's mirror image: reversing an expense that was never
	booked would understate freight instead of correcting it.
	"""
	rows = transactions or []
	open_rows = [t for t in rows if str(t.get("status") or "").strip() != "Settled"]

	partner_rows = [t for t in rows if int(t.get("is_partner_order") or 0)]
	partner_fee = max(sum(flt(t.get("partner_fee")) for t in partner_rows), 0.0)
	if partner_fee > _TOL:
		source = next((t for t in partner_rows if flt(t.get("partner_fee")) > _TOL), None)
		if (
			source
			and source.get("delivery_partner")
			and _fee_accrual_exists(inv, (_PARTNER_FEE_ACCRUAL_JE_TYPE,))
		):
			return {
				"name": source.get("name"),
				"party_type": source.get("party_type"),
				"party": source.get("party"),
				"delivery_partner": source.get("delivery_partner"),
				"is_partner_order": 1,
				"shipping_amount": 0.0,
				"partner_fee": round(partner_fee, 2),
			}

	shipping = max(sum(flt(t.get("shipping_amount")) for t in open_rows), 0.0)
	if shipping > _TOL:
		source = next((t for t in open_rows if flt(t.get("shipping_amount")) > _TOL), None)
		if (
			source
			and source.get("party_type")
			and source.get("party")
			and _fee_accrual_exists(inv, _FREIGHT_ACCRUAL_JE_TYPES)
		):
			return {
				"name": source.get("name"),
				"party_type": source.get("party_type"),
				"party": source.get("party"),
				"delivery_partner": source.get("delivery_partner"),
				"is_partner_order": 0,
				"shipping_amount": round(shipping, 2),
				"partner_fee": 0.0,
			}

	return None


def _courier_fee_already_paid(transactions: list[dict[str, Any]]) -> float:
	"""Own-courier trip fee that was already paid out for this order (never < 0).

	The part of the fee :func:`_courier_fee_position` deliberately leaves alone.
	Reported so the return dialog can say why the fee question is not offered,
	and so a request to remove a paid fee is recorded as "not removed" instead of
	being written down as done.
	"""
	settled = [t for t in transactions or [] if str(t.get("status") or "").strip() == "Settled"]
	return round(max(sum(flt(t.get("shipping_amount")) for t in settled), 0.0), 2)


def _planned_fee_reversals(plans: list[dict[str, Any]]) -> tuple[float, float]:
	"""``(own-courier fee, partner fee)`` the planned Journal Entries take back.

	The compensating Courier Transaction is written from THIS, not from a second
	reading of the rows: the ledger and the settlement screens then cannot
	disagree about a fee, whatever the plan decided.
	"""
	shipping = 0.0
	partner_fee = 0.0
	for plan in plans or []:
		debit = sum(flt(leg.get("amount")) for leg in plan.get("legs") or [] if leg.get("debit"))
		if plan.get("je_type") == JE_FREIGHT_REVERSAL:
			shipping += debit
		elif plan.get("je_type") == JE_PARTNER_REVERSAL:
			partner_fee += debit
	return round(shipping, 2), round(partner_fee, 2)


def _courier_open_amount(transactions: list[dict[str, Any]]) -> float:
	"""Order money the courier still carries for this invoice (net, never < 0).

	Dispatch records the invoice's *outstanding* balance, not its grand total,
	so a cash-on-delivery order with a deposit taken at the branch puts only the
	remainder on the courier. Earlier returns' negative rows are netted in.
	"""
	open_rows = [t for t in transactions or [] if str(t.get("status") or "").strip() != "Settled"]
	return max(sum(flt(t.get("amount")) for t in open_rows), 0.0)


def _deposit_collected(inv: Any, transactions: list[dict[str, Any]]) -> float:
	"""Money taken at the branch before dispatch on a courier-carried order.

	Grand total minus what was handed to couriers at dispatch (the positive rows).
	Zero for an ordinary cash-on-delivery order.
	"""
	dispatched = sum(flt(t.get("amount")) for t in transactions or [] if flt(t.get("amount")) > _TOL)
	if dispatched <= _TOL:
		return 0.0
	return max(flt(inv.get("grand_total")) - dispatched, 0.0)


def _is_partner_order(inv: Any) -> bool:
	"""True when this order was delivered by a delivery partner's rider.

	Two things follow, and they pull in opposite directions from the old model:

	* The CASH side needs no special handling at all. A partner rider carries the
	  branch's money exactly like our own courier does — dispatch moves the
	  receivable to Courier Outstanding against him, in full — so a return releases
	  it from Courier Outstanding like any other order.
	* The FEE stands by default. The partner charges for the trip whether or not
	  the customer keeps the goods, so what we owe them survives a return. The
	  Courier Transaction carries ``shipping_amount`` of zero and holds the fee on
	  ``partner_fee`` precisely so the own-courier freight reversal can never reach
	  it by accident. The one exception is an explicit operator decision that the
	  trip never happened (``pay_courier_for_trip`` off — the order was pulled back
	  before the rider took it): then the accrual is reversed on the partner's own
	  payable and a negative fee line goes onto the weekly bill.
	"""
	try:
		return bool(int(inv.get("custom_is_partner_order") or 0))
	except Exception:
		return False


def _money_state(inv: Any) -> str:
	"""Where the customer's money currently sits.

	Order matters: an invoice whose receivable was moved to Courier Outstanding
	reads as "paid" by ``outstanding_amount`` alone, so the courier transaction
	has to be inspected before falling through to ``prepaid``.
	"""
	outstanding = flt(inv.get("outstanding_amount"))
	grand_total = flt(inv.get("grand_total"))

	if outstanding >= grand_total - _TOL and grand_total > _TOL:
		return MONEY_UNPAID

	transactions = _unsettled_courier_transactions(inv.get("name"))
	positive = [t for t in transactions if flt(t.get("amount")) > _TOL]
	if positive:
		if any(str(t.get("status") or "").strip() != "Settled" for t in positive):
			return MONEY_COURIER_OUTSTANDING
		return MONEY_COURIER_SETTLED

	return MONEY_PREPAID


def _employee_credit_return_blocked(inv: Any, money_state: str) -> bool:
	"""True when a customer-credit return would corrupt an employee's balance.

	A PAID Employee order (cash at the counter, or settled later) posts no AR
	knock-off on return — the money is already in the branch — so a
	``customer_credit`` return leaves the credit note sitting at a NEGATIVE
	outstanding on the staff Customer. The two readers of staff debt disagree
	about that row:

	* ``api/manager.get_employee_ledger`` sums ``outstanding_amount != 0``, so it
	  shows the employee as owed money back;
	* ``api/monthly_expenses._load_employee_orders`` deducts only
	  ``outstanding_amount > 0``, so salary never pays it back.

	The employee would be told they are in credit and never receive it. Refusing
	that one combination is the narrowest fix: the operator refunds from the till
	instead (``refund_now``), which zeroes the credit note. An UNPAID (credit)
	Employee order is unaffected — its knock-off JE already brings both
	outstandings to zero whichever refund mode is chosen.

	A zero-value order has nothing to strand, so it is not blocked.
	"""
	if str(inv.get("custom_order_purpose") or "").strip() != EMPLOYEE_ORDER_PURPOSE:
		return False
	if flt(inv.get("grand_total")) <= _TOL:
		return False
	return money_state in {MONEY_PREPAID, MONEY_COURIER_SETTLED}


# ─────────────────────────────────────────────────────────────────────────────
# Eligibility
# ─────────────────────────────────────────────────────────────────────────────


def get_invoice_return_eligibility(inv: Any) -> dict[str, Any]:
	"""Whether *inv* can go through the return workflow.

	The mirror image of cancellation eligibility: the artifacts that *block* a
	cancel (a submitted Delivery Note, a courier transaction) are precisely what
	a return needs in order to have something to reverse.
	"""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()

	def _blocked(code: str, reason: str, **extra: Any) -> dict[str, Any]:
		payload: dict[str, Any] = {
			"can_return": False,
			"return_block_code": code,
			"return_block_reason": reason,
		}
		payload.update(extra)
		return payload

	if not returns_enabled():
		return _blocked("returns_disabled", _("The return workflow is not enabled."))

	if not invoice_name:
		return _blocked("invoice_missing", _("Invoice was not found."))

	if int(inv.get("docstatus") or 0) != 1:
		return _blocked("invoice_not_submitted", _("Only submitted invoices can be returned."))

	if int(inv.get("is_return") or 0):
		return _blocked("return_invoice", _("A credit note cannot itself be returned."))

	state = _invoice_state(inv)
	was_dispatched = bool(int(inv.get("custom_was_out_for_delivery") or 0))
	if state not in _RETURNABLE_STATES and not was_dispatched:
		return _blocked(
			"not_dispatched",
			_("This order has not been dispatched yet — cancel it instead of returning it."),
		)

	if str(inv.get("custom_return_status") or "").strip() == "Fully Returned":
		return _blocked("already_returned", _("This order has already been fully returned."))

	if not _original_delivery_note(invoice_name):
		# Legacy orders (pre-2026-07-20) recorded the invoice link only in the
		# Delivery Note `remarks` column that v16 removed. Surfacing this as an
		# explicit blocker beats failing halfway through building the graph.
		return _blocked(
			"original_delivery_note_missing",
			_(
				"The original Delivery Note for this order cannot be identified, so "
				"stock cannot be returned automatically. Ask an administrator to run "
				"the Delivery Note backfill for this order."
			),
		)

	return {"can_return": True, "return_block_code": None, "return_block_reason": None}


# ─────────────────────────────────────────────────────────────────────────────
# Preview
# ─────────────────────────────────────────────────────────────────────────────


def build_return_preview(invoice_id: str) -> dict[str, Any]:
	"""Everything the confirmation dialog needs. Writes nothing."""
	invoice_id = str(invoice_id or "").strip()
	if not invoice_id:
		frappe.throw(_("invoice_id is required"))

	inv = frappe.get_doc("Sales Invoice", invoice_id)
	ensure_profile_scoped_invoice_access(inv, action_label="returning this order")

	eligibility = get_invoice_return_eligibility(inv)

	already_returned = _returned_qty_by_row(invoice_id)
	lines: list[dict[str, Any]] = []
	for row in inv.items:
		sold = flt(row.qty)
		done = flt(already_returned.get(row.name))
		lines.append(
			{
				"si_detail": row.name,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"uom": row.uom,
				"rate": flt(row.rate),
				"amount": flt(row.amount),
				"qty_sold": sold,
				"qty_already_returned": done,
				"qty_returnable": max(sold - done, 0.0),
			}
		)

	money_state = _money_state(inv)
	branch = get_invoice_branch(inv)
	open_shift = None
	try:
		from jarz_pos.utils.access_control import get_open_shift_for_profile

		open_shift = get_open_shift_for_profile(branch)
	except Exception:
		open_shift = None

	transactions = _unsettled_courier_transactions(invoice_id)
	courier = _cash_courier_row(transactions)
	# The trip fee is looked up separately from the cash: an order paid online has
	# no cash on the courier but he is still owed (or not owed) the trip.
	try:
		fee_courier = _courier_fee_position(inv, transactions)
	except Exception:
		fee_courier = None
	freight_je = None
	for je_type in ("OFD", "COURIER_EXPENSE"):
		try:
			freight_je = _find_existing_je_by_tag(inv.company, invoice_id, je_type)
		except Exception:
			freight_je = None
		if freight_je:
			break

	is_pickup = bool(int(inv.get("custom_is_pickup") or 0))
	deposit_collected = (
		_deposit_collected(inv, transactions) if money_state == MONEY_COURIER_OUTSTANDING else 0.0
	)
	# A deposit taken at the branch on a courier-carried order is real collected
	# money: the part of a return the courier never carried can be refunded now.
	refund_available = money_state in {MONEY_PREPAID, MONEY_COURIER_SETTLED} or deposit_collected > _TOL

	# What the delivery charge would add if this return closes the order out.
	# The dialog needs it to show the operator the figure that will actually be
	# credited: a fixed charge rides along only on the return that completes the
	# order (see _apply_fixed_charge_rule), so a per-line qty x rate total alone
	# understates a completing return and overstates nothing.
	already_credited = _fixed_charges_already_credited(invoice_id)
	fixed_charges_remaining = 0.0
	for tax_row in inv.get("taxes") or []:
		if str(tax_row.charge_type or "") != "Actual":
			continue
		key = (tax_row.account_head or "", tax_row.description or "")
		fixed_charges_remaining += max(
			abs(flt(tax_row.tax_amount)) - flt(already_credited.get(key, 0.0)), 0.0
		)

	try:
		refund_account, refund_from_cash = resolve_refund_source_account(inv, branch)
	except Exception:
		refund_account, refund_from_cash = "", True

	return {
		"invoice_id": invoice_id,
		"refund_account": refund_account,
		"refund_from_branch_cash": bool(refund_from_cash),
		"woo_order_id": normalize_woo_order_id(inv.get("woo_order_id")),
		"customer": inv.customer,
		"customer_name": inv.customer_name,
		"grand_total": flt(inv.grand_total),
		"currency": inv.currency,
		"branch": branch,
		"money_state": money_state,
		"deposit_collected": round(deposit_collected, 2),
		"courier_open_amount": round(_courier_open_amount(transactions), 2),
		"is_pickup": is_pickup,
		"fixed_charges_remaining": round(fixed_charges_remaining, 2),
		"lines": lines,
		"delivery_note": _original_delivery_note(invoice_id),
		"courier": {
			"party_type": (courier or fee_courier or {}).get("party_type"),
			"party": (courier or fee_courier or {}).get("party"),
			"courier_transaction": (courier or fee_courier or {}).get("name"),
			"shipping_amount": flt((fee_courier or {}).get("shipping_amount")),
			"partner_fee": flt((fee_courier or {}).get("partner_fee")),
			# The fee the switch below keeps or removes, whoever it is owed to.
			"fee_amount": flt((fee_courier or {}).get("shipping_amount"))
			+ flt((fee_courier or {}).get("partner_fee")),
			"is_partner_order": bool((fee_courier or {}).get("is_partner_order")),
			"freight_journal_entry": freight_je,
		},
		"goods": {
			# What the dialog needs to ask "are the goods sellable?": whether a
			# write-off can post at all, and which return types imply one today.
			"can_write_off": bool(_write_off_account(inv.company)),
			"write_off_account": _write_off_account(inv.company),
			"waste_return_types": sorted(_WASTE_RETURN_TYPES),
		},
		"toggles": {
			# Offered whenever a trip fee stands — NOT only when the courier carries
			# cash. A pickup order never had a courier, so the question is moot.
			"can_choose_courier_fee": bool(fee_courier and not is_pickup),
			# Our courier was already paid this order's fee, so it is not offered:
			# the return cannot take paid cash back from him.
			"courier_fee_already_paid": _courier_fee_already_paid(transactions),
			"can_refund_now": bool(refund_available and open_shift),
			"refund_blocked_reason": (
				None
				if not refund_available
				else (None if open_shift else _("Start a shift on this branch to refund cash."))
			),
		},
		"side_effects": {
			"sales_partner": inv.get("sales_partner"),
			"promo_codes": inv.get("custom_promo_codes"),
			"consumable_stock_entry": inv.get("custom_consumable_stock_entry"),
			"woo_order_id": inv.get("woo_order_id"),
		},
		**eligibility,
	}


# ─────────────────────────────────────────────────────────────────────────────
# Journal Entry posting — one door, so the v16 rules are enforced once
# ─────────────────────────────────────────────────────────────────────────────


def _post_return_je(
	*,
	company: str,
	dedup_key: str,
	je_type: str,
	human: str,
	legs: list[dict[str, Any]],
) -> str | None:
	"""Post a balanced, idempotent Journal Entry for a return step.

	Every return posting goes through here so the three v16 rules that have
	already bitten this codebase are enforced in exactly one place:

	1. ``voucher_type`` is ``"Journal Entry"``. ``"Bank Entry"`` triggers
	   ``validate_cheque_info`` and fails deterministically without a cheque no.
	2. Any line on a Receivable/Payable account must carry ``party_type`` and
	   ``party``, or v16 rejects the entry.
	3. Dedup lives in ``user_remark``, never ``title`` — v16 overwrites ``title``
	   with the first account name on validate, so a title-based guard never
	   matches and the entry double-posts on retry.

	*dedup_key* is the **credit note** name, not the source invoice: a second
	partial return against the same invoice must post its own entries rather
	than silently matching the first return's.
	"""
	existing = _find_existing_je_by_tag(company, dedup_key, je_type)
	if existing:
		return existing

	material = [leg for leg in legs if abs(flt(leg.get("amount"))) > _TOL]
	if not material:
		return None

	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = company
	je.posting_date = frappe.utils.nowdate()
	je.title = human[:140]
	_tag_journal_entry(je, dedup_key, je_type, human)

	total_debit = 0.0
	total_credit = 0.0
	for leg in material:
		account = leg.get("account")
		validate_account_exists(account)
		amount = flt(leg.get("amount"))
		is_debit = bool(leg.get("debit"))
		# A negative amount simply flips the side, which keeps callers free of
		# sign bookkeeping.
		if amount < 0:
			amount = abs(amount)
			is_debit = not is_debit

		row: dict[str, Any] = {
			"account": account,
			"debit_in_account_currency": amount if is_debit else 0,
			"credit_in_account_currency": 0 if is_debit else amount,
		}

		party_type = leg.get("party_type")
		party = leg.get("party")
		account_type = frappe.db.get_value("Account", account, "account_type")
		if account_type in {"Receivable", "Payable"} and not (party_type and party):
			frappe.throw(
				_("Return posting error: account {0} needs a party but none was supplied.").format(account)
			)
		if party_type and party:
			row["party_type"] = party_type
			row["party"] = party
		if leg.get("reference_type") and leg.get("reference_name"):
			row["reference_type"] = leg["reference_type"]
			row["reference_name"] = leg["reference_name"]

		je.append("accounts", row)
		total_debit += amount if is_debit else 0
		total_credit += 0 if is_debit else amount

	if abs(total_debit - total_credit) > _TOL:
		frappe.throw(
			_("Return posting error: {0} is unbalanced (debit {1} vs credit {2}).").format(
				je_type, total_debit, total_credit
			)
		)

	je.flags.ignore_permissions = True
	je.save(ignore_permissions=True)
	je.submit()
	return je.name


def plan_return_journal_legs(
	*,
	inv: Any,
	money_state: str,
	return_total: float,
	credit_note_name: str,
	pay_courier_for_trip: bool,
	courier: dict[str, Any] | None,
	courier_release: float | None = None,
) -> list[dict[str, Any]]:
	"""Describe every Journal Entry a return will post, without posting any.

	Shared by the real run and by ``dry_run`` previews, so a dry run exercises
	the same account resolution and the same balancing arithmetic that the live
	posting will — which is what makes it a meaningful check against real data.

	*courier_release* caps what a courier-outstanding return releases from
	Courier Outstanding (``None`` = the whole return, the old behaviour).
	"""
	company = inv.company
	customer = inv.customer
	receivable = get_company_receivable_account(company)
	plans: list[dict[str, Any]] = []

	if money_state == MONEY_UNPAID:
		# Nothing was ever collected: the credit note's debit and the invoice's
		# remaining receivable cancel out. Two lines on the same account, each
		# referencing its own voucher, so both outstandings land on zero.
		plans.append(
			{
				"je_type": JE_AR_KNOCKOFF,
				"human": f"Return knock-off – {inv.name} / {credit_note_name}",
				"legs": [
					{
						"account": receivable,
						"amount": return_total,
						"debit": True,
						"party_type": "Customer",
						"party": customer,
						"reference_type": "Sales Invoice",
						"reference_name": credit_note_name,
					},
					{
						"account": receivable,
						"amount": return_total,
						"debit": False,
						"party_type": "Customer",
						"party": customer,
						"reference_type": "Sales Invoice",
						"reference_name": inv.name,
					},
				],
			}
		)

	elif money_state == MONEY_COURIER_OUTSTANDING:
		# The receivable was moved off Debtors at dispatch and the carrier never
		# remitted. Give the customer their credit and release the carrier's
		# liability in one entry, against Courier Outstanding — which is where
		# dispatch put it for EVERY carrier, a delivery partner's rider included.
		# (It used to release a partner order against the partner's own settlement
		# account, which matched the old model where partner dispatch bypassed
		# Courier Outstanding. It no longer does.)
		#
		# Release only what the courier actually carries. Dispatch put the
		# invoice's outstanding balance on him, so a deposit taken at the branch
		# was never in Courier Outstanding; releasing the full return drove the
		# account negative by the deposit and the settlement then paid that
		# deposit out of the branch till. The unreleased part stays open on the
		# credit note as the customer's credit (or is refunded now).
		release = return_total if courier_release is None else min(return_total, max(courier_release, 0.0))
		release_leg = {
			"account": _get_courier_outstanding_account(company),
			"amount": release,
			"debit": False,
		}
		human = f"Return courier reversal – {inv.name} / {credit_note_name}"
		plans.append(
			{
				"je_type": JE_COURIER_OUTSTANDING,
				"human": human,
				"legs": [
					{
						"account": receivable,
						"amount": release,
						"debit": True,
						"party_type": "Customer",
						"party": customer,
						"reference_type": "Sales Invoice",
						"reference_name": credit_note_name,
					},
					release_leg,
				],
			}
		)

	# MONEY_PREPAID / MONEY_COURIER_SETTLED post no reversal here: the money is
	# already in the branch, so the only question is the refund, handled
	# separately as a Payment Entry (or left as customer credit).

	# The trip fee. *courier* here is whoever is owed the fee (see
	# ``_courier_fee_position``), which is not necessarily someone carrying cash.
	#
	# A delivery partner charges for the trip whether or not the customer keeps the
	# goods, so their fee stands through an ordinary return and stays on the weekly
	# bill. It is taken back only when the operator says the trip never happened —
	# and then on the partner's OWN payable, where dispatch accrued it, never on
	# Creditors. ``shipping_amount`` is zero on a partner row (the fee lives on
	# ``partner_fee``), so the two branches below can never both fire.
	#
	# Which branch fires is decided by the fee position alone. The invoice's own
	# partner flag is stamped at dispatch and never cleared, so an order sent with a
	# partner and then re-dispatched to our courier still carries it: trusting it
	# here took the partner branch, found no partner fee and posted nothing, while
	# the courier's row was still cut by his fee.
	fee_is_partner = bool(courier and int(courier.get("is_partner_order") or 0))
	if not pay_courier_for_trip and courier and fee_is_partner:
		partner_fee = flt(courier.get("partner_fee"))
		delivery_partner = courier.get("delivery_partner")
		if partner_fee > _TOL and delivery_partner:
			plans.append(
				{
					"je_type": JE_PARTNER_REVERSAL,
					"human": f"Return partner fee reversal – {inv.name} / {credit_note_name}",
					"legs": [
						{
							"account": _get_partner_settlement_account(delivery_partner),
							"amount": partner_fee,
							"debit": True,
							"party_type": "Supplier",
							"party": get_delivery_partner_supplier(delivery_partner),
						},
						{
							"account": get_freight_expense_account(company),
							"amount": partner_fee,
							"debit": False,
						},
					],
				}
			)
	elif not pay_courier_for_trip and courier:
		shipping = flt(courier.get("shipping_amount"))
		if shipping > _TOL:
			# The accrual has to be reversed where it was made: on Creditors,
			# against the courier who was going to be paid it.
			accrual_account = get_creditors_account(company)
			party_type = courier.get("party_type")
			party = courier.get("party")
			plans.append(
				{
					"je_type": JE_FREIGHT_REVERSAL,
					"human": f"Return freight reversal – {inv.name} / {credit_note_name}",
					"legs": [
						{
							"account": accrual_account,
							"amount": shipping,
							"debit": True,
							"party_type": party_type,
							"party": party,
						},
						{
							"account": get_freight_expense_account(company),
							"amount": shipping,
							"debit": False,
						},
					],
				}
			)

	return plans


def dry_run_return_postings(invoice_id: str) -> dict[str, Any]:
	"""Resolve and balance every posting a return would make — without writing.

	The highest-value check to run against real production-cloned data: it
	proves account resolution succeeds for every real branch/company/courier
	combination, and that each entry balances, with zero ledger impact.
	"""
	inv = frappe.get_doc("Sales Invoice", str(invoice_id or "").strip())
	money_state = _money_state(inv)
	transactions = _unsettled_courier_transactions(inv.name)
	courier = _courier_fee_position(inv, transactions)
	courier_release = _courier_open_amount(transactions) if money_state == MONEY_COURIER_OUTSTANDING else None

	result: dict[str, Any] = {
		"invoice_id": inv.name,
		"money_state": money_state,
		"ok": True,
		"entries": [],
		"errors": [],
	}

	for pay_courier in (True, False):
		try:
			plans = plan_return_journal_legs(
				inv=inv,
				money_state=money_state,
				return_total=flt(inv.grand_total),
				credit_note_name=f"DRYRUN-{inv.name}",
				pay_courier_for_trip=pay_courier,
				courier=courier,
				courier_release=courier_release,
			)
		except Exception as exc:
			result["ok"] = False
			result["errors"].append({"pay_courier_for_trip": pay_courier, "error": str(exc)})
			continue

		for plan in plans:
			debit = sum(flt(l["amount"]) for l in plan["legs"] if l.get("debit"))
			credit = sum(flt(l["amount"]) for l in plan["legs"] if not l.get("debit"))
			balanced = abs(debit - credit) <= _TOL
			if not balanced:
				result["ok"] = False
				result["errors"].append(
					{
						"je_type": plan["je_type"],
						"debit": debit,
						"credit": credit,
					}
				)
			result["entries"].append(
				{
					"pay_courier_for_trip": pay_courier,
					"je_type": plan["je_type"],
					"debit": debit,
					"credit": credit,
					"balanced": balanced,
					"accounts": [l["account"] for l in plan["legs"]],
				}
			)

	return result


# ─────────────────────────────────────────────────────────────────────────────
# Document builders
# ─────────────────────────────────────────────────────────────────────────────


def _build_credit_note(
	inv: Any, requested: dict[str, float], request_id: str, *, completes_order: bool
) -> Any:
	"""Map the source invoice to a credit note limited to the requested lines.

	*completes_order* decides what happens to the fixed charges — in practice the
	Shipping Income row. See :func:`_apply_fixed_charge_rule`.
	"""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	cn = make_return_doc("Sales Invoice", inv.name)

	keep = []
	for row in cn.items:
		source_row = row.get("sales_invoice_item")
		if source_row in requested:
			# make_return_doc negates quantities; honour the operator's amount.
			row.qty = -abs(requested[source_row])
			keep.append(row)
	if not keep:
		frappe.throw(_("No returnable lines were selected."))
	# Re-index after filtering, otherwise the surviving rows keep the original
	# idx values and the child table has gaps.
	for position, row in enumerate(keep, start=1):
		row.idx = position
	cn.items = keep

	# A credit note is an accounting correction, not a till transaction. Leaving
	# is_pos set would drag POS payment validation and the POS payments table
	# into a document whose money movement we post explicitly instead.
	cn.is_pos = 0
	cn.set("payments", [])
	cn.update_stock = 0
	cn.disable_rounded_total = inv.get("disable_rounded_total")

	# G13: woo_order_id / woo_order_number are copyable custom fields, so the
	# credit note inherits them and the unconditional on_submit outbound hook
	# would push a status update to the live store — re-opening a cancelled or
	# completed order, or creating a brand-new one when the id is blank.
	cn.woo_order_id = None
	cn.woo_order_number = None
	cn.flags.ignore_woo_outbound = True

	# Keep the credit note off the operational board entirely.
	#
	# Clearing the state HERE is necessary but not sufficient, and reading it as
	# sufficient is the landmine: ``Document.insert()`` calls ``_set_defaults()``
	# → ``update_if_missing()``, which re-applies every Custom Field default over
	# an empty value — and ``Sales Invoice-custom_sales_invoice_state`` defaults
	# to "Recieved". So a credit note built with ``None`` here still persists as
	# a live "Recieved" card (confirmed on staging: ACC-SINV-2026-17056). The
	# write that actually sticks is ``_set_credit_note_board_state`` after insert/submit.
	for field in _board_state_fields():
		cn.set(field, None)

	if cn.meta.get_field("custom_return_request_id"):
		cn.custom_return_request_id = request_id

	_apply_fixed_charge_rule(cn, inv, completes_order=completes_order)

	cn.run_method("calculate_taxes_and_totals")
	return cn


def _apply_fixed_charge_rule(cn: Any, inv: Any, *, completes_order: bool) -> None:
	"""Decide how much of the order's fixed charges this credit note gives back.

	``make_return_doc`` copies the taxes table wholesale and negates it. For
	percentage rows that is right — ``calculate_taxes_and_totals`` recomputes them
	from the credit note's own (smaller) net total, so they scale with the goods.
	For ``Actual`` rows it is not: the amount is fixed, so a partial return would
	hand back the *entire* delivery charge for one line out of several, and the
	next partial return would hand it back again. Two partials on a 630 order
	(600 goods + 30 delivery) credited 390 + 270 = 660 — thirty pounds more than
	the customer ever paid — and on a bundle order whose parent line carries zero
	value, returning that line alone credited the full delivery charge for nothing
	at all.

	The rule: a fixed charge is credited **only by the return that completes the
	order**, and only the part not already credited. The delivery happened, so
	while the customer keeps any of the goods they keep the delivery charge with
	them; once everything is back, the whole order is undone and the charge goes
	back with it. Total credited across any number of partial returns therefore
	lands exactly on the invoice total, whichever order the lines come back in.
	"""
	already = _fixed_charges_already_credited(inv.name)
	for row in cn.get("taxes") or []:
		if str(row.charge_type or "") != "Actual":
			continue
		key = (row.account_head or "", row.description or "")
		# The mapper already negated the row, so its magnitude is the original.
		original = abs(flt(row.tax_amount))
		remaining = max(original - flt(already.get(key, 0.0)), 0.0)
		target = remaining if completes_order else 0.0
		# Credit notes carry negative charges; keep the sign the mapper set.
		row.tax_amount = -target
		row.tax_amount_after_discount_amount = -target


def _build_return_delivery_note(original_dn: str, inv_name: str, requested: dict[str, float]) -> Any | None:
	"""Map the original Delivery Note to a return DN for the requested lines."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	# ERPNext v16's mapper leaves `si_detail` EMPTY on the rows it produces and
	# records the source row in `dn_detail` instead, so the invoice line has to
	# be recovered by walking back through the original Delivery Note. Matching
	# on `si_detail` directly silently matched nothing and every return failed
	# with "no rows matching the selected lines".
	source_rows = (
		frappe.get_all(
			"Delivery Note Item",
			filters={"parent": original_dn, "parenttype": "Delivery Note"},
			fields=["name", "si_detail"],
			limit_page_length=0,
		)
		or []
	)
	si_detail_by_dn_row = {r["name"]: r.get("si_detail") for r in source_rows}

	rdn = make_return_doc("Delivery Note", original_dn)

	keep = []
	for row in rdn.items:
		source_row = row.get("si_detail") or si_detail_by_dn_row.get(row.get("dn_detail"))
		if source_row in requested:
			row.qty = -abs(requested[source_row])
			# v16 rejects `against_sales_invoice` without its paired `si_detail`,
			# so stamp both explicitly rather than trusting the mapper.
			row.against_sales_invoice = inv_name
			row.si_detail = source_row
			keep.append(row)
	if not keep:
		return None
	for position, row in enumerate(keep, start=1):
		row.idx = position
	rdn.items = keep
	rdn.flags.ignore_woo_outbound = True
	return rdn


def _resolve_goods_condition(goods_condition: Any, return_type: str) -> str | None:
	"""``restock`` or ``waste`` for this return; ``None`` for a value we do not know.

	An explicit choice wins. With none, the return type decides: "Damaged" goods
	are written off, everything else goes back on the shelf as before.
	"""
	value = str(goods_condition or "").strip().lower().replace("-", "_").replace(" ", "_")
	if not value:
		return GOODS_WASTE if return_type in _WASTE_RETURN_TYPES else GOODS_RESTOCK
	if value in {GOODS_WASTE, "damaged", "write_off", "writeoff"}:
		return GOODS_WASTE
	if value in {GOODS_RESTOCK, "sellable", "back_to_stock"}:
		return GOODS_RESTOCK
	return None


def _write_off_account(company: str) -> str | None:
	"""Where a damaged return's loss is booked: the Company's Stock Adjustment Account.

	The same ledger ``services.stock_handover`` charges for stock lost in transit,
	so every write-off the business makes lands in one place.
	"""
	try:
		return frappe.db.get_value("Company", company, "stock_adjustment_account") or None
	except Exception:
		return None


def _returned_stock_rows(return_delivery_note: str) -> list[dict[str, Any]]:
	"""What the return Delivery Note actually put back, per item and warehouse.

	Read from the stock ledger rather than from the document's rows on purpose: a
	bundle line moves its packed children, not itself, and the ledger is already
	in stock units. Writing off exactly these rows undoes exactly what came back.
	"""
	merged: dict[tuple[str, str], dict[str, Any]] = {}
	for row in (
		frappe.get_all(
			"Stock Ledger Entry",
			filters={
				"voucher_type": "Delivery Note",
				"voucher_no": return_delivery_note,
				"is_cancelled": 0,
				"actual_qty": [">", 0],
			},
			fields=["item_code", "warehouse", "actual_qty", "stock_uom"],
			limit_page_length=0,
		)
		or []
	):
		key = (row.get("item_code") or "", row.get("warehouse") or "")
		if not all(key):
			continue
		slot = merged.setdefault(
			key,
			{"item_code": key[0], "warehouse": key[1], "qty": 0.0, "stock_uom": row.get("stock_uom")},
		)
		slot["qty"] += flt(row.get("actual_qty"))
	return [r for r in merged.values() if r["qty"] > _TOL]


def _write_off_returned_goods(
	inv: Any, return_delivery_note: str, *, credit_note_name: str, reason: str
) -> str | None:
	"""Issue the returned goods straight back out of stock as waste.

	Posted AFTER the return Delivery Note, never instead of it. The Delivery Note
	is what reverses the cost of the sale; skipping it would leave a refunded order
	still carrying its cost of goods. This entry then takes the same goods out of
	the same warehouse and charges them to the Stock Adjustment Account:

	    return DN   DR Stock          / CR Cost of Goods Sold   (sale undone)
	    this entry  DR Stock Adjust.  / CR Stock                (loss recognised)

	Net: stock exactly where dispatch left it, no cost of sale, one waste line.
	Returns ``None`` when the return moved no stock (service-only lines).
	"""
	rows = _returned_stock_rows(return_delivery_note)
	if not rows:
		return None

	company = inv.company
	account = _write_off_account(company)
	if not account:
		frappe.throw(
			_("Set the Stock Adjustment Account on {0} to write off damaged returns.").format(company)
		)
	cost_center = inv.get("cost_center") or frappe.db.get_value("Company", company, "cost_center")

	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Material Issue"
	se.purpose = "Material Issue"
	se.company = company
	se.remarks = f"{WASTE_REMARKS_PREFIX} – {inv.name} / {credit_note_name}: {reason}"[:1000]
	for row in rows:
		line: dict[str, Any] = {
			"item_code": row["item_code"],
			"qty": row["qty"],
			"s_warehouse": row["warehouse"],
			"expense_account": account,
		}
		if row.get("stock_uom"):
			line["uom"] = row["stock_uom"]
			line["stock_uom"] = row["stock_uom"]
			line["conversion_factor"] = 1
		if cost_center:
			line["cost_center"] = cost_center
		se.append("items", line)
	se.flags.ignore_permissions = True
	se.insert(ignore_permissions=True)
	se.submit()
	return se.name


def _compensating_courier_transaction(
	inv: Any,
	courier: dict[str, Any],
	*,
	return_total: float,
	shipping_reversed: float,
	credit_note_name: str,
	partner_fee_reversed: float = 0.0,
) -> str | None:
	"""Insert a negative-amount Courier Transaction that cancels the original.

	One row carries up to three reversals, each zero when it does not apply:
	``amount`` (order cash the courier no longer carries), ``shipping_amount`` (a
	trip fee our own courier is no longer owed) and ``partner_fee`` (a trip fee the
	delivery partner company no longer bills). A fee-only row — amount 0 — is what
	an online-paid order produces, and it is the only thing that makes the fee
	reversal real: the Journal Entry corrects the ledger, but couriers are settled
	from these rows, never from the Creditors balance.

	Courier Transaction is not submittable and has only Unsettled/Settled — there
	is no reversal state to move to. A compensating negative row is the idiom
	that already works everywhere else: ``_create_settlement_journal_entry``
	flips debit/credit per leg for negative amounts and
	``_summarize_courier_transactions`` simply sums, so the ``+X`` / ``-X`` pair
	nets to zero and ``_requires_settlement_entry`` emits no settlement leg for
	it.

	That last part is load-bearing and easy to misread as a double reversal: the
	Journal Entry posted alongside this row is what actually moves the GL. This
	row exists so the courier's *operational* balance stops showing the order.
	"""
	try:
		ct = frappe.new_doc("Courier Transaction")
		ct.party_type = courier.get("party_type")
		ct.party = courier.get("party")
		ct.date = frappe.utils.now_datetime()
		ct.reference_invoice = inv.name
		ct.amount = -abs(flt(return_total))
		ct.shipping_amount = -abs(flt(shipping_reversed))
		# Open only while it holds a cash or own-courier fee position for someone to
		# settle. A row that reverses nothing but a partner fee has no rider position
		# at all — like the prepaid partner dispatch row it mirrors, it is born
		# Settled so it never sits on the courier balances screen as a zero.
		has_rider_position = abs(flt(ct.amount)) > _TOL or abs(flt(ct.shipping_amount)) > _TOL
		ct.status = "Unsettled" if has_rider_position else "Settled"
		ct.payment_mode = "Deferred"
		ct.idempotency_token = f"RET::{credit_note_name}"
		ct.notes = f"Return reversal for {inv.name} (credit note {credit_note_name})"
		if courier.get("delivery_partner"):
			ct.delivery_partner = courier.get("delivery_partner")
		# Mirror the source row's partner flag so the reversal is recognisable as
		# partner-day cash. It carries NO fee of its own: the partner still charges
		# for a trip whose goods came back, so the original fee stands and there is
		# nothing to bill or credit here. Marking it already-billed keeps it out of
		# the weekly reconciliation list, which is a list of trips to pay for.
		ct.is_partner_order = 1 if courier.get("is_partner_order") else 0
		if ct.is_partner_order:
			fee_back = abs(flt(partner_fee_reversed))
			if fee_back > _TOL:
				# The trip never happened: a negative fee line, left UNBILLED, so the
				# weekly reconciliation list shows the trip and its cancellation
				# side by side and the bill nets to what the partner is really owed
				# (it reduces the next bill if this trip was already paid).
				ct.partner_fee = -fee_back
				ct.partner_settled = 0
			else:
				ct.partner_fee = 0
				ct.partner_settled = 1
		ct.flags.ignore_permissions = True
		ct.insert(ignore_permissions=True)
		return ct.name
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Return: compensating CT failed for {inv.name}")
		return None


def _close_netted_courier_rows(invoice_name: str, compensating_ct: str | None) -> list[str]:
	"""Close the courier's open rows on this order when, together, they owe nothing.

	A full return whose fee was also reversed leaves "+X, fee F" beside "-X, fee -F":
	no cash to collect and no fee to pay. Left open, the pair sits on the courier
	balances screen and in every shift-close carry list with nothing anyone can settle
	(order 20622, 2026-12-15). No money moves, so there is no Journal Entry; the rows
	are only marked Settled, with no shift stamp because no drawer was involved.

	Partner rows are left alone: their ``partner_fee`` is billed on its own schedule
	and the weekly reconciliation reads those rows.
	"""
	if not compensating_ct:
		return []
	party = frappe.db.get_value("Courier Transaction", compensating_ct, ["party_type", "party"], as_dict=True)
	if not party:
		return []
	rows = frappe.get_all(
		"Courier Transaction",
		filters={
			"reference_invoice": invoice_name,
			"party_type": party.get("party_type"),
			"party": party.get("party"),
			"status": ["!=", "Settled"],
		},
		fields=["name", "amount", "shipping_amount", "is_partner_order"],
	)
	if len(rows) < 2 or any(int(r.get("is_partner_order") or 0) for r in rows):
		return []
	if abs(sum(flt(r.get("amount")) for r in rows)) > _TOL:
		return []
	if abs(sum(flt(r.get("shipping_amount")) for r in rows)) > _TOL:
		return []
	from jarz_pos.services.courier_carry import mark_settled

	return mark_settled([r["name"] for r in rows])


def _compensating_sales_partner_transaction(inv: Any, *, ratio: float, credit_note_name: str) -> str | None:
	"""Negate the partner's commission row in proportion to what came back."""
	partner = inv.get("sales_partner")
	if not partner:
		return None
	try:
		rows = (
			frappe.get_all(
				"Sales Partner Transactions",
				filters={"reference_invoice": inv.name},
				fields=["name", "amount", "partner_fees", "base_fee", "vat_amount", "status", "pos_profile"],
				limit_page_length=5,
			)
			or []
		)
		original = next((r for r in rows if flt(r.get("amount")) > 0), None)
		if not original:
			return None

		# The token field is UNIQUE, so a compensating row must not reuse the
		# dispatch token (f"SPTRN::{invoice}") or the insert is rejected.
		token = f"SPTRN-RET::{credit_note_name}"
		if frappe.db.exists("Sales Partner Transactions", {"idempotency_token": token}):
			return None

		txn = frappe.new_doc("Sales Partner Transactions")
		txn.sales_partner = partner
		txn.pos_profile = original.get("pos_profile")
		txn.status = "Unsettled"
		txn.date = frappe.utils.now()
		txn.reference_invoice = inv.name
		txn.amount = -abs(flt(original.get("amount"))) * ratio
		txn.partner_fees = -abs(flt(original.get("partner_fees"))) * ratio
		txn.base_fee = -abs(flt(original.get("base_fee"))) * ratio
		txn.vat_amount = -abs(flt(original.get("vat_amount"))) * ratio
		txn.idempotency_token = token
		txn.notes = f"Return reversal for {inv.name} (credit note {credit_note_name})"
		txn.flags.ignore_permissions = True
		txn.insert(ignore_permissions=True)
		return txn.name
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Return: compensating SPT failed for {inv.name}")
		return None


_CASH_LIKE_METHODS = {"", "cash", "cash on delivery", "cod", "cash_on_delivery"}


def resolve_refund_source_account(inv: Any, branch: str) -> tuple[str, bool]:
	"""Ledger a "Refund now" is paid out of, and whether it is the branch till.

	Why: the refund used to come out of branch cash unconditionally, so an order
	the customer paid by InstaPay (money in "Bank Account - J") was refunded from
	the branch drawer, leaving the drawer short and the bank overstated.

	Rule: first, the money ledger a payment was actually received into (a
	submitted Payment Entry against this invoice: bank, wallet, kashier) — this
	also catches an InstaPay deposit on a cash-on-delivery order. Otherwise
	cash / cash-on-delivery / unknown method -> branch cash (unchanged), and any
	other method -> the Mode of Payment's default account for the company; each only if it
	is a non-group Asset ledger of the company that is not a Cash-type ledger
	(a branch till), a party ledger or Courier Outstanding. Anything that
	fails those checks falls back to branch cash. Never raises.
	"""
	company = inv.company
	branch_cash = get_pos_cash_account(branch, company)

	try:
		method = ""
		try:
			from jarz_pos.api.kanban import _get_actual_payment_method_map

			method = str(
				(
					_get_actual_payment_method_map(
						[
							{
								"name": inv.name,
								"outstanding_amount": inv.get("outstanding_amount"),
								"status": inv.get("status"),
								"custom_payment_method": inv.get("custom_payment_method"),
								"sales_partner": inv.get("sales_partner"),
							}
						]
					)
					or {}
				).get(inv.name)
				or ""
			).strip()
		except Exception:
			method = ""
		if not method:
			method = str(inv.get("custom_payment_method") or "").strip()

		try:
			courier_outstanding = _get_courier_outstanding_account(company)
		except Exception:
			courier_outstanding = None

		def _usable(account: str | None) -> bool:
			# A money ledger the refund can be paid from: an Asset leaf of this
			# company that is not a branch till (Cash), not a party ledger and not
			# Courier Outstanding (a COD order's Payment Entry lands there, which
			# says nothing about where the money is now). Kashier card/wallet money
			# sits in "kashier - J", an untyped Current Asset leaf, so Bank-type
			# alone would miss it.
			if not account or account in (branch_cash, courier_outstanding):
				return False
			row = frappe.db.get_value(
				"Account", account, ["is_group", "account_type", "root_type", "company"], as_dict=True
			)
			return bool(
				row
				and not row.get("is_group")
				and row.get("root_type") == "Asset"
				and row.get("account_type") not in ("Cash", "Receivable", "Payable")
				and (not row.get("company") or row.get("company") == company)
			)

		# 1. The ledger the customer's money was actually received into. Checked
		# before the method, because a cash-on-delivery order can carry a deposit
		# paid by InstaPay into the bank; that deposit is what a refund pays back.
		# The newest usable receipt wins; tills and Courier Outstanding are skipped.
		received = frappe.db.sql(
			"""
			SELECT pe.paid_to
			FROM `tabPayment Entry` pe
			JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
			WHERE pe.docstatus = 1 AND pe.payment_type = 'Receive'
			  AND per.reference_doctype = 'Sales Invoice' AND per.reference_name = %s
			ORDER BY pe.creation DESC LIMIT 5
			""",
			(inv.name,),
		)
		for (paid_to,) in received or ():
			if _usable(paid_to):
				return paid_to, False

		if method.lower() in _CASH_LIKE_METHODS:
			return branch_cash, True

		# 2. The Mode of Payment's default ledger for this company.
		default_account = frappe.db.get_value(
			"Mode of Payment Account",
			{"parent": method, "company": company, "parenttype": "Mode of Payment"},
			"default_account",
		)
		if _usable(default_account):
			return default_account, False
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Return: refund account lookup failed for {inv.name}")
	return branch_cash, True


def _create_refund_payment_entry(
	inv: Any, *, credit_note_name: str, amount: float, branch: str
) -> str | None:
	"""Pay the customer back against the credit note, out of the account that
	received the money (see ``resolve_refund_source_account``)."""
	if amount <= _TOL:
		return None

	company = inv.company
	cash_account, _from_cash = resolve_refund_source_account(inv, branch)
	validate_account_exists(cash_account)
	receivable = get_company_receivable_account(company)

	pe = frappe.new_doc("Payment Entry")
	pe.payment_type = "Pay"
	pe.company = company
	pe.posting_date = frappe.utils.getdate()
	pe.posting_time = frappe.utils.nowtime()
	pe.party_type = "Customer"
	pe.party = inv.customer
	pe.paid_from = cash_account
	pe.paid_to = receivable
	pe.party_account = receivable
	pe.paid_amount = amount
	pe.received_amount = amount
	pe.reference_no = f"RET-{credit_note_name}"
	pe.reference_date = frappe.utils.getdate()

	try:
		if frappe.get_meta("Payment Entry").get_field("custom_kanban_profile"):
			pe.custom_kanban_profile = branch
	except Exception:
		pass

	pe.append(
		"references",
		{
			"reference_doctype": "Sales Invoice",
			"reference_name": credit_note_name,
			"total_amount": -abs(amount),
			"outstanding_amount": -abs(amount),
			"allocated_amount": -abs(amount),
		},
	)

	pe.flags.ignore_permissions = True
	try:
		pe.set_missing_values()
	except Exception:
		pass
	pe.insert(ignore_permissions=True)
	pe.submit()
	return pe.name


def _set_credit_note_board_state(doc: Any) -> None:
	"""Stamp an inserted credit note with the ``Returned`` board state.

	The companion to the pre-insert clear in :func:`_build_credit_note`: field
	defaults are re-applied during ``insert()``, so the pre-insert ``None`` comes
	back as ``"Recieved"`` and has to be overwritten once the document exists.

	Writes the ``Returned`` sentinel rather than blanking the field. Blanking
	looks tidier but is a trap: ``custom_sales_invoice_state`` is ``reqd``, and
	``_set_defaults`` is gated on ``is_new()``, so a NULL is never repaired — the
	next full ``save()`` of the credit note (a user editing an allow-on-submit
	field in Desk, say) would die on ``MandatoryError``. The sentinel satisfies
	``reqd``, is semantically true, and costs nothing: the credit note is already
	excluded from the board twice over, by ``is_pos = 0`` on the document and by
	the ``is_pos: 1, is_return: 0`` board filter.

	Straight to the database because ``update_modified=False`` leaves the
	in-memory document's timestamp valid for anything that saves it later.
	"""
	name = str(getattr(doc, "name", "") or "").strip()
	fields = _board_state_fields()
	if not name or not fields:
		return
	try:
		frappe.db.set_value(
			"Sales Invoice",
			name,
			{field: RETURNED_BOARD_STATE for field in fields},
			update_modified=False,
		)
		for field in fields:
			try:
				doc.set(field, RETURNED_BOARD_STATE)
			except Exception:
				pass
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Return: could not set board state on {name}")


def _returned_column_updates(inv: Any) -> dict[str, Any]:
	"""Field updates that park a fully-returned order in the ``Returned`` column.

	Without these the card stays wherever the return found it — usually "Out for
	Delivery" — looking like live work, while ``api.kanban.update_invoice_state``
	now refuses to move a fully-returned order at all. Getting this wrong strands
	the card rather than merely mislabelling it, which is why the caller applies
	it in the *same* save as ``custom_return_status`` (see
	:func:`_stamp_return_state`).
	"""
	fields = _board_state_fields()
	if not fields:
		# Keyword form on purpose: Error Log's title is Data(140) and this
		# message is longer than that.
		frappe.log_error(
			title="Return: board state field missing",
			message=(
				f"Sales Invoice carries none of {_STATE_FIELD_ALIASES}, so "
				f"{getattr(inv, 'name', '') or '?'!s} was fully returned but "
				f"stays on its old board column."
			),
		)
		return {}
	return {field: RETURNED_BOARD_STATE for field in fields}


def _stamp_return_state(
	inv: Any,
	*,
	requested: dict[str, float],
	returned_before: dict[str, float],
	reason: str,
	notes: str | None,
	return_total: float,
) -> str:
	"""Record the return on the source invoice and say whether it is now complete."""
	fully = _completes_the_order(inv, requested, returned_before)
	status = "Fully Returned" if fully else "Partially Returned"
	reason_text = reason if not notes else f"{reason}\nNotes: {notes}"
	prior = flt(inv.get("custom_returned_amount"))

	updates: dict[str, Any] = {
		"custom_return_status": status,
		"custom_return_reason": reason_text,
		"custom_returned_amount": prior + abs(flt(return_total)),
	}

	# Only a FULL return leaves the board: a partial one still has goods with the
	# customer, so the order keeps moving through its normal column.
	#
	# Applied in the SAME save as custom_return_status, deliberately. Split
	# across two saves, a failure on the second one leaves "Fully Returned" with
	# a live board column — and the kanban guard then refuses to move that card,
	# so the order is stranded in exactly the state this feature exists to
	# prevent.
	board_updates = _returned_column_updates(inv) if fully else {}
	try:
		update_submitted_sales_invoice_fields(inv, {**updates, **board_updates}, source="return")
	except Exception:
		if not board_updates:
			raise
		# Degrade rather than lose the return: every document that matters is
		# already posted, and the caller's savepoint covers this call, so raising
		# would roll back the credit note, the return Delivery Note and the
		# journal entries over a cosmetic board field. Retry without the board
		# state; setup.return_board_state.ensure_returned_board_state reconciles
		# the column on the next migrate.
		frappe.log_error(
			frappe.get_traceback(),
			f"Return: board state rejected on {getattr(inv, 'name', '') or '?'!s}",
		)
		# Reload before retrying. update_submitted_sales_invoice_fields normally
		# works on a freshly fetched copy, but it degrades to mutating the doc it
		# was handed if that fetch fails — and its no-op short-circuit compares
		# against the in-memory values. Without this, a failed first attempt that
		# already set the fields in memory would make the retry decide there was
		# nothing to write and report success having written nothing.
		try:
			inv.reload()
		except Exception:
			pass
		update_submitted_sales_invoice_fields(inv, updates)

	if fully:
		_stamp_returned_cancellation_label(inv, reason_text)

	return status


#: Owner decision 2026-11-17: a fully returned order counts as a cancelled order
#: everywhere. The invoice itself is never cancelled (block_cancel_if_dispatched
#: has no bypass), so this label is how it reads as cancelled in Desk and in the
#: cancellation columns of the reports.
RETURNED_CANCELLATION_TYPE = "Returned - Cancelled"


def _stamp_returned_cancellation_label(inv: Any, reason_text: str) -> None:
	"""Label a fully returned original as cancelled. Cosmetic: never fails a return.

	Written with db.set_value, outside the save above, on purpose: a Select
	option a bench has not migrated yet would fail a full save(), and that must
	not roll back a credit note and journal entries over a label.
	"""
	name = str(getattr(inv, "name", "") or "").strip()
	if not name:
		return
	try:
		meta = frappe.get_meta("Sales Invoice")
		values: dict[str, Any] = {}
		if meta.get_field("custom_cancellation_type"):
			values["custom_cancellation_type"] = RETURNED_CANCELLATION_TYPE
		if meta.get_field("custom_cancellation_reason"):
			values["custom_cancellation_reason"] = f"Fully returned: {reason_text}"
		if values:
			frappe.db.set_value("Sales Invoice", name, values, update_modified=False)
			for field, value in values.items():
				inv.set(field, value)
	except Exception:
		try:  # log_error can itself raise; a label must never cost the return
			frappe.log_error(frappe.get_traceback(), f"Return: cancellation label not written on {name}")
		except Exception:
			pass


def run_invoice_return(
	*,
	invoice_id: str,
	lines: Any,
	reason: str,
	return_type: str = "Customer Return",
	refund_mode: str = REFUND_CUSTOMER_CREDIT,
	pay_courier_for_trip: bool = True,
	notes: str | None = None,
	request_id: str | None = None,
	goods_condition: str | None = None,
) -> dict[str, Any]:
	"""Execute a return. Never raises to the caller; returns a result dict.

	*goods_condition* is ``"restock"`` (back on the shelf) or ``"waste"`` (written
	off). Left empty it follows the return type: "Damaged" is waste.

	Structured after ``api.manager._run_invoice_amendment_job``: advisory lock →
	re-verify under the lock → savepoint → build the graph → roll back wholesale
	on any failure. It deliberately shares the amendment's lock key so an amend
	and a return can never interleave on the same invoice.
	"""
	invoice_id = str(invoice_id or "").strip()
	reason = str(reason or "").strip()
	notes = (notes or "").strip() or None
	refund_mode = str(refund_mode or "").strip() or REFUND_CUSTOMER_CREDIT
	return_type = str(return_type or "").strip() or "Customer Return"
	pay_courier_for_trip = _coerce_bool(pay_courier_for_trip)

	if not invoice_id:
		return {"success": False, "error": _("invoice_id is required")}
	if not reason:
		return {"success": False, "error": _("A return reason is required")}
	if refund_mode not in REFUND_MODES:
		return {"success": False, "error": _("Unknown refund mode: {0}").format(refund_mode)}
	if return_type not in RETURN_TYPES:
		return {"success": False, "error": _("Unknown return type: {0}").format(return_type)}
	goods = _resolve_goods_condition(goods_condition, return_type)
	if goods is None:
		return {"success": False, "error": _("Unknown goods condition: {0}").format(goods_condition)}
	if not returns_enabled():
		return {"success": False, "error": _("The return workflow is not enabled.")}

	requested_rows = _parse_lines(lines)
	if not requested_rows:
		return {"success": False, "error": _("Select at least one line to return")}

	inv = frappe.get_doc("Sales Invoice", invoice_id)
	try:
		ensure_profile_scoped_invoice_access(inv, action_label="returning this order")
	except Exception as exc:
		return {"success": False, "error": str(exc)}

	request_id = (
		str(request_id or "").strip()
		or "ret-"
		+ hashlib.sha256(
			json.dumps(
				{
					"invoice": invoice_id,
					"lines": sorted((r["si_detail"], r["qty"]) for r in requested_rows),
					"refund_mode": refund_mode,
					"pay_courier_for_trip": pay_courier_for_trip,
					"return_type": return_type,
					# Only when it differs from the old default, so a request made
					# before this option existed still derives the id it always did.
					**({"goods": goods} if goods_condition and goods == GOODS_WASTE else {}),
				},
				sort_keys=True,
				default=str,
			).encode("utf-8")
		).hexdigest()[:16]
	)

	# Replay guard before taking any lock.
	existing = (
		frappe.get_all(
			"Sales Invoice",
			filters={"custom_return_request_id": request_id, "docstatus": 1},
			pluck="name",
			limit_page_length=1,
		)
		or []
	)
	if existing:
		return {
			"success": True,
			"already_processed": True,
			"request_id": request_id,
			"credit_note": existing[0],
			"invoice_id": invoice_id,
		}

	logger = frappe.logger("jarz_pos.invoice_return")
	lock_key = f"inv:{invoice_id}"
	lock_taken = False
	savepoint = f"invoice_return_{hashlib.sha1(request_id.encode('utf-8')).hexdigest()[:10]}"

	try:
		try:
			lock_taken = bool(frappe.db.sql("SELECT GET_LOCK(%s, 5)", (lock_key,))[0][0])
		except Exception:
			lock_taken = False
		if not lock_taken:
			return {
				"success": False,
				"error": _("This order is being modified elsewhere; try again."),
				"return_block_code": "invoice_locked",
			}

		# Re-read and re-verify under the lock: eligibility computed before the
		# lock can be stale by the time we hold it.
		inv = frappe.get_doc("Sales Invoice", invoice_id)
		eligibility = get_invoice_return_eligibility(inv)
		if not eligibility.get("can_return"):
			return {
				"success": False,
				"error": eligibility.get("return_block_reason"),
				"return_block_code": eligibility.get("return_block_code"),
			}

		returned_before = _returned_qty_by_row(invoice_id)
		row_by_name = {row.name: row for row in inv.items}
		requested: dict[str, float] = {}
		for entry in requested_rows:
			source_row = row_by_name.get(entry["si_detail"])
			if not source_row:
				return {"success": False, "error": _("Unknown invoice line: {0}").format(entry["si_detail"])}
			remaining = flt(source_row.qty) - flt(returned_before.get(source_row.name))
			if entry["qty"] > remaining + _TOL:
				return {
					"success": False,
					"error": _("Cannot return {0} of {1}: only {2} remain.").format(
						entry["qty"], source_row.item_code, max(remaining, 0)
					),
					"return_block_code": "over_return",
				}
			requested[source_row.name] = entry["qty"]

		money_state = _money_state(inv)
		branch = get_invoice_branch(inv)
		transactions = _unsettled_courier_transactions(invoice_id)
		# Two different questions with two different rows: who carries the order's
		# cash, and who is owed the trip fee. They are the same row on a
		# cash-on-delivery order and only there.
		courier = _cash_courier_row(transactions)
		fee_courier = _courier_fee_position(inv, transactions)
		courier_open = _courier_open_amount(transactions)
		deposit_collected = (
			_deposit_collected(inv, transactions) if money_state == MONEY_COURIER_OUTSTANDING else 0.0
		)

		if goods == GOODS_WASTE and not _write_off_account(inv.company):
			# Refused before anything is posted: the alternative is discovering it
			# after the stock is already back and rolling the whole return back.
			return {
				"success": False,
				"error": _("Set the Stock Adjustment Account on {0} to write off damaged returns.").format(
					inv.company
				),
				"return_block_code": "write_off_account_missing",
			}

		if refund_mode == REFUND_CUSTOMER_CREDIT and _employee_credit_return_blocked(inv, money_state):
			return {
				"success": False,
				"error": _(
					"This employee order was already paid, so its return cannot be kept "
					"as credit — staff credit is never paid back through salary. Choose "
					"Refund Now to hand the money back from the branch till."
				),
				"return_block_code": "employee_credit_not_supported",
			}

		if refund_mode == REFUND_NOW:
			if money_state not in {MONEY_PREPAID, MONEY_COURIER_SETTLED} and deposit_collected <= _TOL:
				return {
					"success": False,
					"error": _("There is no collected payment to refund for this order."),
					"return_block_code": "nothing_to_refund",
				}
			try:
				ensure_open_shift_for_invoice(inv, action_label="refunding a return")
			except (ShiftRequiredError, ClosedShiftError) as shift_err:
				return {
					"success": False,
					"error": str(getattr(shift_err, "message", None) or shift_err),
					"return_block_code": "shift_required",
				}

		try:
			frappe.db.savepoint(savepoint)
		except Exception:
			savepoint = ""

		try:
			original_dn = _original_delivery_note(invoice_id)

			# 1. Stock back first — if this fails nothing else should exist.
			rdn = _build_return_delivery_note(original_dn, invoice_id, requested)
			if rdn is None:
				raise frappe.ValidationError(
					_("The original Delivery Note has no rows matching the selected lines.")
				)
			rdn.flags.ignore_permissions = True
			rdn.insert(ignore_permissions=True)
			rdn.submit()

			# 2. Revenue reversal + customer credit.
			#
			# Whether this return closes the order out decides whether the credit
			# note carries the delivery charge, so it is computed once here and
			# reused by the status stamp in step 6 — the two must not disagree.
			completes_order = _completes_the_order(inv, requested, returned_before)
			cn = _build_credit_note(inv, requested, request_id, completes_order=completes_order)
			if cn.meta.get_field("custom_return_type"):
				cn.custom_return_type = return_type
			if cn.meta.get_field("custom_return_courier_paid"):
				# What will actually happen, not what was asked for: with no
				# reversible fee the courier keeps it, and stamping "not paid"
				# would hide a fee he really received from every report that
				# reads this flag.
				cn.custom_return_courier_paid = 0 if (fee_courier and not pay_courier_for_trip) else 1
			if cn.meta.get_field("custom_return_refund_mode"):
				cn.custom_return_refund_mode = (
					"Refund Now" if refund_mode == REFUND_NOW else "Customer Credit"
				)
			cn.flags.ignore_permissions = True
			cn.insert(ignore_permissions=True)
			cn.submit()
			# insert() re-applied the "Recieved" field default over the None set
			# in _build_credit_note, so the board state has to be corrected here —
			# after the document exists — or the credit note reads as a live card.
			_set_credit_note_board_state(cn)

			# 2b. Unsellable goods leave stock again, as waste. After the return
			# Delivery Note on purpose — see _write_off_returned_goods — and inside
			# the savepoint, so a write-off that cannot post takes the whole return
			# with it instead of leaving damaged jars counted as stock.
			waste_entry = None
			if goods == GOODS_WASTE:
				waste_entry = _write_off_returned_goods(
					inv, rdn.name, credit_note_name=cn.name, reason=reason
				)

			return_total = abs(flt(cn.grand_total))
			ratio = (return_total / flt(inv.grand_total)) if flt(inv.grand_total) else 1.0
			ratio = min(max(ratio, 0.0), 1.0)

			# What the courier carries for this return vs what the branch already
			# holds (a deposit). Only the former leaves Courier Outstanding.
			courier_release = (
				min(return_total, courier_open) if money_state == MONEY_COURIER_OUTSTANDING else None
			)
			branch_held_part = (
				max(return_total - courier_release, 0.0) if courier_release is not None else 0.0
			)

			# 3. Money that already moved.
			journal_entries: list[str] = []
			plans = plan_return_journal_legs(
				inv=inv,
				money_state=money_state,
				return_total=return_total,
				credit_note_name=cn.name,
				pay_courier_for_trip=pay_courier_for_trip,
				courier=fee_courier,
				courier_release=courier_release,
			)
			for plan in plans:
				posted = _post_return_je(
					company=inv.company,
					dedup_key=cn.name,
					je_type=plan["je_type"],
					human=plan["human"],
					legs=plan["legs"],
				)
				if posted:
					journal_entries.append(posted)

			# 4. Operational counter-rows.
			#
			# The fee legs mirror the Journal Entries planned above exactly: a fee
			# reversed in the ledger with no row here is invisible to every
			# settlement screen (they read these rows, not Creditors), which is how a
			# reversed fee used to be paid out anyway.
			shipping_reversed, partner_fee_reversed = _planned_fee_reversals(plans)
			fee_reversed = shipping_reversed + partner_fee_reversed
			cash_released = bool(courier and money_state == MONEY_COURIER_OUTSTANDING)

			compensating_ct = None
			if cash_released or shipping_reversed > _TOL or partner_fee_reversed > _TOL:
				compensating_ct = _compensating_courier_transaction(
					inv,
					# Same party either way; the cash row wins when both exist.
					(courier if cash_released else None) or fee_courier or courier,
					# Cancel only what the courier carried; a larger negative row
					# would net his balance below zero by the deposit.
					return_total=(flt(courier_release) if cash_released else 0.0),
					shipping_reversed=shipping_reversed,
					partner_fee_reversed=partner_fee_reversed,
					credit_note_name=cn.name,
				)
				if compensating_ct is None:
					# The ledger has moved — the fee is gone, or the cash is off
					# Courier Outstanding — and couriers are settled from these rows.
					# Without the row he is still paid the fee, or still asked for
					# cash on goods that came back. Better no return than a silent
					# mismatch: the savepoint takes the postings above with it.
					raise frappe.ValidationError(
						_("The courier's balance could not be updated for this return. Nothing was posted; try again.")
					)
				_close_netted_courier_rows(inv.name, compensating_ct)
			compensating_spt = _compensating_sales_partner_transaction(
				inv, ratio=ratio, credit_note_name=cn.name
			)

			# 5. Refund or leave as credit.
			#
			# Never hand back more cash than the customer actually put in.
			# ``_money_state`` reads anything with a non-full outstanding balance
			# as "prepaid", so a half-paid order would otherwise refund the whole
			# return total out of the till. Whatever the cap withholds simply stays
			# on the credit note as customer credit, which is where an
			# over-refund's difference belonged in the first place.
			refund_pe = None
			refund_amount = 0.0
			if refund_mode == REFUND_NOW:
				if money_state == MONEY_COURIER_OUTSTANDING:
					# Only the deposit part is in the branch; the courier's part was
					# released above and is not cash anyone holds.
					collected = deposit_collected
					refund_amount = min(branch_held_part, deposit_collected)
				else:
					collected = max(flt(inv.grand_total) - flt(inv.outstanding_amount), 0.0)
					refund_amount = min(return_total, collected)
				if refund_amount < return_total - _TOL:
					logger.warning(
						f"return refund capped on {inv.name}: requested {return_total}, "
						f"collected {collected}; remainder left as customer credit"
					)
				refund_pe = _create_refund_payment_entry(
					inv, credit_note_name=cn.name, amount=refund_amount, branch=branch
				)

			# 6. Source-invoice state.
			return_status = _stamp_return_state(
				inv,
				requested=requested,
				returned_before=returned_before,
				reason=reason,
				notes=notes,
				return_total=return_total,
			)

			# 7. Promo redemptions — only on a full return. On a partial the
			# order still met the promo's minimums, so the redemption stands.
			promo_reversed = False
			if return_status == "Fully Returned":
				try:
					from jarz_pos.services.promo_codes import reverse_redemptions_on_cancel

					reverse_redemptions_on_cancel(inv)
					promo_reversed = True
				except Exception:
					frappe.log_error(frappe.get_traceback(), f"Return: promo reversal failed for {inv.name}")

			# Consumables are deliberately NOT reversed: the packaging was
			# physically used on the trip and stays a real cost.

			audit = (
				f"Return processed by {frappe.session.user}\n"
				f"Reason: {reason}\n"
				f"Type: {return_type} | Refund: {refund_mode} | "
				f"Courier paid for trip: {fee_reversed <= _TOL}"
				+ (
					" (asked to remove the fee; none was still unpaid, so it stands)\n"
					if (not pay_courier_for_trip and fee_reversed <= _TOL)
					else "\n"
				)
				+ f"Credit note: {cn.name} | Return DN: {rdn.name}\n"
				+ (
					f"Goods: written off as waste ({waste_entry or 'no stock moved'})\n"
					if goods == GOODS_WASTE
					else "Goods: back to stock\n"
				)
				+ f"Request ID: {request_id}"
			)
			for target in (inv.name, cn.name):
				try:
					frappe.get_doc("Sales Invoice", target).add_comment("Comment", audit)
				except Exception:
					pass

			# An InstaPay/Wallet order awaiting a transfer: the credit note copied
			# the "Awaiting Payment" flag, and a full return leaves nothing owed.
			# Clear both now, retiring the pending receipt, instead of leaving them
			# on the receipts list until the hourly sweep. Never raises.
			try:
				from jarz_pos.services.delivery_handling import reconcile_payment_confirmation

				reconcile_payment_confirmation(cn.name)
				reconcile_payment_confirmation(inv.name)
			except Exception:
				logger.warning(f"awaiting-payment reconcile failed after return on {inv.name}")

			result = {
				"success": True,
				"request_id": request_id,
				"invoice_id": inv.name,
				"credit_note": cn.name,
				"return_delivery_note": rdn.name,
				"goods_condition": goods,
				"waste_stock_entry": waste_entry,
				"journal_entries": journal_entries,
				"compensating_courier_transaction": compensating_ct,
				"compensating_sales_partner_transaction": compensating_spt,
				"refund_payment_entry": refund_pe,
				"refund_account": (
					frappe.db.get_value("Payment Entry", refund_pe, "paid_from") if refund_pe else None
				),
				"refund_amount": refund_amount,
				"courier_fee_reversed": round(fee_reversed, 2),
				# Asked to remove the fee and could not: nothing unpaid stood.
				"courier_fee_not_reversible": bool(not pay_courier_for_trip and fee_reversed <= _TOL),
				"return_status": return_status,
				"money_state": money_state,
				"return_total": return_total,
				"promo_reversed": promo_reversed,
			}

			try:
				from jarz_pos.constants import WS_EVENTS
				from jarz_pos.utils.realtime import publish_invoice_event_by_name

				publish_invoice_event_by_name(WS_EVENTS.KANBAN_UPDATE, result, inv.name)
			except Exception:
				logger.warning(f"realtime publish failed for return on {inv.name}")

			logger.info({"event": "invoice_return_completed", **result})
			return result

		except Exception as exc:
			if savepoint:
				try:
					frappe.db.rollback(save_point=savepoint)
				except Exception:
					pass
			frappe.log_error(frappe.get_traceback(), f"invoice_return failed for {invoice_id}")
			return {"success": False, "request_id": request_id, "error": str(exc)}

	finally:
		if lock_taken:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (lock_key,))
			except Exception:
				pass
