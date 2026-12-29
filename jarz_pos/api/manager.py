"""Manager Dashboard APIs for Branch Live Feed.

Endpoints:
- get_transfer_target_branches: list accessible active POS Profiles without balance data for transfer pickers.
- get_manager_dashboard_summary: list accessible POS Profiles with cash account and current balance.
- get_manager_orders: recent invoices feed filtered by branch (POS Profile) or all, optional by state.
- get_manager_states: return available Sales Invoice state options (same as Kanban columns).
- update_cancelled_invoice_status_fields: update limited workflow fields on cancelled Sales Invoices.
- update_invoice_branch: reassign a submitted Sales Invoice by changing custom_kanban_profile only.
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Optional, Union

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

from jarz_pos.constants import ACCOUNTS, ROLES, WS_EVENTS

try:
	# ERPNext helper to get account balance as of today
	from erpnext.accounts.utils import get_balance_on  # type: ignore
except Exception:
	get_balance_on = None  # type: ignore

try:
	from jarz_pos.utils.account_utils import get_pos_cash_account
except Exception:

	def get_pos_cash_account(pos_profile: str, company: str) -> str:  # type: ignore
		# Fallback: try to resolve a Cash account roughly matching the profile name
		acc = frappe.db.get_value(
			"Account",
			{
				"company": company,
				"parent_account": ["like", f"%{ACCOUNTS.CASH_IN_HAND}%"],
				"account_name": ["like", f"%{pos_profile}%"],
				"is_group": 0,
			},
			"name",
		)
		if acc:
			return acc
		# last resort: company's default cash account
		return frappe.get_cached_value("Company", company, "default_cash_account") or "Cash"


try:
	from jarz_pos.api.notifications import notify_invoice_reassignment
except Exception:

	def notify_invoice_reassignment(*args, **kwargs):  # type: ignore
		return None


try:
	from jarz_pos.utils.invoice_utils import (
		assert_pos_profile_matches_territory,
		format_invoice_data,
		read_invoice_shipping_income,
		resolve_order_territory,
	)
except Exception:

	def format_invoice_data(invoice_doc):  # type: ignore
		return {"name": getattr(invoice_doc, "name", None)}

	def read_invoice_shipping_income(invoice_doc):  # type: ignore
		return 0.0

	def assert_pos_profile_matches_territory(*args, **kwargs):  # type: ignore
		return None

	def resolve_order_territory(*args, **kwargs):  # type: ignore
		return None


try:
	from jarz_pos.services.invoice_creation import create_pos_invoice as _create_amendment_invoice
except Exception:
	_create_amendment_invoice = None  # type: ignore

try:
	# Reused verbatim so the amendment path never grows a second, drifting notion of
	# what a price-list name is.
	from jarz_pos.services.invoice_creation import _normalize_price_list_name
except Exception:  # pragma: no cover - defensive, mirrors the import above

	def _normalize_price_list_name(value):  # type: ignore
		cleaned = str(value or "").strip()
		return cleaned or None


from jarz_pos.services.amendment_carry import apply_source_bundle_pricing as _apply_source_bundle_pricing
from jarz_pos.services.amendment_carry import apply_source_line_pricing as _apply_source_line_pricing
from jarz_pos.services.amendment_carry import build_amendment_carry as _build_amendment_carry
from jarz_pos.services.amendment_carry import parse_requested_promo_codes as _parse_requested_promo_codes
from jarz_pos.services.amendment_carry import with_requested_promo_codes as _with_requested_promo_codes
from jarz_pos.services.amendment_cart import build_amendment_cart_from_invoice
from jarz_pos.services import factory_fulfilment as _factory_fulfilment
from jarz_pos.services.state_log import record_state_change
from jarz_pos.utils.access_control import (
	ensure_profile_scoped_invoice_access as _shared_ensure_profile_scoped_invoice_access,
)
from jarz_pos.utils.access_control import (
	get_user_pos_profiles,
	get_users_for_pos_profiles,
)
from jarz_pos.utils.invoice_utils import get_woo_order_ids, normalize_woo_order_id

# Renders a Time column (a timedelta) as HH:MM:SS without treating 00:00 as unset.
from jarz_pos.utils.posting_datetime import format_time_value
from jarz_pos.utils.realtime import publish_invoice_event, publish_to_branches

# Allowed states for invoice transfer (normalized: lowercase, no extra spaces)
# These match the actual field values: "Received", "In Progress"
# Note: "recieved" (misspelled) included for backward compatibility with existing data.
# The "Ready" stage was removed 2026-10-13; a legacy "Ready" row not yet converted by
# the kanban_drop_ready_state patch is read as "In Progress" (see _normalize_prep_state).
_ALLOWED_TRANSFER_STATES = {"received", "recieved", "in progress", "preparing"}
_ALLOWED_AMENDMENT_STATES = _ALLOWED_TRANSFER_STATES


def _normalize_prep_state(state: Any) -> str:
	"""Lower-cased state with the removed "Ready" stage read as "In Progress"."""
	normalized = str(state or "").strip().lower()
	return "in progress" if normalized == "ready" else normalized


def _current_user_allowed_profiles() -> list[str]:
	"""Return POS Profiles the current user can manage.

	Branch membership is the POS Profile User child table for *everyone*: a
	manager is added to the branches they run, exactly like a staff member.
	Only ``Administrator`` still sees every profile.

	This used to hand System Manager / POS Manager the full list while the
	Kanban board scoped the same user to their linked profiles — the manager
	feed would list an order that the board then refused to open.
	"""
	return get_user_pos_profiles()


def _has_manager_dashboard_access() -> bool:
	roles = {str(role or "").strip() for role in (frappe.get_roles() or []) if str(role or "").strip()}
	allowed = ROLES.ADMIN | ROLES.LINE_MANAGER_TIER
	return bool(roles.intersection(allowed))


def _ensure_manager_dashboard_access() -> None:
	"""Ensure the current user has JARZ Manager, Line Manager, or admin-level role for dashboard access."""
	if not _has_manager_dashboard_access():
		frappe.throw(_("Not permitted: Manager Dashboard access required"), frappe.PermissionError)


def _has_shift_monitor_access() -> bool:
	roles = {str(role or "").strip() for role in (frappe.get_roles() or []) if str(role or "").strip()}
	allowed = ROLES.ADMIN | ROLES.LINE_MANAGER_TIER
	return bool(roles.intersection(allowed))


def _ensure_shift_monitor_access() -> None:
	if not _has_shift_monitor_access():
		frappe.throw(_("Not permitted: Shift monitor access required"), frappe.PermissionError)


def _get_all_active_pos_profiles() -> list[str]:
	try:
		return frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name") or []
	except Exception:
		return []


def _current_user_shift_monitor_profiles() -> list[str]:
	"""Branches whose shifts this user may monitor.

	The role check says the user may open the monitor at all; the branch list
	says whose shifts they see. Previously every monitor user saw every active
	profile, which contradicted the branch scoping applied everywhere else.
	"""
	_ensure_shift_monitor_access()
	return _current_user_allowed_profiles()


def _coerce_shift_monitor_date(value: str | None, fallback: str):
	if not value:
		return getdate(fallback)
	try:
		return getdate(value)
	except Exception:
		frappe.throw(_("Invalid date: {0}").format(value))


def _normalize_shift_monitor_status(status: str | None) -> str:
	normalized = str(status or "all").strip().lower()
	if normalized not in {"all", "open", "closed"}:
		frappe.throw(_("Invalid status filter: {0}").format(status))
	return normalized


def _sum_shift_amount(rows: Any, fieldname: str) -> float:
	total = 0.0
	for row in rows or []:
		if isinstance(row, dict):
			total += flt(row.get(fieldname))
		else:
			total += flt(getattr(row, fieldname, 0))
	return flt(total, 2)


def _shift_monitor_user_details(
	user: str,
	user_cache: dict[str, dict[str, str | None]],
) -> dict[str, str | None]:
	normalized_user = str(user or "").strip()
	if not normalized_user:
		return {
			"user": None,
			"full_name": None,
			"employee": None,
			"employee_name": None,
		}

	cached = user_cache.get(normalized_user)
	if cached is not None:
		return cached

	full_name = frappe.db.get_value("User", normalized_user, "full_name")
	employee = frappe.db.get_value(
		"Employee",
		{"user_id": normalized_user},
		["name", "employee_name"],
		as_dict=True,
	)
	cached = {
		"user": normalized_user,
		"full_name": full_name,
		"employee": employee.get("name") if employee else None,
		"employee_name": employee.get("employee_name") if employee else None,
	}
	user_cache[normalized_user] = cached
	return cached


def _find_linked_pos_closing_entry(opening_name: str) -> str | None:
	linked = frappe.db.get_value("POS Opening Entry", opening_name, "pos_closing_entry")
	if linked:
		return linked
	return frappe.db.get_value(
		"POS Closing Entry",
		{"pos_opening_entry": opening_name},
		"name",
	)


def _build_shift_monitor_row(
	opening: Any,
	*,
	user_cache: dict[str, dict[str, str | None]],
	carry: dict[str, Any] | None = None,
) -> dict[str, Any]:
	from jarz_pos.api.shift import _resolve_pos_profile_account

	opening_user = _shift_monitor_user_details(getattr(opening, "user", None), user_cache)
	opening_amount = _sum_shift_amount(getattr(opening, "balance_details", None), "opening_amount")
	cash_account = _resolve_pos_profile_account(
		getattr(opening, "company", None),
		getattr(opening, "pos_profile", None),
		None,
		None,
	)

	closing_name = _find_linked_pos_closing_entry(opening.name)
	closing = frappe.get_doc("POS Closing Entry", closing_name) if closing_name else None

	closed_by = {"user": None, "full_name": None, "employee": None, "employee_name": None}
	expected_closing_amount = None
	actual_closing_amount = None
	difference_amount = None
	difference_kind = "none"
	closed_at = None
	journal_entry = None

	if closing:
		closing_user = (
			getattr(closing, "owner", None)
			or getattr(closing, "modified_by", None)
			or getattr(opening, "modified_by", None)
		)
		closed_by = _shift_monitor_user_details(closing_user, user_cache)
		expected_closing_amount = _sum_shift_amount(
			getattr(closing, "payment_reconciliation", None),
			"expected_amount",
		)
		actual_closing_amount = _sum_shift_amount(
			getattr(closing, "payment_reconciliation", None),
			"closing_amount",
		)
		difference_amount = flt(actual_closing_amount - expected_closing_amount, 2)
		if difference_amount > 0:
			difference_kind = "surplus"
		elif difference_amount < 0:
			difference_kind = "shortage"
		closed_at = (
			getattr(closing, "period_end_date", None)
			or getattr(closing, "modified", None)
			or getattr(opening, "period_end_date", None)
		)
		journal_entry = frappe.db.get_value(
			"Journal Entry",
			{
				"user_remark": ["like", f"%{opening.name}%"],
				"docstatus": 1,
			},
			"name",
		)

	shift_status = "closed" if closing else "open"
	# Courier money this shift handed forward, and money a previous shift handed
	# to it. Read from the Courier Transaction stamps rather than from the till,
	# because none of it ever passed through the drawer on the night it was
	# carried. Computed in bulk by the caller — see get_shift_carry_stats_bulk.
	from jarz_pos.services.courier_carry import EMPTY_CARRY_STATS

	carry = carry or EMPTY_CARRY_STATS
	return {
		"pos_profile": getattr(opening, "pos_profile", None),
		"company": getattr(opening, "company", None),
		"shift_status": shift_status,
		"opening_entry": getattr(opening, "name", None),
		"closing_entry": closing_name,
		"opened_at": getattr(opening, "period_start_date", None),
		"opened_by_user": opening_user["user"],
		"opened_by_full_name": opening_user["full_name"],
		"opened_by_employee": opening_user["employee"],
		"opened_by_employee_name": opening_user["employee_name"],
		"closed_at": closed_at,
		"closed_by_user": closed_by["user"],
		"closed_by_full_name": closed_by["full_name"],
		"closed_by_employee": closed_by["employee"],
		"closed_by_employee_name": closed_by["employee_name"],
		"cash_account": cash_account,
		"opening_amount": opening_amount,
		"expected_closing_amount": expected_closing_amount,
		"actual_closing_amount": actual_closing_amount,
		"difference_amount": difference_amount,
		"difference_kind": difference_kind,
		"journal_entry": journal_entry,
		"carried_out_count": carry["carried_out_count"],
		"carried_out_amount": carry["carried_out_amount"],
		"settled_in_count": carry["settled_in_count"],
		"settled_in_amount": carry["settled_in_amount"],
	}


def _ensure_profile_scoped_invoice_access(
	inv: Any,
	*,
	action_label: str,
	extra_profiles: list[str] | None = None,
) -> None:
	"""Assert the current user may act on this invoice's branch.

	Holding a manager role no longer waives the branch check — a manager is
	scoped to the branches they were added to, same as anyone else.
	"""
	_shared_ensure_profile_scoped_invoice_access(
		inv,
		action_label=action_label,
		extra_profiles=extra_profiles,
	)


def _get_state_field_options() -> list[str]:
	"""Return list of Sales Invoice state options without reading Custom Field doc.
	Prefers 'custom_sales_invoice_state', falls back to legacy names.
	"""
	try:
		meta = frappe.get_meta("Sales Invoice")
		for field_name in ["custom_sales_invoice_state", "sales_invoice_state", "custom_state", "state"]:
			field = meta.get_field(field_name)
			if field and getattr(field, "options", None):
				options = [opt.strip() for opt in field.options.split("\n") if opt.strip()]
				if options:
					return options
		return []
	except Exception:
		return []


def _state_key(value: str | None) -> str | None:
	"""Normalize a state label into the websocket state-key format."""
	if not value:
		return None
	return str(value).strip().lower().replace(" ", "_")


def _match_option(value: str | None, options: list[str]) -> str | None:
	"""Return the canonical option that matches value case-insensitively."""
	cleaned_value = str(value or "").strip()
	if not cleaned_value:
		return None
	for option in options:
		if option.lower() == cleaned_value.lower():
			return option
	return None


def _get_acceptance_field_options() -> list[str]:
	"""Return Acceptance Status select options from Sales Invoice metadata."""
	try:
		field = frappe.get_meta("Sales Invoice").get_field("custom_acceptance_status")
		if field and getattr(field, "options", None):
			return [opt.strip() for opt in field.options.split("\n") if opt.strip()]
	except Exception:
		pass
	return []


def _resolve_pos_profile_warehouse(pos_profile_name: str) -> str:
	"""Resolve the stock source warehouse for a POS Profile."""
	warehouse = (frappe.db.get_value("POS Profile", pos_profile_name, "warehouse") or "").strip()
	if not warehouse:
		raise frappe.ValidationError(_(f"Target POS Profile {pos_profile_name} has no warehouse configured."))
	if not frappe.db.exists("Warehouse", warehouse):
		raise frappe.ValidationError(
			_(f"Configured warehouse {warehouse} for POS Profile {pos_profile_name} was not found.")
		)
	return warehouse


def _validate_transfer_target_warehouse(inv: Any, target_warehouse: str) -> None:
	"""Ensure the target warehouse is compatible with the Sales Invoice company."""
	invoice_company = str(inv.get("company") or "").strip()
	warehouse_company = str(frappe.db.get_value("Warehouse", target_warehouse, "company") or "").strip()
	if invoice_company and warehouse_company and invoice_company != warehouse_company:
		raise frappe.ValidationError(
			_(f"Target warehouse {target_warehouse} belongs to a different company.")
		)


def _get_transfer_stock_rows(inv: Any) -> list[Any]:
	"""Return invoice rows whose warehouse must follow branch reassignment."""
	stock_rows: list[Any] = []
	item_stock_cache: dict[str, bool] = {}

	for row in list(getattr(inv, "items", []) or []):
		item_code = str(getattr(row, "item_code", "") or "").strip()
		if not item_code:
			continue
		if item_code not in item_stock_cache:
			item_stock_cache[item_code] = bool(
				int(frappe.db.get_value("Item", item_code, "is_stock_item") or 0)
			)
		if item_stock_cache[item_code]:
			stock_rows.append(row)

	return stock_rows


def _find_submitted_delivery_notes(invoice_name: str) -> list[str]:
	"""Return submitted Delivery Notes already linked to the Sales Invoice."""
	rows = (
		frappe.get_all(
			"Delivery Note Item",
			filters={"against_sales_invoice": invoice_name, "docstatus": 1},
			pluck="parent",
			limit_page_length=20,
		)
		or []
	)
	return sorted({row for row in rows if row})


def _find_submitted_payment_entries(invoice_name: str) -> list[str]:
	"""Return submitted Payment Entries already linked to the Sales Invoice."""
	ref_rows = (
		frappe.get_all(
			"Payment Entry Reference",
			filters={
				"reference_doctype": "Sales Invoice",
				"reference_name": invoice_name,
				"parenttype": "Payment Entry",
			},
			pluck="parent",
			limit_page_length=0,
		)
		or []
	)
	payment_entry_names = sorted({row for row in ref_rows if row})
	if not payment_entry_names:
		return []

	submitted = (
		frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", payment_entry_names], "docstatus": 1},
			pluck="name",
			limit_page_length=0,
		)
		or []
	)
	return sorted({row for row in submitted if row})


#: Money comparisons on an amendment are exact-to-the-piastre by intent: a
#: tolerance wide enough to absorb a real difference would let one through.
_PAYMENT_TOLERANCE = 0.01


def _find_closed_shift_holding_till(
	voucher_creation: Any, paid_to: str, company: str
) -> dict[str, Any] | None:
	"""Return the closed shift whose OWN till is ``paid_to``, or None.

	Deliberately not :func:`find_closed_shift_covering`, which answers a different
	question. That helper returns ONE arbitrary covering entry (``limit=1``) because
	for cancellation any covering shift is disqualifying. Here the account decides,
	so a single arbitrary row is the wrong shape twice over: several branches close
	tills over the same minutes, and the one returned first is usually not the one
	that holds this money. Comparing its till made the refusal miss a real till
	payment inside its own closed shift — verified against
	``ACC-PAY-2026-015546`` / ``POS-CLO-2026-00015`` on staging.

	So: enumerate every closed shift covering the instant, and refuse only if one of
	them reconciles the very account the payment landed in.
	"""
	if not voucher_creation or not paid_to:
		return None
	try:
		from jarz_pos.utils.account_utils import get_pos_cash_account

		rows = (
			frappe.get_all(
				"POS Closing Entry",
				filters={
					"docstatus": 1,
					"period_start_date": ["<=", voucher_creation],
					"period_end_date": [">=", voucher_creation],
				},
				fields=["name", "pos_profile", "company"],
				limit_page_length=0,
			)
			or []
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Closed-shift till lookup failed")
		return None

	for row in rows:
		try:
			till = get_pos_cash_account(row.get("pos_profile"), row.get("company") or company)
		except Exception:
			continue
		if till and str(till).strip() == str(paid_to).strip():
			return row
	return None


def evaluate_amendment_payment_migration(inv: Any) -> dict[str, Any]:
	"""Describe what has to happen to a source invoice's payment when it is amended.

	An amendment cancels the source invoice, and ERPNext will not let it cancel
	while a submitted Payment Entry is allocated to it — so the amendment cancels
	the Payment Entries first. For a cash-on-delivery order that is the whole
	story: there is nothing to cancel and the replacement is unpaid, which is
	correct. For a **prepaid** order it is not: the customer's money is sitting in
	a gateway account (``kashier - J`` for a Kashier order), and cancelling the
	Payment Entry without re-booking one against the replacement turns a settled
	order into an open receivable for money the business already holds.

	Nothing repaid it, because nothing did: ``create_pos_invoice`` books a Payment
	Entry only for an Employee counter-paid order and for an online *sales partner*
	order, and a Woo gateway order is neither. The Woo app's own inbound amendment
	lane does migrate the payment
	(``jarz_woocommerce_integration.services.order_amendment``), but that lane only
	runs when somebody edits the order **in WooCommerce**. The POS "Edit Invoice"
	button — the one an operator actually presses — reached none of it.

	Returns a dict shaped like the other eligibility helpers:

	``has_payment``
	    Submitted Payment Entries exist and must be carried across.
	``can_migrate``
	    False means the amendment must be refused rather than attempted; the money
	    is in a shape this flow cannot reproduce safely.
	``payment_entries`` / ``payment_entry_rows`` / ``allocated_total``
	    What to re-book, captured while the entries are still live — after the
	    cancel loop has run this information is only recoverable from the
	    cancelled documents.

	The question asked is strictly "does a submitted Payment Entry exist", NEVER
	"does the invoice look settled". ``outstanding_amount`` reads 0 both when an
	order was paid and when nothing populated the field — the same trap as
	``custom_delivery_income``, whose NOT NULL DEFAULT 0 makes "never overridden"
	and "overridden to free" indistinguishable. Refusing an amendment on that
	inference makes legitimately amendable orders permanently uneditable, which is
	a worse failure than the one being prevented. An invoice settled by a Journal
	Entry rather than a Payment Entry is already refused upstream by
	``journal_entry_exists``; one settled by nothing at all has no payment to lose,
	so this returns "nothing to do" and the behaviour is exactly what it was before.

	Deliberately mirrors the Woo lane's checks rather than sharing code with it:
	the two apps never import each other, and duplicating three boolean guards is a
	smaller cost than a cross-app dependency.
	"""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()
	empty: dict[str, Any] = {
		"has_payment": False,
		"can_migrate": True,
		"block_code": None,
		"block_reason": None,
		"payment_entries": [],
		"payment_entry_rows": [],
		"allocated_total": 0.0,
	}
	if not invoice_name:
		return empty

	payment_entry_names = _find_submitted_payment_entries(invoice_name)
	if not payment_entry_names:
		# Nothing was settled through a Payment Entry, so the amendment cancels no
		# payment and there is none to carry across. Two queries, on a single-invoice
		# detail view rather than per Kanban card.
		return empty

	rows = (
		frappe.get_all(
			"Payment Entry",
			filters={"name": ["in", payment_entry_names], "docstatus": 1},
			limit_page_length=0,
			fields=[
				"name",
				"payment_type",
				"paid_amount",
				"unallocated_amount",
				"clearance_date",
				"paid_to",
				"paid_from",
				"mode_of_payment",
				"party",
				"party_type",
				"company",
				"reference_no",
				"reference_date",
				"posting_date",
			],
		)
		or []
	)
	# `limit_page_length=0` (unbounded) is load-bearing, not tidiness. This set is
	# read to prove a NEGATIVE — "no allocation points anywhere but this invoice" —
	# and a capped page proves nothing: a gateway payout allocated across 61+
	# invoices would have its foreign rows fall outside the page, the shared-payment
	# refusal would pass, and cancelling that entry would strip the payment from
	# every other invoice on the payout. A bounded query cannot answer this question.
	allocations = (
		frappe.get_all(
			"Payment Entry Reference",
			filters={"parent": ["in", payment_entry_names], "parenttype": "Payment Entry"},
			fields=["parent", "reference_doctype", "reference_name", "allocated_amount"],
			limit_page_length=0,
		)
		or []
	)

	# Only a row that NAMES a different reference counts as foreign. A row with no
	# reference recorded says nothing about sharing, and refusing on it would be the
	# inference-from-an-absent-field that made an amendment impossible whenever
	# `outstanding_amount` was unpopulated. Money allocated to nothing is caught by
	# the unallocated check below.
	def _is_foreign_allocation(row: dict[str, Any]) -> bool:
		reference_name = str(row.get("reference_name") or "").strip()
		reference_doctype = str(row.get("reference_doctype") or "").strip()
		if reference_name and reference_name != invoice_name:
			return True
		return bool(reference_doctype) and reference_doctype != "Sales Invoice"

	# Defined by the SAME predicate, so the two rules cannot disagree about a blank
	# row: whatever is not foreign is this invoice's. Summing only rows that
	# explicitly name this invoice would leave a reference-less row counted by
	# neither, and the deductions check below would then read the gap as a fee.
	allocated_total = sum(
		flt(row.get("allocated_amount")) for row in allocations if not _is_foreign_allocation(row)
	)

	paid = dict(
		empty,
		has_payment=True,
		payment_entries=sorted(payment_entry_names),
		payment_entry_rows=rows,
		allocated_total=allocated_total,
	)

	def _refuse(code: str, reason: str) -> dict[str, Any]:
		return dict(paid, can_migrate=False, block_code=code, block_reason=reason)

	# A Payment Entry that also settles another invoice cannot be reproduced by
	# cancelling and re-issuing it — the other invoice would lose its payment too.
	if any(_is_foreign_allocation(row) for row in allocations):
		return _refuse(
			"paid_amendment_non_simple_payment",
			_(
				"The payment for this order also settles another invoice, "
				"so it cannot be edited from this workflow."
			),
		)

	if any(str(row.get("clearance_date") or "").strip() for row in rows):
		return _refuse(
			"paid_amendment_reconciled_payment",
			_(
				"The payment for this order is already bank-reconciled, "
				"so it cannot be edited from this workflow."
			),
		)

	if any(flt(row.get("unallocated_amount")) > _PAYMENT_TOLERANCE for row in rows):
		return _refuse(
			"paid_amendment_unallocated_payment",
			_(
				"The payment for this order has an unallocated balance, "
				"so it cannot be edited from this workflow."
			),
		)

	# A refund or an outgoing entry cannot be reproduced by re-issuing a receipt.
	# `_find_submitted_payment_entries` filters only on the reference and docstatus,
	# so a "Pay" entry against this invoice reaches here; `_rebook_amendment_payment`
	# would re-stamp it "Receive". Compare the file's own convention in
	# `_resolve_amendment_employee_payment`, which filters payment_type and party.
	if any(
		str(row.get("payment_type") or "").strip() != "Receive"
		or str(row.get("party_type") or "Customer").strip() != "Customer"
		for row in rows
	):
		return _refuse(
			"paid_amendment_non_receipt_payment",
			_(
				"This order has a refund or non-customer payment attached, "
				"so it cannot be edited from this workflow."
			),
		)

	# Money that left the entry as a DEDUCTION (a gateway fee booked on the Payment
	# Entry itself) is invisible to the unallocated check: paid 1000, fee 30,
	# allocated 970, unallocated 0 passes every guard above. Re-issuing 1000 with no
	# deduction row would turn a 30 expense into a 30 customer credit. The shapes are
	# equal only when nothing was skimmed off in between.
	total_paid = sum(flt(row.get("paid_amount")) for row in rows)
	if abs(total_paid - allocated_total) > _PAYMENT_TOLERANCE:
		return _refuse(
			"paid_amendment_payment_has_deductions",
			_(
				"The payment on this order carries a fee or deduction, "
				"so it cannot be edited from this workflow."
			),
		)

	# A Payment Entry that sits in an already-CLOSED shift's till cannot be
	# cancelled here. `_get_shift_account_movements` buckets a shift by ONE
	# account — its cash-in-hand child — so cancelling a voucher inside a closed
	# window retroactively removes its rows from that shift, and the Cash
	# Over/Short journal posted at close stops matching the ledger it was
	# computed from. `get_invoice_cancellation_eligibility` refuses exactly this.
	#
	# Scoped to the TILL, not to the clock. `find_closed_shift_covering` matches on
	# the time window alone, for any branch — but a gateway payment
	# (`kashier - J`) or a bank receipt appears in no shift's reconciliation, so
	# cancelling it disturbs nothing. Refusing on the window alone would make
	# almost every prepaid web order permanently uneditable the moment any branch
	# closed a till over the same minutes: measured on staging, 109 of 120 paid
	# invoices. That is the feature this topic exists to deliver, blocked by its
	# own guard.
	#
	# Fails OPEN on a lookup error, like the caller that wraps this: an unavailable
	# shift table must not make every paid order uneditable.
	try:
		company = str(inv.get("company") or "").strip()
		for row in rows:
			paid_to = str(row.get("paid_to") or "").strip()
			if not paid_to:
				continue
			closed = _find_closed_shift_holding_till(
				frappe.db.get_value("Payment Entry", row.get("name"), "creation"),
				paid_to,
				company or str(row.get("company") or ""),
			)
			if closed:
				return _refuse(
					"paid_amendment_closed_shift",
					_(
						"The payment for this order was booked in shift {0}, which is "
						"already closed. Use the return workflow instead."
					).format(closed.get("name")),
				)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"Amendment closed-shift check failed for {invoice_name}",
		)
	# Deliberately NOT refused: a payment that covers only part of the invoice.
	# A partial payment is the case that loses money most quietly today — the
	# cancel loop destroys it and nothing re-books it — and re-issuing it is
	# unambiguous, because :func:`_rebook_amendment_payment` allocates only what
	# the replacement actually owes. Refusing here would preserve the bug.
	return paid


def _capture_payment_entry_shape(payment_entry: Any) -> dict[str, Any]:
	"""Record what a Payment Entry IS, so an equivalent can be re-issued later.

	Taken from the loaded document a line before ``.cancel()`` runs, rather than
	from a fresh query: the document is in hand, it is authoritative, and the job
	has already paid for the lookup that produced it.
	"""

	def _field(name: str) -> Any:
		getter = getattr(payment_entry, "get", None)
		if callable(getter):
			try:
				value = getter(name)
				if value is not None:
					return value
			except Exception:
				pass
		return getattr(payment_entry, name, None)

	return {
		"name": getattr(payment_entry, "name", None),
		"payment_type": _field("payment_type") or "Receive",
		"paid_amount": flt(_field("paid_amount")),
		"paid_to": _field("paid_to"),
		"paid_from": _field("paid_from"),
		"mode_of_payment": _field("mode_of_payment"),
		"party": _field("party"),
		"party_type": _field("party_type"),
		"company": _field("company"),
		"reference_no": _field("reference_no"),
	}


def _rebook_amendment_payment(
	*,
	replacement_invoice_name: str,
	source_payment_rows: list[dict[str, Any]],
	logger: Any,
) -> dict[str, Any]:
	"""Re-issue the source invoice's settled payment against its replacement.

	Rebuilt from the **cancelled entries' own shape** — same ``paid_to``, same mode
	of payment, same party — rather than from a payment-method-to-account map. The
	account that actually received the money is the only correct destination, and
	re-deriving it would silently move a Kashier settlement into a till the moment
	a mapping changed.

	Allocation is capped at what the replacement actually owes:

	* replacement costs **more** — the paid amount is allocated in full and the
	  invoice keeps a real balance the customer still owes;
	* replacement costs **less** — the difference stays on the Payment Entry as
	  ``unallocated_amount``, i.e. a credit the customer is owed. Money is never
	  created or destroyed to make the books look settled.
	"""
	# Four scalar fields, so `db.get_value` rather than `get_doc`: loading the
	# document would pull every item and tax row to read an outstanding balance.
	replacement = (
		frappe.db.get_value(
			"Sales Invoice",
			replacement_invoice_name,
			["outstanding_amount", "posting_date", "company", "customer"],
			as_dict=True,
		)
		or {}
	)
	if not replacement:
		# Split from the "already settled" branch below deliberately. Collapsing a
		# row that is NOT THERE into outstanding=0 would report the Employee
		# counter-paid success signal for an invoice that could not be read, and the
		# caller's only safety net keys off that same value — so it could not fire.
		frappe.throw(
			_("Replacement invoice {0} could not be read to carry its payment over.").format(
				replacement_invoice_name
			)
		)

	outstanding = flt(replacement.get("outstanding_amount"))
	if outstanding <= _PAYMENT_TOLERANCE:
		# Already settled by invoice creation — an Employee counter-paid order
		# books its own till receipt on the is_employee_cash path. Booking nothing
		# here is the correct outcome, not a failure; `outstanding_before` is
		# returned so the caller can tell the two apart.
		return {
			"payment_entries": [],
			"allocated": 0.0,
			"unallocated": 0.0,
			"outstanding_before": outstanding,
		}

	created: list[str] = []
	allocated_total = 0.0
	unallocated_total = 0.0
	remaining = outstanding

	for row in source_payment_rows:
		paid_amount = flt(row.get("paid_amount"))
		if paid_amount <= _PAYMENT_TOLERANCE:
			continue
		allocate = min(paid_amount, remaining) if remaining > _PAYMENT_TOLERANCE else 0.0

		pe = frappe.new_doc("Payment Entry")
		pe.payment_type = row.get("payment_type") or "Receive"
		pe.company = row.get("company") or replacement.get("company")
		pe.party_type = row.get("party_type") or "Customer"
		pe.party = row.get("party") or replacement.get("customer")
		pe.paid_from = row.get("paid_from")
		pe.paid_to = row.get("paid_to")
		pe.paid_amount = paid_amount
		pe.received_amount = paid_amount
		pe.posting_date = replacement.get("posting_date")
		pe.reference_date = replacement.get("posting_date")
		if row.get("mode_of_payment"):
			pe.mode_of_payment = row.get("mode_of_payment")
		# Keep the gateway's own reference discoverable: the Woo lane writes
		# "WOO-<invoice>", so re-point it at the replacement rather than leaving
		# a reference that names a cancelled document.
		source_reference = str(row.get("reference_no") or "").strip()
		pe.reference_no = (
			f"WOO-{replacement_invoice_name}"
			if source_reference.startswith("WOO-")
			else (source_reference or f"AMEND-{replacement_invoice_name}")
		)
		if allocate > _PAYMENT_TOLERANCE:
			pe.append(
				"references",
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": replacement_invoice_name,
					"allocated_amount": allocate,
				},
			)
		pe.flags.ignore_permissions = True
		pe.insert(ignore_permissions=True)
		pe.submit()

		created.append(pe.name)
		allocated_total += allocate
		unallocated_total += paid_amount - allocate
		remaining = max(0.0, remaining - allocate)

	logger.info(
		{
			"event": "invoice_amendment_payment_rebooked",
			"replacement_invoice": replacement_invoice_name,
			"payment_entries": created,
			"allocated": allocated_total,
			"unallocated": unallocated_total,
		}
	)
	return {
		"payment_entries": created,
		"allocated": allocated_total,
		"unallocated": unallocated_total,
		"outstanding_before": outstanding,
	}


def _find_courier_transactions(invoice_name: str) -> list[str]:
	"""Return courier transactions already linked to the Sales Invoice."""
	try:
		rows = (
			frappe.get_all(
				"Courier Transaction",
				filters={"reference_invoice": invoice_name},
				pluck="name",
				limit_page_length=20,
			)
			or []
		)
	except Exception:
		rows = []
	return sorted({row for row in rows if row})


def _find_sales_partner_transactions(invoice_name: str, *, settled_only: bool = False) -> list[str]:
	"""Return Sales Partner Transaction rows already linked to the Sales Invoice.

	``settled_only`` narrows to rows whose fee has actually been posted. An
	Unsettled row is a pending charge, not a settlement artifact.
	"""
	filters: dict[str, Any] = {"reference_invoice": invoice_name}
	if settled_only:
		filters["status"] = "Settled"
	try:
		rows = (
			frappe.get_all(
				"Sales Partner Transactions",
				filters=filters,
				pluck="name",
				limit_page_length=20,
			)
			or []
		)
	except Exception:
		rows = []
	return sorted({row for row in rows if row})


def _find_active_custom_shipping_requests(invoice_name: str) -> list[str]:
	"""Return active (not cancelled) Custom Shipping Requests linked to the Sales Invoice."""
	try:
		rows = (
			frappe.get_all(
				"Custom Shipping Request",
				filters={"invoice": invoice_name, "docstatus": ["!=", 2]},
				pluck="name",
				limit_page_length=20,
			)
			or []
		)
	except Exception:
		rows = []
	return sorted({row for row in rows if row})


def _detach_custom_shipping_requests(invoice_name: str) -> list[dict[str, Any]]:
	"""Unlink the invoice's active shipping requests so the source can be cancelled.

	Two things refuse to cancel an invoice that a request still points at: the
	``before_cancel`` guard (``block_cancel_if_dispatched``), and Frappe's own
	back-link check, which refuses while any SUBMITTED document links to it. The
	latter cannot be waived on the invoice: it runs after ``on_cancel``, and
	ERPNext's ``on_cancel`` overwrites ``ignore_linked_doctypes`` wholesale.

	So the link is cleared for the short window between cancelling the source and
	creating the replacement, and :func:`_attach_custom_shipping_requests` points
	it at the replacement. Both run inside the amendment's savepoint: any failure
	in between rolls the link back to the source. The requests themselves are
	never cancelled — a cancel reads as "Rejected" to the approval-rate report
	and its ``on_cancel`` would revert the courier cost.
	"""
	names = _find_active_custom_shipping_requests(invoice_name)
	if not names:
		return []
	rows = (
		frappe.get_all(
			"Custom Shipping Request",
			filters={"name": ["in", names]},
			fields=["name", "docstatus", "status", "requested_amount", "approved_on", "creation"],
			order_by="creation asc",
			limit_page_length=0,
		)
		or []
	)
	for row in rows:
		# update_modified=True is load-bearing: `modified` is Frappe's only
		# stale-copy check. A manager's Approve/Reject that loaded the request
		# before this move must fail with a timestamp mismatch rather than save
		# its snapshot back — which would re-link the request to the cancelled
		# source and write the approved cost onto it.
		frappe.db.set_value("Custom Shipping Request", row.get("name"), "invoice", None, update_modified=True)
	return rows


def _resolve_carried_shipping_override(
	source_override: dict[str, Any], shipping_requests: list[dict[str, Any]]
) -> dict[str, Any]:
	"""The override state the replacement inherits.

	Derived from the carried REQUESTS, not from the source invoice's fields. The
	fields are only the last write, and one path leaves them lying: approve A
	(override 160), raise B, reject B as a draft — ``reject_custom_shipping``
	stamps override 0 / Rejected while A is still approved and the source still
	pays 160. Copying that would settle the replacement at the territory rate.

	* any approved request (docstatus 1) -> the most recently APPROVED one's
	  amount, as that was the last ``on_submit`` to write the invoice;
	* a draft still Pending -> status Pending, which keeps the OFD gate;
	* only rejected drafts -> the source's status, override 0 — but never
	  "Approved": with no approved request behind it, an Approved/0 would now
	  read as free delivery instead of the territory rate.
	"""

	def _approved_key(row: dict[str, Any]) -> str:
		return str(row.get("approved_on") or row.get("creation") or "")

	approved = sorted(
		(row for row in shipping_requests if int(row.get("docstatus") or 0) == 1),
		key=_approved_key,
	)
	pending = any(
		int(row.get("docstatus") or 0) == 0 and str(row.get("status") or "") == "Pending"
		for row in shipping_requests
	)
	override = flt(approved[-1].get("requested_amount")) if approved else 0.0
	if pending:
		status = "Pending"
	elif approved:
		status = "Approved"
	else:
		status = str(source_override.get("status") or "").strip() or "Rejected"
		if status == "Approved":
			status = "Rejected"
	return {"status": status, "override": override}


def _attach_custom_shipping_requests(
	*,
	source_invoice_name: str,
	replacement_invoice_name: str,
	shipping_requests: list[dict[str, Any]],
	source_override: dict[str, Any],
	logger: Any,
) -> dict[str, Any]:
	"""Point the detached shipping requests at the replacement and re-apply the override.

	Not best-effort: a replacement that silently dropped an approved courier cost
	would settle the rider at the territory rate. The caller runs this inside the
	amendment savepoint and lets it raise.

	* An **approved** override (``override > 0``, status not Rejected) sets the
	  replacement's ``custom_shipping_expense`` to it, exactly as the request's
	  ``on_submit`` did on the source. That includes a second request pending on
	  top of an earlier approval — the source then also carried the approved cost.
	* A **pending** first request copies the Pending status, which keeps the
	  replacement gated from Out for Delivery until a manager decides.
	* A request's ``original_amount`` is what a later rejection reverts to. It is
	  re-based on the replacement's territory rate only when the territory
	  changed; otherwise the approval record is left exactly as it was.
	"""
	if not shipping_requests:
		return {"shipping_requests": []}

	replacement = frappe.db.get_value(
		"Sales Invoice",
		replacement_invoice_name,
		["customer_name", "territory", "custom_shipping_expense"],
		as_dict=True,
	)
	if not replacement:
		frappe.throw(
			_("Replacement invoice {0} could not be read to carry its shipping request over.").format(
				replacement_invoice_name
			)
		)

	territory_changed = str(replacement.get("territory") or "") != str(source_override.get("territory") or "")
	replacement_territory_rate = flt(replacement.get("custom_shipping_expense"))
	names: list[str] = []
	for row in shipping_requests:
		updates: dict[str, Any] = {
			"invoice": replacement_invoice_name,
			"customer_name": replacement.get("customer_name"),
			"territory": replacement.get("territory"),
		}
		if territory_changed and replacement_territory_rate > _PAYMENT_TOLERANCE:
			updates["original_amount"] = replacement_territory_rate
		# update_modified=True: see _detach_custom_shipping_requests.
		frappe.db.set_value("Custom Shipping Request", row.get("name"), updates, update_modified=True)
		names.append(str(row.get("name")))

	carried = _resolve_carried_shipping_override(source_override, shipping_requests)
	invoice_updates: dict[str, Any] = {
		"custom_shipping_override": carried["override"],
		"custom_shipping_override_status": carried["status"],
	}
	# An approved 0 (free delivery) must still overwrite the territory rate.
	if carried["status"] == "Approved" or (
		carried["override"] > _PAYMENT_TOLERANCE and carried["status"] != "Rejected"
	):
		invoice_updates["custom_shipping_expense"] = carried["override"]
	frappe.db.set_value("Sales Invoice", replacement_invoice_name, invoice_updates, update_modified=False)

	logger.info(
		{
			"event": "invoice_amendment_shipping_request_carried",
			"source_invoice": source_invoice_name,
			"replacement_invoice": replacement_invoice_name,
			"shipping_requests": names,
			"override_status": carried["status"],
			"override": carried["override"],
		}
	)
	# Cosmetic, so it must never be able to undo the carry-over it describes.
	try:
		for name in names:
			frappe.get_doc("Custom Shipping Request", name).add_comment(
				"Comment",
				f"Moved from {source_invoice_name} to {replacement_invoice_name} by invoice amendment.",
			)
	except Exception as comment_error:
		logger.warning(
			{
				"event": "invoice_amendment_shipping_comment_failed",
				"replacement_invoice": replacement_invoice_name,
				"error": str(comment_error),
			}
		)
	return {
		"shipping_requests": names,
		"override_status": carried["status"],
		"override": carried["override"],
	}


def _mentions_invoice(text: str | None, invoice_name: str) -> bool:
	"""True when *text* references *invoice_name* as a whole token.

	A plain ``LIKE %name%`` cannot distinguish an invoice from its own
	amendments: ``ACC-SINV-2026-00001`` is a substring of
	``ACC-SINV-2026-00001-1``, so the amendment's settlement Journal Entry used
	to block cancellation of the *original*. Requiring the match to end at a
	non-identifier character keeps every genuine reference while dropping that
	whole class of false positives.

	Deliberately permissive on recall: this feeds a safety blocker, so missing a
	real reference (under-blocking) is far worse than an extra hit.
	"""
	if not text or not invoice_name:
		return False
	pattern = re.escape(invoice_name) + r"(?![0-9A-Za-z\-_])"
	return re.search(pattern, str(text)) is not None


def _find_submitted_journal_entries(invoice_name: str) -> list[str]:
	"""Return submitted Journal Entries that already settled against the invoice."""
	journal_entry_names = set()

	# `title` and `user_remark` are matched broadly in SQL, then narrowed in
	# Python by `_mentions_invoice`. `title` is kept even though ERPNext v16
	# overwrites it on validate — historical (pre-v16) entries can still carry a
	# meaningful title, and dropping the source could only ever under-block.
	for fieldname in ("title", "user_remark"):
		try:
			rows = (
				frappe.get_all(
					"Journal Entry",
					filters={"docstatus": 1, fieldname: ["like", f"%{invoice_name}%"]},
					fields=["name", fieldname],
					limit_page_length=50,
				)
				or []
			)
			journal_entry_names.update(
				row.get("name")
				for row in rows
				if row.get("name") and _mentions_invoice(row.get(fieldname), invoice_name)
			)
		except Exception:
			pass

	try:
		ref_rows = (
			frappe.get_all(
				"Journal Entry Account",
				filters={
					"reference_type": "Sales Invoice",
					"reference_name": invoice_name,
					"parenttype": "Journal Entry",
				},
				pluck="parent",
				limit_page_length=20,
			)
			or []
		)
		ref_names = sorted({row for row in ref_rows if row})
		if ref_names:
			submitted = (
				frappe.get_all(
					"Journal Entry",
					filters={"name": ["in", ref_names], "docstatus": 1},
					pluck="name",
					limit_page_length=20,
				)
				or []
			)
			journal_entry_names.update(row for row in submitted if row)
	except Exception:
		pass

	return sorted(journal_entry_names)


def _get_active_delivery_trip_name(inv: Any) -> str | None:
	"""Return the linked delivery trip when it is still operationally active."""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()
	trip_name = str(getattr(inv, "custom_delivery_trip", "") or inv.get("custom_delivery_trip") or "").strip()
	if not trip_name and invoice_name:
		try:
			linked_trips = (
				frappe.get_all(
					"Delivery Trip Invoice",
					filters={"invoice": invoice_name},
					pluck="parent",
					limit_page_length=5,
				)
				or []
			)
			trip_name = next((row for row in linked_trips if row), "")
		except Exception:
			trip_name = ""
	if not trip_name:
		return None

	try:
		trip_status = str(frappe.db.get_value("Delivery Trip", trip_name, "status") or "").strip()
	except Exception:
		return trip_name

	if not trip_status or trip_status != "Completed":
		return trip_name
	return None


def _is_predispatch_delivery_trip(trip_name: str) -> bool:
	"""True while the trip is still ``Created``, i.e. no courier has left with it."""
	try:
		status = str(frappe.db.get_value("Delivery Trip", trip_name, "status") or "").strip()
	except Exception:
		return False
	return status == "Created"


def _detach_delivery_trip(invoice_name: str, source_invoice: Any) -> dict[str, Any] | None:
	"""Take the source invoice off its not-yet-dispatched Delivery Trip.

	``before_cancel`` (``block_cancel_if_dispatched``) refuses an invoice that is
	linked to an active trip, and it reads BOTH links: ``custom_delivery_trip`` on
	the invoice and the ``Delivery Trip Invoice`` child row. So both go, and the
	in-memory document is cleared too: ``cancel()`` writes the loaded values back.

	Returns what :func:`_attach_delivery_trip` needs, or ``None`` when the invoice
	is on no active trip. A trip that is no longer ``Created`` raises: that is a
	dispatched order, and the amendment must not touch it. Runs inside the
	amendment's savepoint, so any later failure restores the links.
	"""
	trip_name = _get_active_delivery_trip_name(source_invoice)
	if not trip_name:
		return None
	if not _is_predispatch_delivery_trip(trip_name):
		frappe.throw(
			_("Delivery trip {0} has already left, so {1} can no longer be amended.").format(
				trip_name, invoice_name
			)
		)

	rows = (
		frappe.get_all(
			"Delivery Trip Invoice",
			filters={"parent": trip_name, "invoice": invoice_name},
			fields=["name", "idx", "shipping_expense"],
			limit_page_length=0,
		)
		or []
	)
	if rows:
		frappe.db.delete("Delivery Trip Invoice", {"name": ["in", [row.get("name") for row in rows]]})
	frappe.db.set_value("Sales Invoice", invoice_name, "custom_delivery_trip", None, update_modified=False)
	source_invoice.custom_delivery_trip = None

	def _field(name: str) -> Any:
		return source_invoice.get(name) or frappe.db.get_value("Sales Invoice", invoice_name, name)

	first = rows[0] if rows else {}
	return {
		"trip": trip_name,
		"idx": int(first.get("idx") or 0) or None,
		"shipping_expense": flt(first.get("shipping_expense")),
		"courier_party_type": _field("custom_courier_party_type"),
		"courier_party": _field("custom_courier_party"),
		"delivery_partner": _field("custom_delivery_partner"),
	}


def _attach_delivery_trip(
	*,
	replacement_invoice_name: str,
	trip_carry: dict[str, Any],
	logger: Any,
) -> dict[str, Any]:
	"""Put the replacement on the trip the source was taken off.

	Not best-effort: the order would otherwise vanish from the courier's run. The
	trip is re-read and must still be ``Created``; if it left in the meantime this
	raises and the savepoint restores the source on the trip. Totals are recomputed
	by the trip's own ``validate``. Courier fields are stamped on the replacement
	through the same helper ``create_delivery_trip`` uses.
	"""
	from jarz_pos.services.delivery_handling import update_submitted_sales_invoice_fields

	trip_name = trip_carry["trip"]
	trip = frappe.get_doc("Delivery Trip", trip_name)
	if str(trip.get("status") or "").strip() != "Created":
		frappe.throw(
			_("Delivery trip {0} left while the order was being edited, so nothing was changed.").format(
				trip_name
			)
		)

	replacement = frappe.get_doc("Sales Invoice", replacement_invoice_name)
	shipping_expense = flt(replacement.get("custom_shipping_expense")) or flt(trip_carry.get("shipping_expense"))
	trip.append(
		"invoices",
		{
			"invoice": replacement_invoice_name,
			"customer_name": replacement.get("customer_name"),
			"territory": replacement.get("territory") or "",
			"sub_territory": replacement.get("custom_sub_territory") or "",
			"grand_total": flt(replacement.get("grand_total")),
			"shipping_expense": shipping_expense,
			"invoice_status": replacement.get("custom_sales_invoice_state")
			or replacement.get("sales_invoice_state")
			or "In Progress",
		},
	)
	# Keep the replacement where the source stood in the run.
	idx = trip_carry.get("idx")
	rows = list(trip.get("invoices") or [])
	if idx and 0 < int(idx) < len(rows):
		moved = rows.pop()
		rows.insert(int(idx) - 1, moved)
		for position, row in enumerate(rows, start=1):
			row.idx = position
		trip.set("invoices", rows)
	trip.flags.ignore_permissions = True
	trip.save()

	update_submitted_sales_invoice_fields(
		replacement,
		{
			"custom_delivery_trip": trip_name,
			"custom_courier_party_type": trip_carry.get("courier_party_type"),
			"custom_courier_party": trip_carry.get("courier_party"),
			"custom_delivery_partner": trip_carry.get("delivery_partner") or None,
		},
	)
	return {"trip": trip_name}


def _detach_unsettled_partner_transactions(invoice_name: str) -> list[dict[str, Any]]:
	"""Unlink the source's pending sales-partner fee rows so the cancel keeps them.

	``release_unsettled_partner_transactions`` (``on_cancel``) deletes every
	Unsettled row that still references the cancelled invoice. Clearing the
	reference first keeps the row, and :func:`_attach_unsettled_partner_transactions`
	re-points it. Only Unsettled rows: a settled one has a fee journal behind it and
	is a hard blocker. Inside the amendment's savepoint, like the trip detach.
	"""
	rows = (
		frappe.get_all(
			"Sales Partner Transactions",
			filters={"reference_invoice": invoice_name, "status": "Unsettled"},
			fields=["name", "sales_partner", "payment_mode"],
			order_by="creation asc",
			limit_page_length=0,
		)
		or []
	)
	for row in rows:
		frappe.db.set_value(
			"Sales Partner Transactions", row.get("name"), "reference_invoice", None, update_modified=False
		)
	return list(rows)


def _attach_unsettled_partner_transactions(
	*,
	source_invoice_name: str,
	replacement_invoice_name: str,
	partner_rows: list[dict[str, Any]],
	logger: Any,
) -> dict[str, Any]:
	"""Leave exactly ONE Unsettled partner row on the replacement, priced for it.

	The replacement is created WITHOUT ``payment_type`` when a row is carried (see
	the job), so invoice creation books no partner Payment Entry and no row of its
	own; the Payment Entry comes from the amendment's payment re-book. The carried
	row keeps its identity, date and mode, and gets the replacement's amount, fees
	(the same helper the original used) and idempotency token. Any other row
	already pointing at the replacement is deleted, so a double can never survive.
	"""
	if not partner_rows:
		return {"partner_transactions": []}

	from jarz_pos.services.delivery_handling import _compute_sales_partner_fees

	replacement = frappe.get_doc("Sales Invoice", replacement_invoice_name)
	sales_partner = replacement.get("sales_partner")
	keep = partner_rows[0]
	keep_name = str(keep.get("name"))

	for row in partner_rows[1:]:
		frappe.delete_doc("Sales Partner Transactions", row.get("name"), ignore_permissions=True, force=True)
	stray = (
		frappe.get_all(
			"Sales Partner Transactions",
			filters={"reference_invoice": replacement_invoice_name, "name": ["!=", keep_name]},
			pluck="name",
		)
		or []
	)
	for name in stray:
		frappe.delete_doc("Sales Partner Transactions", name, ignore_permissions=True, force=True)

	if not sales_partner:
		# The edit removed the partner: nothing to charge a commission on.
		frappe.delete_doc("Sales Partner Transactions", keep_name, ignore_permissions=True, force=True)
		return {"partner_transactions": []}

	is_online = str(keep.get("payment_mode") or "").strip().lower() == "online"
	fees = _compute_sales_partner_fees(replacement, sales_partner, online=is_online)
	frappe.db.set_value(
		"Sales Partner Transactions",
		keep_name,
		{
			"reference_invoice": replacement_invoice_name,
			"sales_partner": sales_partner,
			"amount": flt(replacement.get("grand_total")),
			"partner_fees": fees.get("total_fees"),
			"base_fee": fees.get("base_fees"),
			"vat_amount": fees.get("vat"),
			"idempotency_token": f"{replacement_invoice_name}::sales_partner_paid",
			"pos_profile": replacement.get("pos_profile"),
			"notes": (
				f"Carried from {source_invoice_name} by amendment | "
				f"fees: base={fees.get('base_fees')} vat={fees.get('vat')} total={fees.get('total_fees')} | "
				f"rates: commission={fees.get('commission_rate')}% online={fees.get('online_rate')}%"
			),
		},
	)
	return {"partner_transactions": [keep_name], "fees": fees}


def get_invoice_hard_mutation_blocker(
	inv: Any,
	*,
	ignore_unsettled_partner_transactions: bool = False,
	ignore_custom_shipping_requests: bool = False,
	ignore_active_delivery_trip: bool = False,
) -> dict[str, Any] | None:
	"""Return the first downstream artifact that blocks cancel/amend mutations.

	``ignore_unsettled_partner_transactions`` is what cancellation passes: a
	paid-online sales-partner order carries a partner transaction from the moment
	it is created, and until the fee is settled that row is a pending charge with
	no ledger behind it. Amendment passes it too: the job re-points the row at the
	replacement (see :func:`_detach_unsettled_partner_transactions`). A SETTLED row
	has a fee journal behind it and keeps blocking both.

	``ignore_active_delivery_trip`` is amendment-only as well. A trip that is still
	``Created`` (nobody has left the branch) is only a grouping: it has no ledger,
	and the job moves the invoice's row onto the replacement (see
	:func:`_detach_delivery_trip`). A trip that is Out for Delivery still blocks.

	``ignore_custom_shipping_requests`` is what amendment passes, and only
	amendment: the job moves every active request onto the replacement (see
	:func:`_detach_custom_shipping_requests`), so the request is carried rather
	than orphaned. Every other caller — the ``before_cancel`` guard included —
	keeps refusing, because a plain cancel has nowhere to move it to.
	"""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()
	if not invoice_name:
		return None

	delivery_notes = _find_submitted_delivery_notes(invoice_name)
	if delivery_notes:
		return {
			"mutation_block_code": "delivery_note_exists",
			"mutation_block_reason": _(
				"This invoice already has a submitted Delivery Note and must use a corrective workflow."
			),
			"delivery_notes": delivery_notes,
		}

	active_trip = _get_active_delivery_trip_name(inv)
	if active_trip and ignore_active_delivery_trip and _is_predispatch_delivery_trip(active_trip):
		active_trip = None
	if active_trip:
		return {
			"mutation_block_code": "delivery_trip_exists",
			"mutation_block_reason": _(
				"This invoice is already linked to an active delivery trip and cannot be changed from this workflow."
			),
			"delivery_trip": active_trip,
		}

	courier_transactions = _find_courier_transactions(invoice_name)
	if courier_transactions:
		return {
			"mutation_block_code": "courier_transaction_exists",
			"mutation_block_reason": _(
				"This invoice already has courier settlement artifacts and cannot be changed from this workflow."
			),
			"courier_transactions": courier_transactions,
		}

	sales_partner_transactions = _find_sales_partner_transactions(
		invoice_name, settled_only=ignore_unsettled_partner_transactions
	)
	if sales_partner_transactions:
		return {
			"mutation_block_code": "sales_partner_transaction_exists",
			"mutation_block_reason": _(
				"This invoice already has sales partner settlement artifacts and cannot be changed from this workflow."
			),
			"sales_partner_transactions": sales_partner_transactions,
		}

	journal_entries = _find_submitted_journal_entries(invoice_name)
	if journal_entries:
		return {
			"mutation_block_code": "journal_entry_exists",
			"mutation_block_reason": _(
				"This invoice already has settlement journal entries and cannot be changed from this workflow."
			),
			"journal_entries": journal_entries,
		}

	custom_shipping_requests = (
		[] if ignore_custom_shipping_requests else _find_active_custom_shipping_requests(invoice_name)
	)
	if custom_shipping_requests:
		return {
			"mutation_block_code": "custom_shipping_request_exists",
			"mutation_block_reason": _(
				"This invoice is linked to an active shipping request and cannot be changed from this workflow."
			),
			"custom_shipping_requests": custom_shipping_requests,
		}

	return None


def get_invoice_amendment_eligibility(inv: Any) -> dict[str, Any]:
	"""Return whether a submitted POS invoice can start the ERP-first amendment flow."""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()
	current_state = str(inv.get("custom_sales_invoice_state") or inv.get("sales_invoice_state") or "").strip()
	normalized_state = _normalize_prep_state(current_state)

	def _blocked(code: str, reason: str, **extra: Any) -> dict[str, Any]:
		payload: dict[str, Any] = {
			"can_amend": False,
			"amendment_block_code": code,
			"amendment_block_reason": reason,
		}
		payload.update(extra)
		return payload

	if not invoice_name:
		return _blocked("invoice_missing", _("Invoice was not found."))

	if int(inv.get("docstatus") or 0) != 1:
		return _blocked("invoice_not_submitted", _("Only submitted invoices can be amended."))

	if int(inv.get("is_return") or 0):
		return _blocked("return_invoice", _("Return invoices cannot be amended from this workflow."))

	if normalized_state not in _ALLOWED_AMENDMENT_STATES:
		return _blocked(
			"state_not_supported",
			_(
				"This invoice can only be amended before dispatch while it is still in an operational prep state."
			),
		)

	# A custom shipping request is carried onto the replacement by the job, not a
	# reason to refuse: an approved courier cost (order 17575: 65 -> 160 for a
	# 31 kg order) made a Received, unpaid order permanently uneditable.
	# An unsettled sales-partner row and a not-yet-dispatched delivery trip are
	# carried onto the replacement the same way (owner request, 2026-12-05: swap a
	# flavour right before Out for Delivery). Settled partner rows, Courier
	# Transactions, Delivery Notes, settlement journals and a trip that has left
	# still refuse.
	mutation_blocker = get_invoice_hard_mutation_blocker(
		inv,
		ignore_custom_shipping_requests=True,
		ignore_unsettled_partner_transactions=True,
		ignore_active_delivery_trip=True,
	)
	if mutation_blocker:
		return _blocked(
			mutation_blocker.get("mutation_block_code") or "mutation_blocked",
			mutation_blocker.get("mutation_block_reason")
			or _("This invoice cannot be changed from this workflow."),
			**{
				key: value
				for key, value in mutation_blocker.items()
				if key not in {"mutation_block_code", "mutation_block_reason"}
			},
		)

	# A prepaid order is amendable only when its payment can be carried across.
	# Answered here as well as in the job so the client can grey the button out
	# with a reason instead of letting the operator press it and un-pay the order.
	# Fails OPEN: a lookup error must not make every card unamendable, and the
	# job re-runs the same check authoritatively before it cancels anything.
	try:
		payment_migration = evaluate_amendment_payment_migration(inv)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"Amendment payment-migration check failed for {invoice_name}",
		)
		payment_migration = None
	if payment_migration and not payment_migration.get("can_migrate"):
		return _blocked(
			payment_migration.get("block_code") or "paid_amendment_blocked",
			payment_migration.get("block_reason")
			or _("This paid order cannot be edited from this workflow."),
			payment_entries=payment_migration.get("payment_entries") or [],
		)

	# Tells the POS the order is already paid, by what and how much, so it can skip
	# its payment-method dialog when the edited cart costs no more than that. A
	# dearer cart leaves a balance, and the cashier chooses how it is collected.
	# Advisory: the job applies the same rule to the replacement it creates.
	try:
		locked_payment_method = _prepaid_amendment_payment_method(
			inv, has_payment=bool(payment_migration and payment_migration.get("has_payment"))
		)
	except Exception:
		locked_payment_method = None

	return {
		"can_amend": True,
		"amendment_block_code": None,
		"amendment_block_reason": None,
		"amendment_payment_method": locked_payment_method,
		"amendment_paid_amount": (
			flt((payment_migration or {}).get("allocated_total")) if locked_payment_method else None
		),
	}


#: Operational states that still allow an outright cancellation.
_DISPATCHED_STATES = {"out_for_delivery", "delivered", "completed", "cancelled"}


def get_invoice_cancellation_eligibility(inv: Any) -> dict[str, Any]:
	"""Return whether a submitted invoice can still be cancelled outright.

	Mirrors the guards inside ``jarz_pos.api.kanban.cancel_invoice`` so the
	client can explain *why* the action is unavailable instead of letting the
	user press it and receive a raw server error. Kept next to
	:func:`get_invoice_amendment_eligibility` because both are merged into the
	same card payload.

	A blocked cancel is not a dead end: everything except ``return_invoice``
	and ``invoice_not_submitted`` is a candidate for the return workflow, which
	is what ``suggest_return`` tells the client.
	"""
	invoice_name = str(getattr(inv, "name", None) or inv.get("name") or "").strip()

	def _blocked(code: str, reason: str, *, suggest_return: bool = False, **extra: Any) -> dict[str, Any]:
		payload: dict[str, Any] = {
			"can_cancel": False,
			"cancellation_block_code": code,
			"cancellation_block_reason": reason,
			"cancellation_suggests_return": suggest_return,
		}
		payload.update(extra)
		return payload

	if not invoice_name:
		return _blocked("invoice_missing", _("Invoice was not found."))

	if int(inv.get("docstatus") or 0) != 1:
		return _blocked("invoice_not_submitted", _("Only submitted invoices can be cancelled."))

	if int(inv.get("is_return") or 0):
		return _blocked("return_invoice", _("Return invoices cannot be cancelled."))

	current_state = (
		str(
			inv.get("custom_sales_invoice_state")
			or inv.get("sales_invoice_state")
			or inv.get("custom_state")
			or inv.get("state")
			or ""
		)
		.strip()
		.lower()
		.replace(" ", "_")
		.replace("-", "_")
	)
	if current_state in _DISPATCHED_STATES:
		return _blocked(
			"already_dispatched",
			_("This order was already dispatched. Use the return workflow instead."),
			suggest_return=True,
		)

	# Shipping requests are released by cancel_invoice itself (Woo 21977, 2026-12-05).
	mutation_blocker = get_invoice_hard_mutation_blocker(
		inv, ignore_unsettled_partner_transactions=True, ignore_custom_shipping_requests=True
	)
	if mutation_blocker:
		return _blocked(
			mutation_blocker.get("mutation_block_code") or "mutation_blocked",
			mutation_blocker.get("mutation_block_reason")
			or _("This invoice cannot be changed from this workflow."),
			suggest_return=True,
			**{
				key: value
				for key, value in mutation_blocker.items()
				if key not in {"mutation_block_code", "mutation_block_reason"}
			},
		)

	outstanding = flt(inv.get("outstanding_amount"))
	grand_total = flt(inv.get("grand_total"))
	tolerance = 0.50
	if not (outstanding >= (grand_total - tolerance) or outstanding <= tolerance):
		return _blocked(
			"partial_payment",
			_("This invoice has a partial payment; settle or refund it before cancelling."),
			suggest_return=True,
		)

	# A paid invoice cancels its Payment Entries, so the shift rules apply.
	if outstanding <= tolerance and grand_total > tolerance:
		try:
			from jarz_pos.utils.access_control import (
				find_closed_shift_for_voucher,
				get_invoice_branch,
				get_open_shift_for_profile,
				user_requires_pos_shift,
			)

			# Same rule as the authoritative guard in cancel_invoice: only a payment
			# that sits in a closed shift's own till blocks (not a gateway receipt,
			# not another branch's shift that closed over the same minutes).
			for pe_name in _find_submitted_payment_entries(invoice_name):
				closed = find_closed_shift_for_voucher("Payment Entry", pe_name)
				if closed:
					return _blocked(
						"closed_shift",
						_(
							"The payment for this order was booked in shift {0}, "
							"which is already closed. Use the return workflow instead."
						).format(closed.get("name")),
						suggest_return=True,
						closed_shift=closed.get("name"),
					)

			if user_requires_pos_shift() and not get_open_shift_for_profile(get_invoice_branch(inv)):
				return _blocked(
					"shift_required",
					_("Start a shift on this branch before cancelling a paid order."),
				)
		except Exception:
			# Advisory only — the authoritative guard runs inside cancel_invoice.
			pass

	return {
		"can_cancel": True,
		"cancellation_block_code": None,
		"cancellation_block_reason": None,
		"cancellation_suggests_return": False,
	}


def _derive_required_delivery_datetime(inv: Any) -> str | None:
	"""Derive the delivery start datetime from the invoice's stored slot fields.

	``custom_delivery_time_from`` is a Time field, which Frappe hands back as a
	``datetime.timedelta``.  The midnight slot ("00:00 - 01:00") is
	``timedelta(0)`` — falsy — so an ``or ""`` read treated a real slot as absent
	and the amendment's replacement invoice lost its delivery date and time.
	Only ``None``/blank counts as missing; every present value is rendered as a
	zero-padded ``HH:MM:SS`` (``str(timedelta(0))`` is ``"0:00:00"``, and
	``"9:00"`` used to become the unpadded ``"9:00:00"``).
	"""
	raw_date = inv.get("custom_delivery_date")
	raw_time = inv.get("custom_delivery_time_from")
	if raw_date is None or raw_time is None:
		return None
	delivery_date = str(raw_date).strip()
	if not delivery_date:
		return None
	normalized_time = format_time_value(raw_time)
	if not normalized_time:
		return None
	return f"{delivery_date} {normalized_time}"


def _amendment_delivery_end(
	source_invoice: Any,
	required_delivery_datetime: str | None,
	delivery_end_datetime: str | None,
) -> str | None:
	"""Return the end to use for an amendment's delivery window.

	The source's end only belongs with the source's START. When the caller sends
	a new start but no end, pairing it with the old end would shrink or stretch
	the window (12:00-13:00 moved to an off-grid 12:30 became a 30-minute slot),
	so the end is left for slot normalisation to derive, as it always was.
	"""
	if delivery_end_datetime:
		return delivery_end_datetime
	if required_delivery_datetime:
		return None
	return _derive_delivery_end_datetime(source_invoice)


def _derive_delivery_end_datetime(inv: Any) -> str | None:
	"""Derive the delivery end datetime from the invoice's duration metadata."""
	start_text = _derive_required_delivery_datetime(inv)
	if not start_text:
		return None

	raw_duration = inv.get("custom_delivery_duration")
	if raw_duration in (None, ""):
		return None

	try:
		start_dt = frappe.utils.get_datetime(start_text)
		if isinstance(raw_duration, str) and ":" in raw_duration:
			parts = [int(part or 0) for part in raw_duration.split(":")]
			while len(parts) < 3:
				parts.append(0)
			duration_seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
		else:
			duration_seconds = int(float(raw_duration or 0))
		# A zero duration legitimately means "no duration recorded".
		if duration_seconds <= 0:
			return None
		# Not ``add_to_date(..., as_string=True)``: handed a datetime object and
		# no ``hours``, it formats with DATE_FORMAT, so every end came back as a
		# bare "YYYY-MM-DD" (midnight, i.e. before the start) and the slot's
		# duration was silently discarded downstream.
		end_dt = start_dt + timedelta(seconds=duration_seconds)
		return end_dt.strftime("%Y-%m-%d %H:%M:%S")
	except Exception:
		return None


def _optional_flag(value: Any) -> bool | None:
	"""A request flag that may be absent: ``None``/blank → ``None``, else truthy."""
	if value is None:
		return None
	if isinstance(value, str) and not value.strip():
		return None
	return _is_truthy_flag(value)


def _amendment_delivery_slot_explicit(
	requested_flag: Any, effective_start: str | None, source_invoice: Any
) -> bool | None:
	"""``delivery_slot_explicit`` for the replacement invoice.

	Keeping the order's own start is always explicit; otherwise the client's
	flag is passed on as sent, including "not sent" for an older app.
	"""
	if _is_source_delivery_start(effective_start, source_invoice):
		return True
	return _optional_flag(requested_flag)


def _is_source_delivery_start(requested: str | None, source_invoice: Any) -> bool:
	"""Whether an amendment keeps the delivery start its order already has.

	That window was chosen when the order was placed, so it stays even if its
	slot is running by the time the order is amended - an address or income
	edit must not move an order that is on its way to the next slot.
	"""
	source_start = _derive_required_delivery_datetime(source_invoice)
	if not requested or not source_start:
		return False
	try:
		requested_dt = frappe.utils.get_datetime(requested)
		source_dt = frappe.utils.get_datetime(source_start)
	except Exception:
		return False
	return requested_dt.replace(second=0, microsecond=0) == source_dt.replace(second=0, microsecond=0)


@contextmanager
def _temporary_invoice_creation_form_context(
	*,
	required_delivery_datetime: str | None = None,
	delivery_end_datetime: str | None = None,
	delivery_slot_explicit: bool | None = None,
) -> Any:
	"""Temporarily seed form_dict so invoice creation keeps the chosen slot duration.

	``delivery_slot_explicit`` is written as given - ``True`` → 1, ``False`` → 0,
	``None`` → removed - rather than inherited from the request, so the job's own
	argument decides whether a slot running right now is kept (see
	``normalize_delivery_window``) even when the job does not run in-request.

	Only the thread-local ``frappe.local.form_dict`` is swapped. ``frappe.form_dict``
	is a module-level ``LocalProxy`` shared by every thread in the gunicorn worker;
	assigning to it (as this did from 2026-05-05) replaced the proxy process-wide,
	so concurrent ``/api/method`` requests saw this amendment's ``cmd`` in
	``frappe.app`` and failed with HTTP 417 "Failed to get method for command
	None" (Sentry JARZ-FLUTTER-CLIENT-D), and overlapping amendments could leave
	the plain dict installed until the worker restarted. Readers of
	``frappe.form_dict`` still see the seeded values through the proxy.
	"""
	local = frappe.local
	had_form_dict = hasattr(local, "form_dict")
	previous_form_dict = getattr(local, "form_dict", None) if had_form_dict else None
	next_form_dict = frappe._dict(dict(previous_form_dict or {}))
	if required_delivery_datetime:
		next_form_dict["required_delivery_datetime"] = required_delivery_datetime
	if delivery_end_datetime:
		next_form_dict["delivery_end_datetime"] = delivery_end_datetime
	if delivery_slot_explicit is None:
		next_form_dict.pop("delivery_slot_explicit", None)
	else:
		next_form_dict["delivery_slot_explicit"] = 1 if delivery_slot_explicit else 0
	local.form_dict = next_form_dict
	try:
		yield
	finally:
		if had_form_dict:
			local.form_dict = previous_form_dict
		else:
			try:
				del local.form_dict
			except AttributeError:
				pass


def _build_invoice_amendment_request_id(
	*,
	invoice_id: str,
	cart_json: Any,
	pos_profile_name: str | None,
	customer_name: str | None,
	shipping_address_name: str | None,
	required_delivery_datetime: str | None,
	delivery_end_datetime: str | None,
	sales_partner: str | None,
	payment_type: str | None,
	pickup: bool | int | str | None,
	payment_method: str | None,
	suppress_shipping_income: bool | int | str | None = None,
	suppress_legacy_delivery_charges: bool | int | str | None = None,
	zero_shipping_override: bool | int | str | None = None,
	custom_delivery_income: float | str | None = None,
	price_list: str | None = None,
	provided_idempotency_key: str | None = None,
	employee_payment: str | None = None,
	promo_codes: list[str] | None = None,
	keep_source_promo_codes: bool | int | str | None = None,
	fulfil_from_factory: bool | int | str | None = None,
) -> str:
	"""Build a stable idempotency key for amendment retries of the same payload.

	``price_list`` participates in the digest because the price list IS part of the
	payload: on order 17206 the operator re-submitted the same cart four times trying to
	get the B2B rate back, and every attempt has to be a DISTINCT request — an amendment
	that changes only the price list must not be swallowed as an already-processed
	duplicate of the retail-priced one.
	"""
	provided = str(provided_idempotency_key or "").strip()
	if provided:
		return provided

	try:
		normalized_cart = frappe.parse_json(cart_json) if isinstance(cart_json, str) else cart_json
	except Exception:
		normalized_cart = cart_json

	payload = {
		"invoice_id": invoice_id,
		"cart": normalized_cart,
		"pos_profile_name": pos_profile_name,
		"customer_name": customer_name,
		"shipping_address_name": shipping_address_name,
		"required_delivery_datetime": required_delivery_datetime,
		"delivery_end_datetime": delivery_end_datetime,
		"sales_partner": sales_partner,
		"payment_type": payment_type,
		"pickup": _is_truthy_flag(pickup),
		"payment_method": payment_method,
		"suppress_shipping_income": _is_truthy_flag(suppress_shipping_income),
		"suppress_legacy_delivery_charges": _is_truthy_flag(suppress_legacy_delivery_charges),
		"zero_shipping_override": _is_truthy_flag(zero_shipping_override),
		"custom_delivery_income": (
			None
			if (custom_delivery_income is None or str(custom_delivery_income).strip() == "")
			else frappe.utils.flt(custom_delivery_income)
		),
	}
	# Added to the digest only when a price list was actually requested, so an amendment
	# that never mentions one keeps EXACTLY the request id it produced before this key
	# existed. Standard/B2C orders are the overwhelming majority and must not churn.
	normalized_price_list = _normalize_price_list_name(price_list)
	if normalized_price_list:
		payload["price_list"] = normalized_price_list
	# Same only-when-supplied rule: switching an Employee amendment from credit to
	# cash is a different request, and every amendment that never mentions the key
	# keeps the request id it had before the key existed.
	normalized_employee_payment = str(employee_payment or "").strip().lower()
	if normalized_employee_payment:
		payload["employee_payment"] = normalized_employee_payment
	# Same rule: adding a promo code to an otherwise unchanged cart is a new request.
	if promo_codes is not None:
		payload["promo_codes"] = list(promo_codes)
		if _is_truthy_flag(keep_source_promo_codes):
			payload["keep_source_promo_codes"] = True
	# Same only-when-supplied rule: switching ship-from-factory on or off is a new request.
	if fulfil_from_factory is not None and str(fulfil_from_factory).strip() != "":
		payload["fulfil_from_factory"] = _is_truthy_flag(fulfil_from_factory)
	digest = hashlib.sha256(
		json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
	).hexdigest()
	return f"amd-{invoice_id}-{digest[:16]}"


def _pos_profile_default_price_list(pos_profile_name: str | None) -> str | None:
	"""The POS Profile's own selling price list, or None when unresolvable."""
	name = str(pos_profile_name or "").strip()
	if not name:
		return None
	try:
		return _normalize_price_list_name(frappe.db.get_value("POS Profile", name, "selling_price_list"))
	except Exception:
		return None


def _resolve_amendment_price_list(
	source_invoice: Any,
	requested: str | None,
	*,
	pos_profile_name: str | None,
) -> str | None:
	"""Return the price list the replacement invoice must be priced from.

	Precedence, highest first:

	1. an explicit ``price_list`` argument that is NOT the POS Profile default — only a
	   list the server would never reach for on its own proves the operator chose it;
	2. the source invoice's own persisted ``selling_price_list``, when it differs from
	   the POS Profile default — i.e. the order carried an override, and an amendment
	   that only flips pickup / address / slot must NOT lose it;
	3. the explicit argument (which by here IS the profile default), else ``None`` — no
	   override, so ``create_pos_invoice`` re-derives exactly as it does today.

	Case 2 is the original production regression: ``submit_invoice_amendment`` had no
	``price_list`` parameter at all, so Frappe silently dropped the one the Flutter
	client sends and every replacement re-priced from the POS Profile default. Order
	17206 fell from a B2B rate of 92 to the retail 160 on its first amendment and could
	not be brought back.

	Rule 1 is narrowed to a NON-DEFAULT list because case 2 alone did not close the
	hole — order 17328 re-priced the same way on 2026-09-11. The Flutter amendment draft
	loads the source invoice without its price list (``format_invoice_data`` never
	carried ``selling_price_list``), so the picker falls back to the ``is_default``
	entry and checkout posts that fallback as though the operator had picked it. A
	request equal to the profile default therefore carries NO information — it is
	precisely what a client sends when it knows nothing — and letting it outrank the
	source's own override re-priced 20 jars from the agreed B2B 92 to the retail 160,
	overcharging Sos coffee by 1,360 EGP. A genuinely chosen non-default list still
	wins, and a Standard order (source == profile default) is byte-identical to before:
	rule 2 cannot fire, so rule 3 returns exactly what rule 1 used to return.

	THE ACCEPTED TRADE-OFF, stated so nobody has to rediscover it: an operator who
	genuinely wants to move an order ONTO the profile default is now ignored, and
	silently — the client re-prices its cart locally when the picker changes, so the
	operator confirms a retail total and gets a B2B invoice. That is an undercharge, the
	safe direction, and it is the price of not being able to tell a real choice from a
	fallback echo. There is no order-purpose escape hatch: ``submit_invoice_amendment``
	takes no ``order_purpose`` and the job copies ``custom_order_purpose`` verbatim from
	the source, and ``requested`` sits FIRST in both branches of
	``_resolve_effective_price_list`` — so a matched policy does not re-derive over this
	either. The only per-order lever is a manager-gated per-line ``custom_rate_override``.
	Giving the client a ``price_list_explicit`` flag would let intent be expressed
	properly; until then this asymmetry is deliberate.

	Note what this does NOT fix: an invoice whose header was clobbered before
	``_persist_selling_price_list`` shipped has ``selling_price_list`` EQUAL to the
	profile default, so rule 2 cannot fire and amending it still re-prices at retail.
	Re-stamp such a header before amending. Production carried exactly one such record
	(``ACC-SINV-2026-18253-1``) when this landed.

	No new resolution logic lives here: whatever this returns is handed to
	``create_pos_invoice(price_list=...)`` and run through that same chain, including
	its manager gate.
	"""
	explicit = _normalize_price_list_name(requested)
	profile_default = _pos_profile_default_price_list(pos_profile_name)

	# Case-insensitively, because MariaDB's collation is: "standard selling" and
	# "Standard Selling" are the SAME list to `frappe.db.exists`, and treating them as
	# different here would re-open the hole for any client that varies the casing.
	def _same(a: str | None, b: str | None) -> bool:
		return bool(a) and bool(b) and a.casefold() == b.casefold()

	if not profile_default:
		# Fail-open: with no default to compare against, every explicit request looks
		# deliberate and rule 1 is unconditional again — i.e. the pre-fix behaviour.
		# Say so, because otherwise the protection is silently absent for that profile.
		#
		# A named logger with an explicit level, NOT a bare `frappe.logger().warning`:
		# staging and production set neither developer_mode nor log_level, so every
		# logger defaults to ERROR and both .info() and .warning() are dropped. A bare
		# call here would look like a diagnostic while emitting nothing on the only two
		# environments where this branch matters.
		try:
			import logging

			_pl_logger = frappe.logger("jarz_pos.api.manager", allow_site=frappe.local.site)
			_pl_logger.setLevel(logging.WARNING)
			_pl_logger.warning(
				"amendment_price_list: POS Profile %r has no resolvable "
				"selling_price_list; the client's requested list is being trusted "
				"unconditionally, so an amendment can re-price the order.",
				pos_profile_name or "",
			)
		except Exception:
			# Never let a diagnostic break an amendment.
			pass

	# A deliberate, non-default choice outranks everything.
	if explicit and not _same(explicit, profile_default):
		return explicit

	source_price_list = _normalize_price_list_name(source_invoice.get("selling_price_list"))

	# Equal to the profile default means "never overridden": fall through so the
	# amendment is byte-identical to today's behaviour rather than being re-classified
	# as an explicit request.
	if source_price_list and not _same(source_price_list, profile_default):
		return source_price_list

	return explicit or None


def _territory_default_delivery_income(territory_name: str | None) -> float | None:
	"""Return a Territory's configured delivery income, or None when unresolvable.

	Used to tell a genuine per-order override apart from an order that simply
	charged its territory's standard rate.
	"""
	name = str(territory_name or "").strip()
	if not name:
		return None
	try:
		value = frappe.db.get_value("Territory", name, "delivery_income")
	except Exception:
		return None
	return frappe.utils.flt(value) if value is not None else None


def _resolve_amendment_delivery_income(
	source_invoice: Any,
	requested: float | str | None,
) -> float | None:
	"""Return the delivery income override to carry into the replacement invoice.

	``requested`` follows the API contract:
	  * ``None`` (key absent) → preserve what the source invoice actually charged
	  * ``''`` (empty string) → explicitly clear, reverting to the territory default
	  * numeric               → use it (0 = free delivery, >0 = custom amount)

	``None`` is returned when the replacement should re-derive the income from its
	territory rather than carry a pinned override.
	"""
	if requested is not None and str(requested).strip() != "":
		return frappe.utils.flt(requested)
	if requested is not None:
		return None  # explicit clear

	# Deliberately NOT source_invoice.custom_delivery_income: that column is NOT NULL
	# DEFAULT 0, so "never overridden" and "overridden to free" are the same stored 0.
	# Reading it made every amendment that omitted the key silently drop the shipping
	# income to zero. The invoice's own Shipping Income tax row is the only
	# unambiguous record of what it charged.
	actual_income = frappe.utils.flt(read_invoice_shipping_income(source_invoice))
	if float(actual_income) <= 0.005:
		# A free source stays free only when a person chose it. A rule's free
		# delivery (free-shipping bundle, >= 999, a code, the website's own free
		# shipping, pickup) is re-judged on the edited cart: pinning 0 here kept
		# free delivery on bundles edited into loose jars (owner, 2026-12-04).
		from jarz_pos.services.amendment_carry import source_free_delivery_was_chosen

		return 0.0 if source_free_delivery_was_chosen(source_invoice) else None
	territory_income = _territory_default_delivery_income(source_invoice.get("territory"))
	# Charging exactly the territory rate means nothing was ever overridden. Leave it
	# unset so the replacement re-derives it — otherwise every amended order would pin
	# a stale rate, and moving the address to another territory would keep the old price.
	if territory_income is not None and abs(actual_income - territory_income) < 0.005:
		return None
	return actual_income


def _find_existing_amendment_invoice(source_invoice_id: str) -> str | None:
	"""Return the existing replacement invoice for a cancelled source invoice when present."""
	try:
		rows = (
			frappe.get_all(
				"Sales Invoice",
				filters={"amended_from": source_invoice_id, "docstatus": ["!=", 2]},
				pluck="name",
				order_by="creation desc",
				limit_page_length=1,
			)
			or []
		)
	except Exception:
		rows = []
	return rows[0] if rows else None


#: Mirrors ``services/invoice_creation.EMPLOYEE_PAYMENT_*``. Not imported: that
#: import is already optional in this module (see ``_create_amendment_invoice``),
#: and the amendment must still be able to decide what to ask for without it.
_EMPLOYEE_PAYMENT_CASH = "cash"
_EMPLOYEE_ORDER_PURPOSE = "Employee"
#: Reference prefix ``_register_employee_counter_cash_payment`` stamps on its PE.
_EMPLOYEE_CASH_REFERENCE_PREFIX = "EMP-CASH-"
#: Half a piastre — the same tolerance creation uses for "nothing outstanding".
_EMPLOYEE_CASH_TOLERANCE = 0.005


class EmployeePaymentUnresolvedError(Exception):
	"""The source's till receipts neither fully pay it nor are absent.

	Raised instead of guessing: ``cash`` would book the WHOLE order into the till
	again, ``credit`` would cancel real money the employee handed over. The job
	turns it into the ``employee_payment_unresolved`` block with this message.
	"""


def _source_till_receipts(source_invoice: Any) -> tuple:
	"""``(has_till_receipt, amount_allocated_to_this_invoice)`` for the source.

	A till receipt is a SUBMITTED Receive Payment Entry from the invoice's own
	customer that either carries the employee-cash reference or pays into a Cash
	In Hand ledger. The second arm covers an Employee order settled at the counter
	later through ``api/invoices.pay_invoice`` — economically the same fact: the
	employee's cash is in the drawer.

	The amount is the ``allocated_amount`` on THIS invoice's reference rows, not
	the Payment Entry's ``paid_amount``: a receipt that also paid other invoices
	must not count its whole value toward this one.

	Deliberately NOT ``custom_payment_method``: builds shipped 2026-08-29..09-13
	stamp ``Cash`` on credit Employee orders, and production holds unpaid ones
	that say Cash. Reading the label would turn those salary debts into till
	receipts on their first amendment. Money-in-a-ledger is the only evidence.
	"""
	invoice_name = str(getattr(source_invoice, "name", None) or source_invoice.get("name") or "").strip()
	customer = str(source_invoice.get("customer") or "").strip()
	if not invoice_name or not customer:
		return False, 0.0
	names = _find_submitted_payment_entries(invoice_name)
	if not names:
		return False, 0.0
	rows = (
		frappe.get_all(
			"Payment Entry",
			filters={
				"name": ["in", names],
				"docstatus": 1,
				"payment_type": "Receive",
				"party_type": "Customer",
				"party": customer,
			},
			fields=["name", "paid_to", "reference_no"],
			limit_page_length=20,
		)
		or []
	)
	till_entries: list[str] = []
	for row in rows:
		if str(row.get("reference_no") or "").startswith(_EMPLOYEE_CASH_REFERENCE_PREFIX):
			till_entries.append(row.get("name"))
			continue
		paid_to = str(row.get("paid_to") or "").strip()
		if not paid_to:
			continue
		account = (
			frappe.db.get_value("Account", paid_to, ["account_type", "parent_account"], as_dict=True) or {}
		)
		if str(account.get("account_type") or "").strip() == "Cash":
			till_entries.append(row.get("name"))
		elif ACCOUNTS.CASH_IN_HAND.lower() in str(account.get("parent_account") or "").lower():
			till_entries.append(row.get("name"))
	till_entries = [name for name in till_entries if name]
	if not till_entries:
		return False, 0.0
	allocations = (
		frappe.get_all(
			"Payment Entry Reference",
			filters={
				"parent": ["in", till_entries],
				"parenttype": "Payment Entry",
				"reference_doctype": "Sales Invoice",
				"reference_name": invoice_name,
			},
			fields=["parent", "allocated_amount"],
			limit_page_length=100,
		)
		or []
	)
	amount = sum(float(row.get("allocated_amount") or 0) for row in allocations)
	return True, amount


def _source_paid_into_a_till(source_invoice: Any) -> bool:
	"""Was this invoice paid IN FULL into a branch till by its staff Customer?

	* no till receipt at all -> ``False`` (credit, as before);
	* till receipts that together cover the source total (``grand_total``, or
	  ``rounded_total`` when the invoice is rounded — that is what its outstanding
	  was) within half a piastre -> ``True`` (cash);
	* anything in between -> :class:`EmployeePaymentUnresolvedError`.

	WHY the middle case refuses: a 300 EGP credit Employee order with 100 later
	taken at the counter through ``pay_invoice`` used to come back as ``cash`` and
	book all 300 into the till on the replacement — 200 EGP of salary debt
	silently turned into drawer money that was never handed over. Calling it
	credit instead would cancel the 100 the employee DID pay. Neither guess is
	safe, so the manager settles or reverses the partial payment first.
	"""
	has_till_receipt, amount = _source_till_receipts(source_invoice)
	if not has_till_receipt:
		return False

	totals = [float(source_invoice.get("grand_total") or 0)]
	rounded_total = float(source_invoice.get("rounded_total") or 0)
	if rounded_total > 0:
		totals.append(rounded_total)
	if amount > _EMPLOYEE_CASH_TOLERANCE and any(
		amount >= total - _EMPLOYEE_CASH_TOLERANCE for total in totals
	):
		return True

	raise EmployeePaymentUnresolvedError(
		_(
			"This employee order was only partly paid into a till ({0} of {1}), so it "
			"is neither paid at the counter nor on the employee's account. Collect "
			"the rest at the counter or reverse the partial payment, then amend it."
		).format(f"{amount:.2f}", f"{totals[0]:.2f}")
	)


def _resolve_employee_amendment_payment_method(
	source_invoice: Any, employee_payment: str | None
) -> str | None:
	"""The ``payment_method`` an amended EMPLOYEE order is recreated with.

	Never the client's: the Flutter amendment loader clears the order purpose, so
	the POS shows its payment-method dialog and sends ``Instapay`` / ``Credit`` /
	... for an Employee amendment. Replaying that would either be refused by
	creation (cash contradicted) or, for ``Credit``, drag a salary debt through
	the B2B credit-terms gate (``_apply_credit_terms``) it was never meant for.

	* cash -> ``Cash``, which is what creation stamps on a counter-paid order;
	* credit -> the source's stamped ``Cash`` label (builds shipped 2026-08-29..
	  09-13 wrote it on credit Employee orders; replaying it is byte-identical to
	  before), otherwise ``None`` — never ``Credit`` or any other method.
	"""
	if str(employee_payment or "").strip().lower() == _EMPLOYEE_PAYMENT_CASH:
		return "Cash"
	stamped = str(source_invoice.get("custom_payment_method") or "").strip()
	if stamped.lower() == "cash":
		return "Cash"
	return None


def _prepaid_amendment_payment_method(source_invoice: Any, has_payment: bool) -> str | None:
	"""The payment method a PAID order's replacement keeps, or ``None``.

	When the source has a submitted Payment Entry, the job carries that money onto
	the replacement unchanged — same account, same amount. The method stamped on
	the source is the record of HOW that money arrived, so a replacement that
	payment settles in full keeps it whatever the client sends. A replacement left
	with a balance takes the client's method: the cashier decides how the extra is
	collected. The POS shows its payment-method dialog on every
	checkout, amendments included, and has no "Kashier" option: order 17612
	(Kashier Card, paid into ``kashier - J``) came back stamped ``Cash`` while its
	money still sat in the gateway account, and the Woo outbound sync then pushed
	that label to the website order as ``cod``.

	``None`` — the client's method, or the source's when the client sent none,
	applies exactly as before — when:

	* nothing was paid (``has_payment`` False): a cash-on-delivery order is still
	  free to change how it will be collected;
	* the source is an Employee order: :func:`_resolve_employee_amendment_payment_method`
	  owns that choice;
	* the source carries no stamped method, so there is nothing to keep;
	* the source is on credit: a part-paid on-account order stays on its own path
	  through ``_apply_credit_terms`` rather than gaining a new one here.
	"""
	if not has_payment:
		return None
	if str(source_invoice.get("custom_order_purpose") or "").strip() == _EMPLOYEE_ORDER_PURPOSE:
		return None
	stamped = str(source_invoice.get("custom_payment_method") or "").strip()
	if not stamped:
		return None
	from jarz_pos.utils.credit_utils import is_credit_payment_method

	if is_credit_payment_method(stamped):
		return None
	return stamped


def _resolve_amendment_employee_payment(source_invoice: Any, requested: str | None) -> str | None:
	"""The ``employee_payment`` to recreate an amended order with.

	* An explicit request wins, passed through raw so ``create_pos_invoice``
	  applies its one validation (an invalid value is refused there, not here).
	* Otherwise an Employee order whose employee already paid IN FULL into a till
	  is recreated as ``cash`` — the job cancels that Payment Entry before
	  recreating, so without this the replacement would silently turn money the
	  employee handed over into salary debt.
	* A partial till payment raises :class:`EmployeePaymentUnresolvedError`
	  (see :func:`_source_paid_into_a_till`).
	* Everything else returns ``None``: credit, exactly as before.

	MUST be called before the job cancels the source's Payment Entries; after
	that the evidence is gone.
	"""
	explicit = str(requested or "").strip()
	if explicit:
		return explicit
	if str(source_invoice.get("custom_order_purpose") or "").strip() != _EMPLOYEE_ORDER_PURPOSE:
		return None
	if _source_paid_into_a_till(source_invoice):
		return _EMPLOYEE_PAYMENT_CASH
	# No till receipt: credit, as before. A failure to READ the evidence is not
	# swallowed into this branch on purpose — guessing credit would cancel a real
	# till receipt and leave the drawer short; the job refuses instead.
	return None


def _add_invoice_audit_comment(invoice_name: str, comment: str) -> None:
	"""Add a best-effort audit comment to an invoice."""
	if not comment:
		return
	try:
		frappe.get_doc("Sales Invoice", invoice_name).add_comment("Comment", comment)
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"Invoice amendment audit comment failed for {invoice_name}")


def _mark_source_invoice_as_amended(
	source_invoice_name: str,
	*,
	replacement_invoice_name: str,
	request_id: str,
	initiated_by: str,
) -> None:
	"""Persist structured amendment metadata on the superseded source invoice."""
	meta = frappe.get_meta("Sales Invoice")
	reason_text = (
		f"Superseded by {replacement_invoice_name} through POS amendment flow. "
		f"Request ID: {request_id}. Initiated by: {initiated_by}."
	)
	updates: dict[str, Any] = {}
	if meta.get_field("custom_cancellation_type"):
		updates["custom_cancellation_type"] = "Amended"
	if meta.get_field("custom_cancellation_reason"):
		updates["custom_cancellation_reason"] = reason_text
	if updates:
		frappe.db.set_value("Sales Invoice", source_invoice_name, updates, update_modified=False)


def _repoint_woocommerce_order_map(
	*,
	woo_order_id: str,
	new_invoice_name: str,
	logger: Any = None,
) -> None:
	"""After amendment, point the WooCommerce Order Map at the live replacement
	invoice and clear the cached hash so the next inbound webhook re-evaluates
	the order instead of short-circuiting with "unchanged".

	Errors are swallowed so a map-update failure can never abort an already-
	successful amendment.
	"""
	try:
		maps = frappe.get_all(
			"WooCommerce Order Map",
			filters={"woo_order_id": woo_order_id},
			fields=["name"],
			limit=1,
		)
		if not maps:
			return
		frappe.db.set_value(
			"WooCommerce Order Map",
			maps[0]["name"],
			{
				"erpnext_sales_invoice": new_invoice_name,
				"hash": "",
			},
			update_modified=False,
		)
	except Exception as exc:
		if logger:
			logger.warning(
				{
					"event": "woo_order_map_repoint_failed",
					"woo_order_id": woo_order_id,
					"new_invoice": new_invoice_name,
					"error": str(exc),
				}
			)


def _carry_over_invoice_notes(
	*,
	source_invoice_name: str,
	new_invoice_name: str,
	logger: Any = None,
) -> None:
	"""Move operational Jarz notes from a superseded source invoice onto its live
	amendment replacement.

	Notes are standalone ``Jarz Invoice Note`` documents linked to a Sales Invoice
	via the ``sales_invoice`` field (the Kanban card's note badge + latest-note
	preview read them through that link). Because amendment cancels the source
	invoice and creates a brand-new invoice with a different name, the notes would
	otherwise stay pinned to the cancelled invoice and disappear from the live
	order. Re-pointing them here preserves the original author/timestamp metadata
	exactly — unlike re-inserting, which ``JarzInvoiceNote.validate`` would restamp
	with the amending user and ``now()``.

	Errors are swallowed so a note-carry-over failure can never abort an already-
	successful amendment.
	"""
	try:
		note_names = (
			frappe.get_all(
				"Jarz Invoice Note",
				filters={"sales_invoice": source_invoice_name},
				pluck="name",
			)
			or []
		)
		if not note_names:
			return

		# Re-derive the Kanban/POS profile from the replacement invoice so the
		# carried-over notes stay aligned with the new invoice's board column.
		invoice_values = (
			frappe.db.get_value(
				"Sales Invoice",
				new_invoice_name,
				["custom_kanban_profile", "pos_profile"],
				as_dict=True,
			)
			or {}
		)
		new_pos_profile = (
			invoice_values.get("custom_kanban_profile") or invoice_values.get("pos_profile") or None
		)

		for note_name in note_names:
			updates: dict[str, Any] = {"sales_invoice": new_invoice_name}
			if new_pos_profile:
				updates["pos_profile"] = new_pos_profile
			frappe.db.set_value(
				"Jarz Invoice Note",
				note_name,
				updates,
				update_modified=False,
			)

		if logger:
			logger.info(
				{
					"event": "invoice_notes_carried_over",
					"source_invoice": source_invoice_name,
					"new_invoice": new_invoice_name,
					"note_count": len(note_names),
				}
			)
	except Exception as exc:
		if logger:
			logger.warning(
				{
					"event": "invoice_note_carry_over_failed",
					"source_invoice": source_invoice_name,
					"new_invoice": new_invoice_name,
					"error": str(exc),
				}
			)
		else:
			frappe.log_error(
				frappe.get_traceback(),
				f"Invoice note carry-over failed {source_invoice_name} -> {new_invoice_name}",
			)


#: Invoice fields that record a manager's confirmation of a transfer. They are
#: carried to an amendment's replacement only together, and only when the
#: carried payment settles it (see :func:`_carry_over_payment_receipts`).
_PAYMENT_CONFIRMATION_FIELDS = (
	"custom_payment_confirmation_status",
	"custom_payment_confirmation_reference",
	"custom_payment_confirmed_by",
	"custom_payment_confirmed_date",
)

#: Receipt states that still wait on a person: a screenshot to upload, or a
#: rejected one to replace. They follow the order unconditionally.
_PENDING_RECEIPT_STATUSES = ("Unconfirmed", "Rejected")


def _carry_over_payment_receipts(
	*,
	source_invoice_name: str,
	new_invoice_name: str,
	rebooked_payment_entries: list[str] | None = None,
	carried_amount: float = 0.0,
	logger: Any = None,
) -> dict[str, Any]:
	"""Move the transfer proof and its confirmation onto an amendment's replacement.

	Order 22069 (2026-11-19): the InstaPay screenshot was uploaded and confirmed on
	``ACC-SINV-2026-19757``, which posted the payment. Thirteen minutes later the
	order was edited. The amendment carried the PAYMENT to ``-1`` but left the
	``POS Payment Receipt`` linked to the cancelled source and blanked
	``custom_payment_confirmation_status``. The live order then read as a paid
	InstaPay order with no proof and no confirmation, and its card -- paid, so no
	pay button -- offered no way to attach one. Staff took it for an unpaid order
	that had been marked paid by the edit.

	Receipts are linked by invoice name, which an amendment changes, so they are
	re-pointed exactly as :func:`_carry_over_invoice_notes` re-points notes,
	keeping uploader, confirmer and timestamps.

	Anything left behind stays on the cancelled source as the record of the old
	transfer, and the order asks for a new screenshot -- the behaviour before
	this function existed, so "left" is always the safe answer.

	* **No receipt moves onto a different method.** If the edit switched the
	  order to Cash (or from InstaPay to Wallet), a live transfer receipt on the
	  replacement would make dispatch re-route it as an online order and flip the
	  method back, silently undoing the edit.
	* **An imageless placeholder** (pending, no screenshot) moves only while the
	  replacement still owes money, with ``amount`` re-synced to its total -- the
	  same target ``ensure_pending_payment_receipt`` files and re-syncs.
	* **A receipt with a screenshot never has its amount rewritten.** That amount
	  is the claim about the screenshot and the only automated check that the
	  proof matches the order (``ensure_uploaded_payment_receipt``); rewriting it
	  would let ``confirm_online_payment`` book a 1,300 order on a 1,000 transfer.
	  It moves when the replacement is settled (the proof is then history).
	  Otherwise:

	  - **Confirmed**: when the part of its transfer NOT already spent by the
	    carried payment (``amount - carried_amount``) covers what is still owed.
	    ``_require_confirmed_transfer_proof`` accepts ANY confirmed receipt, so
	    spent proof on a dearer edit would let the extra be booked unproven.
	    ``ACC-SINV-2026-18668``: 1,010 receipt, 1,010 carried, 70 owed.
	  - **Unconfirmed / Rejected**: only when nothing was carried and its amount
	    still equals the replacement's total, i.e. the claim still describes this
	    order. Anything else could be confirmed later as a plain stamp (an order
	    with a real payment classifies ``already_paid``) and then serve as proof.
	* ``Changed`` receipts are history of a superseded collection method; left.
	* The confirmation fields carry only when the source was ``Payment
	  Confirmed`` AND the carried payment settles the replacement in full. A
	  dearer edit owes money nobody has confirmed. ``Awaiting Payment`` is never
	  carried: the replacement restarts at Received, and re-dispatching it
	  stamps the flag afresh.

	Never raises: this is bookkeeping around money that has already moved, and an
	exception here would roll back a correct amendment through its savepoint.
	"""
	result: dict[str, Any] = {"receipts": [], "left_on_source": [], "confirmation_carried": False}
	try:
		from jarz_pos.api.payment_receipts import receipt_method_label

		new_values = (
			frappe.db.get_value(
				"Sales Invoice",
				new_invoice_name,
				[
					"custom_kanban_profile",
					"pos_profile",
					"grand_total",
					"outstanding_amount",
					"custom_payment_method",
				],
				as_dict=True,
			)
			or {}
		)
		new_pos_profile = new_values.get("custom_kanban_profile") or new_values.get("pos_profile") or None
		outstanding = flt(new_values.get("outstanding_amount"))
		grand_total = flt(new_values.get("grand_total"))
		new_method_label = receipt_method_label(new_values.get("custom_payment_method"))
		settled = outstanding <= _PAYMENT_TOLERANCE
		carried = flt(carried_amount)

		left_by_reason: dict[str, list[str]] = {}
		receipts = (
			frappe.get_all(
				"POS Payment Receipt",
				filters={"sales_invoice": source_invoice_name},
				fields=["name", "status", "amount", "payment_method", "receipt_image", "receipt_image_url"],
			)
			or []
		)
		for receipt in receipts:
			status = str(receipt.get("status") or "").strip()
			if status not in _PENDING_RECEIPT_STATUSES and status != "Confirmed":
				continue
			amount = flt(receipt.get("amount"))
			has_image = bool(
				str(receipt.get("receipt_image_url") or receipt.get("receipt_image") or "").strip()
			)
			updates: dict[str, Any] = {"sales_invoice": new_invoice_name}
			reason = None

			if str(receipt.get("payment_method") or "").strip() != (new_method_label or ""):
				move = False
				reason = "method"
			elif not has_image:
				move = status in _PENDING_RECEIPT_STATUSES and not settled
				if move and grand_total > 0:
					updates["amount"] = grand_total
				reason = "no_image_paid" if settled else "no_image"
			elif settled:
				move = True
			elif status == "Confirmed":
				move = amount - carried + _PAYMENT_TOLERANCE >= outstanding
				reason = "spent" if carried > _PAYMENT_TOLERANCE else "short"
			else:
				move = carried <= _PAYMENT_TOLERANCE and abs(amount - grand_total) <= _PAYMENT_TOLERANCE
				reason = "amount" if abs(amount - grand_total) > _PAYMENT_TOLERANCE else "after_payment"

			if not move:
				result["left_on_source"].append(receipt.get("name"))
				left_by_reason.setdefault(reason or "other", []).append(str(receipt.get("name")))
				continue
			if new_pos_profile:
				updates["pos_profile"] = new_pos_profile
			frappe.db.set_value("POS Payment Receipt", receipt.get("name"), updates, update_modified=False)
			result["receipts"].append(receipt.get("name"))

		source_values = (
			frappe.db.get_value(
				"Sales Invoice", source_invoice_name, list(_PAYMENT_CONFIRMATION_FIELDS), as_dict=True
			)
			or {}
		)
		if (
			str(source_values.get("custom_payment_confirmation_status") or "").strip() == "Payment Confirmed"
			and rebooked_payment_entries
			and outstanding <= _PAYMENT_TOLERANCE
		):
			confirmation = {field: source_values.get(field) for field in _PAYMENT_CONFIRMATION_FIELDS}
			if not str(confirmation.get("custom_payment_confirmation_reference") or "").strip():
				confirmation["custom_payment_confirmation_reference"] = str(rebooked_payment_entries[0])
			frappe.db.set_value("Sales Invoice", new_invoice_name, confirmation, update_modified=False)
			result["confirmation_carried"] = True

		if result["receipts"] or result["left_on_source"] or result["confirmation_carried"]:
			parts = []
			if result["receipts"]:
				parts.append(
					f"Payment receipt(s) carried over from {source_invoice_name}: {', '.join(map(str, result['receipts']))}."
				)
			new_method = str(new_values.get("custom_payment_method") or "").strip() or "an untracked method"
			left_wording = {
				"method": f"the order is now paid by {new_method}, so the transfer receipt does not apply.",
				"no_image_paid": "no screenshot was ever attached and the order is already paid; nothing to do.",
				"no_image": "no screenshot was attached to it; upload the screenshot on this order.",
				"spent": (
					"that transfer was already used for the earlier payment and does not cover the "
					f"{outstanding:.2f} still owed; attach a new screenshot for the rest."
				),
				"short": (
					"the confirmed transfer is smaller than the "
					f"{outstanding:.2f} owed; attach a screenshot that covers it."
				),
				"amount": (
					f"its amount no longer matches the order total of {grand_total:.2f}; "
					"attach a new screenshot for this order."
				),
				"after_payment": (
					"part of this order was already paid, so it would count that money twice; "
					f"attach a new screenshot for the {outstanding:.2f} still owed."
				),
				"other": "it is not valid proof for this edit.",
			}
			for reason, names in left_by_reason.items():
				parts.append(
					f"Receipt(s) {', '.join(names)} left on {source_invoice_name}: {left_wording[reason]}"
				)
			if result["confirmation_carried"]:
				parts.append("Payment confirmation carried over.")
			try:
				_add_invoice_audit_comment(new_invoice_name, " ".join(parts))
			except Exception:
				pass
	except Exception as exc:
		if logger:
			logger.warning(
				{
					"event": "payment_receipt_carry_over_failed",
					"source_invoice": source_invoice_name,
					"new_invoice": new_invoice_name,
					"error": str(exc),
				}
			)
		else:
			frappe.log_error(
				frappe.get_traceback(),
				f"Payment receipt carry-over failed {source_invoice_name} -> {new_invoice_name}",
			)
	return result


def _build_invoice_amendment_response(
	*,
	request_id: str,
	source_invoice_name: str,
	replacement_invoice_name: str,
	cancelled_payment_entries: list[str] | None = None,
	already_processed: bool = False,
	rebooked_payment: dict[str, Any] | None = None,
	carried_shipping_requests: list[str] | None = None,
) -> dict[str, Any]:
	"""Return the stable API response for a completed amendment orchestration."""
	replacement_invoice = frappe.get_doc("Sales Invoice", replacement_invoice_name)
	rebooked_payment = rebooked_payment or {}
	return {
		"success": True,
		"request_id": request_id,
		"source_invoice_id": source_invoice_name,
		"replacement_invoice_id": replacement_invoice_name,
		"cancelled_payment_entries": cancelled_payment_entries or [],
		# What was re-issued against the replacement, and whether the edit left
		# the customer owing money (``payment_shortfall``) or owed a credit
		# (``payment_credit``). Both are zero on an equal-value swap.
		"rebooked_payment_entries": rebooked_payment.get("payment_entries") or [],
		# `.get()`, not attribute access: a Document raises for a field that was
		# not loaded, and this file reads optional fields through `.get` throughout.
		"payment_shortfall": flt(replacement_invoice.get("outstanding_amount")),
		"payment_credit": flt(rebooked_payment.get("unallocated")),
		# Custom Shipping Requests moved from the source onto the replacement.
		"carried_shipping_requests": carried_shipping_requests or [],
		"already_processed": already_processed,
		"invoice": format_invoice_data(replacement_invoice),
	}


def _run_invoice_amendment_job(
	*,
	invoice_id: str,
	request_id: str,
	cart_json: Any,
	customer_name: str | None = None,
	shipping_address_name: str | None = None,
	pos_profile_name: str | None = None,
	required_delivery_datetime: str | None = None,
	delivery_end_datetime: str | None = None,
	sales_partner: str | None = None,
	payment_type: str | None = None,
	pickup: bool | int | str | None = None,
	payment_method: str | None = None,
	initiated_by: str | None = None,
	pos_profile_override: bool | int | str | None = None,
	suppress_shipping_income: bool | int | None = None,
	suppress_legacy_delivery_charges: bool | int | None = None,
	zero_shipping_override: bool | int | str | None = None,
	expected_source_grand_total: float | None = None,
	expected_source_item_count: int | None = None,
	custom_delivery_income: float | str | None = None,
	price_list: str | None = None,
	employee_payment: str | None = None,
	delivery_slot_explicit: bool | int | str | None = None,
	keep_source_line_pricing: bool | int | str | None = None,
	promo_codes: Any = None,
	keep_source_promo_codes: bool | int | str | None = None,
	fulfil_from_factory: bool | int | str | None = None,
	confirm_large_reduction: bool | int | str | None = None,
) -> dict[str, Any]:
	"""Queueable job that supersedes a submitted invoice and recreates it from the POS payload."""
	if _create_amendment_invoice is None:
		frappe.throw(_("Invoice amendment service is unavailable."))

	logger = frappe.logger("jarz_pos.api.manager", allow_site=frappe.local.site)
	source_invoice = frappe.get_doc("Sales Invoice", invoice_id)
	existing_replacement = _find_existing_amendment_invoice(invoice_id)
	if existing_replacement:
		return _build_invoice_amendment_response(
			request_id=request_id,
			source_invoice_name=invoice_id,
			replacement_invoice_name=existing_replacement,
			already_processed=True,
		)

	eligibility = get_invoice_amendment_eligibility(source_invoice)
	if not eligibility.get("can_amend"):
		return {
			"success": False,
			"request_id": request_id,
			"error": eligibility.get("amendment_block_reason") or _("Invoice amendment is blocked."),
			"amendment_block_code": eligibility.get("amendment_block_code"),
		}

	cancelled_payment_entries: list[str] = []
	effective_customer_name = (
		customer_name or source_invoice.get("customer") or ""
	).strip() or "Walking Customer"
	effective_shipping_address_name = (
		shipping_address_name
		or source_invoice.get("shipping_address_name")
		or source_invoice.get("customer_address")
		or None
	)
	effective_pos_profile = (
		pos_profile_name
		or source_invoice.get("custom_kanban_profile")
		or source_invoice.get("pos_profile")
		or ""
	).strip()
	effective_sales_partner = (
		sales_partner if sales_partner is not None else source_invoice.get("sales_partner") or None
	)
	effective_payment_method = (
		payment_method if payment_method is not None else source_invoice.get("custom_payment_method") or None
	)
	effective_pickup = _resolve_amendment_pickup(source_invoice, pickup)
	zero_shipping_override_enabled = _is_truthy_flag(zero_shipping_override)
	effective_suppress_shipping_income = (
		True
		if zero_shipping_override_enabled
		else (bool(suppress_shipping_income) if suppress_shipping_income is not None else None)
	)
	effective_suppress_legacy_delivery_charges = (
		True
		if zero_shipping_override_enabled
		else (
			bool(suppress_legacy_delivery_charges) if suppress_legacy_delivery_charges is not None else None
		)
	)
	effective_required_delivery_datetime = required_delivery_datetime or _derive_required_delivery_datetime(
		source_invoice
	)
	effective_delivery_end_datetime = _amendment_delivery_end(
		source_invoice, required_delivery_datetime, delivery_end_datetime
	)
	effective_custom_delivery_income = _resolve_amendment_delivery_income(
		source_invoice, custom_delivery_income
	)
	# Explicit request → the source invoice's own override → None (re-derive as today).
	effective_price_list = _resolve_amendment_price_list(
		source_invoice, price_list, pos_profile_name=effective_pos_profile
	)
	woo_order_id = source_invoice.get("woo_order_id")
	# Preserve commercial-policy / order purpose on amendment. Without this a B2B /
	# Employee / Sample replacement would silently revert to Standard accounting
	# (courier expense reappears, policy price list lost). Re-passing the purpose lets
	# the service re-resolve the policy (income/courier suppression + price list) freshly.
	effective_order_purpose = source_invoice.get("custom_order_purpose") or None
	effective_commercial_policy = source_invoice.get("custom_commercial_policy") or None
	effective_policy_reason = source_invoice.get("custom_policy_reason") or None
	# Ship from factory follows the order unless the operator flipped it.
	effective_fulfil_from_factory = _resolve_amendment_fulfil_from_factory(source_invoice, fulfil_from_factory)
	# Employee orders: credit (salary debt) or cash (paid into the till). Resolved
	# HERE, before the lock and long before the Payment Entries are cancelled below —
	# the source's till receipt is the only evidence of "cash", and it is gone once
	# the cancel loop has run.
	try:
		effective_employee_payment = _resolve_amendment_employee_payment(source_invoice, employee_payment)
	except EmployeePaymentUnresolvedError as unresolved:
		# A business refusal, not a failure: the message already says what to do.
		return {
			"success": False,
			"request_id": request_id,
			"error": str(unresolved),
			"amendment_block_code": "employee_payment_unresolved",
		}
	except Exception as employee_payment_error:
		frappe.log_error(
			frappe.get_traceback(),
			f"Amendment employee-payment derivation failed for {invoice_id}",
		)
		return {
			"success": False,
			"request_id": request_id,
			"error": _(
				"Could not tell whether this employee order was paid at the counter, "
				"so it was not amended: {0}"
			).format(str(employee_payment_error)),
			"amendment_block_code": "employee_payment_unresolved",
		}
	if str(source_invoice.get("custom_order_purpose") or "").strip() == _EMPLOYEE_ORDER_PURPOSE:
		# An Employee source never takes the client's method: the amendment loader
		# clears the purpose, so the POS asks for one and sends Instapay / Credit.
		# See _resolve_employee_amendment_payment_method.
		effective_payment_method = _resolve_employee_amendment_payment_method(
			source_invoice, effective_employee_payment
		)
		client_payment_method = str(payment_method or "").strip()
		if (
			client_payment_method
			and client_payment_method.lower() != str(effective_payment_method or "").lower()
		):
			try:
				import logging

				# Explicit level: servers default every logger to ERROR, which would
				# drop this warning (same reason as _resolve_amendment_price_list).
				logger.setLevel(logging.WARNING)
				logger.warning(
					"amendment_employee_payment_method: ignored client payment_method "
					"%r on Employee order %s; recreating with %r.",
					client_payment_method,
					invoice_id,
					effective_payment_method,
				)
			except Exception:
				pass
	elif (
		str(effective_employee_payment or "").strip().lower() == _EMPLOYEE_PAYMENT_CASH
		and payment_method is None
	):
		# A cash Employee order is stamped Cash by creation. When the client did not
		# name a method, do not replay a stale source label (a credit-era "Credit",
		# say) that creation would then refuse as contradicting the cash choice.
		effective_payment_method = "Cash"
	initiated_by = (initiated_by or frappe.session.user or "Unknown User").strip()

	# Territory → POS profile safety check (before any DB writes)
	effective_order_territory = resolve_order_territory(
		effective_customer_name,
		shipping_address_name=effective_shipping_address_name,
	)
	assert_pos_profile_matches_territory(
		effective_customer_name,
		effective_pos_profile,
		override=_is_truthy_flag(pos_profile_override),
		territory_name=effective_order_territory,
	)

	# Advisory lock shared with the Woo amendment path (order_amendment.py).
	# Prevents POS and Woo webhook races on the same invoice.
	inv_lock_key = f"inv:{invoice_id}"
	inv_lock_acquired = False
	try:
		lock_result = frappe.db.sql("SELECT GET_LOCK(%s, 5)", (inv_lock_key,))
		inv_lock_acquired = bool(lock_result and lock_result[0] and lock_result[0][0] == 1)
		if not inv_lock_acquired:
			return {
				"success": False,
				"request_id": request_id,
				"error": "Invoice is currently being modified by another process. Please retry.",
				"amendment_block_code": "invoice_locked",
			}
	except Exception:
		inv_lock_acquired = False

	# B2: Re-verify eligibility *after* acquiring the lock to catch races
	# (e.g. CSR created after the Flutter card was opened).
	reload_invoice = getattr(source_invoice, "reload", None)
	if callable(reload_invoice):
		reload_invoice()
	else:
		try:
			source_invoice = frappe.get_doc("Sales Invoice", invoice_id)
		except Exception:
			pass
	fresh_eligibility = get_invoice_amendment_eligibility(source_invoice)
	if not fresh_eligibility.get("can_amend"):
		if inv_lock_acquired:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
			except Exception:
				pass
		return {
			"success": False,
			"request_id": request_id,
			"error": fresh_eligibility.get("amendment_block_reason") or _("Invoice amendment is blocked."),
			"amendment_block_code": fresh_eligibility.get("amendment_block_code"),
		}

	# B5: Parity checks — validate submitted cart against source invoice.
	try:
		parsed_cart = frappe.parse_json(cart_json) if isinstance(cart_json, str) else (cart_json or [])
	except Exception:
		parsed_cart = []

	submitted_item_count = len(parsed_cart) if isinstance(parsed_cart, list) else 0

	def _release_invoice_lock_if_needed():
		if inv_lock_acquired:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
			except Exception:
				pass

	if submitted_item_count == 0:
		_release_invoice_lock_if_needed()
		return {
			"success": False,
			"request_id": request_id,
			"error": _("The submitted cart is empty. Please reload the order and try again."),
			"amendment_block_code": "empty_cart",
		}

	if isinstance(parsed_cart, list):
		malformed_bundle_rows = []
		for row in parsed_cart:
			if not isinstance(row, dict) or row.get("is_bundle") is not True:
				continue
			selected_items = row.get("selected_items")
			has_selected_children = isinstance(selected_items, dict) and any(
				isinstance(entries, list) and len(entries) > 0 for entries in selected_items.values()
			)
			if not has_selected_children:
				malformed_bundle_rows.append(str(row.get("item_code") or "bundle"))

		if malformed_bundle_rows:
			_release_invoice_lock_if_needed()
			frappe.log_error(
				f"Invoice amendment {invoice_id} submitted bundle rows without selected children: "
				f"{', '.join(malformed_bundle_rows)}",
				"Invoice Amendment Bundle Guard",
			)
			return {
				"success": False,
				"request_id": request_id,
				"error": _(
					"One or more bundles were submitted without their selected items. "
					"Please reload the order and try again."
				),
				"amendment_block_code": "bundle_selection_missing",
				"malformed_bundles": malformed_bundle_rows,
			}

	source_grand_total = float(source_invoice.get("grand_total") or 0)
	if expected_source_grand_total is not None and source_grand_total > 0:
		drift = abs(float(expected_source_grand_total) - source_grand_total) / source_grand_total
		if drift > 0.005:
			if inv_lock_acquired:
				try:
					frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
				except Exception:
					pass
			return {
				"success": False,
				"request_id": request_id,
				"error": _(
					f"The source invoice total changed since you opened the draft "
					f"(expected {expected_source_grand_total}, actual {source_grand_total}). "
					f"Please reload and retry."
				),
				"amendment_block_code": "stale_source",
				"source_grand_total": source_grand_total,
			}

	# Compute submitted total (best-effort: multiply rate × qty for each row).
	# A rate-less line ({item_code, qty} with no rate/price, as the Flutter update-cart
	# payload sends) must NOT be treated as zero value, or a pure quantity INCREASE
	# (e.g. 3 → 5) would falsely trip the >50%-drop guard below. Resolve the missing rate
	# from the invoice's selling price list / Item master using the SAME helper the
	# invoice engine uses, so the guard reflects the real cart value. Genuine reductions
	# (rows that keep a real, lower rate) are unaffected — the guard stays intact.
	from jarz_pos.services.invoice_creation import _resolve_item_rate as _amend_resolve_item_rate

	# Price the rate-less rows from the list the REPLACEMENT will actually use, so a
	# carried-over B2B override is not measured against retail rates (which would make
	# the rebuilt cart look ~40% cheaper than the source and falsely trip the guard).
	_amend_price_list = effective_price_list or source_invoice.get("selling_price_list") or None

	# Carry what the source had on top of the price list (order 19041): its custom
	# line prices, promo codes / header discount and zero-shipping marker. Line prices
	# go into the cart itself -- before the guard below, so it measures the real cart --
	# for every kept line that does not already send its own override. Older apps send
	# none, so this is what protects them. ``keep_source_line_pricing=0`` is a newer
	# app saying it carried the prices itself and any line without one was reset on
	# purpose.
	amendment_carry = _build_amendment_carry(
		source_invoice,
		# None = re-derive from the territory, i.e. NOT pinned to zero.
		zero_shipping=bool(effective_suppress_shipping_income)
		or (effective_custom_delivery_income is not None and flt(effective_custom_delivery_income) <= 0),
	)
	# The operator's codes, when the app sent them, replace the source's (order 20029).
	amendment_carry = _with_requested_promo_codes(
		amendment_carry,
		_parse_requested_promo_codes(promo_codes),
		keep_source=_is_truthy_flag(keep_source_promo_codes),
	)
	# A replacement priced from a different list than the source (the operator picked
	# a new one) is re-priced from that list: pinning every line to the old price
	# would quietly overrule the choice.
	_source_price_list = source_invoice.get("selling_price_list") or None
	_price_list_changed = bool(effective_price_list) and effective_price_list != _source_price_list
	carried_line_codes: list[str] = []
	if not _price_list_changed and (
		keep_source_line_pricing is None or _is_truthy_flag(keep_source_line_pricing)
	):
		carried_line_codes = _apply_source_line_pricing(
			parsed_cart,
			amendment_carry.get("line_rates") or {},
			lambda code: _amend_resolve_item_rate(code, _amend_price_list, customer=effective_customer_name),
			source_qty=amendment_carry.get("source_qty") or {},
		)
		if carried_line_codes:
			cart_json = json.dumps(parsed_cart)
	# A discounted / custom-priced bundle: no app version carries its price, so the
	# server puts it back whatever keep_source_line_pricing says (that flag is about
	# plain lines the app rebuilt itself). A changed price list still re-prices.
	if not _price_list_changed:
		if _apply_source_bundle_pricing(
			parsed_cart,
			amendment_carry.get("bundle_rates") or {},
			amendment_carry.get("bundle_qty") or {},
		):
			cart_json = json.dumps(parsed_cart)

	# The guard catches a cart that LOST lines or quantity (a lossy client rebuild),
	# not a pricing decision: a custom price is policed by the manager pricing gate in
	# invoice creation. So an overridden line is valued at its list price here --
	# otherwise every amendment of a free or heavily discounted order (order 19041:
	# six free cakes) would be refused as "suspicious", and a manager could never
	# bring a mis-priced replacement back down.
	submitted_total = 0.0
	if isinstance(parsed_cart, list):
		for row in parsed_cart:
			if isinstance(row, dict):
				row_rate = float(row.get("rate") or row.get("price") or 0)
				row_qty = float(row.get("qty") or row.get("quantity") or 1)
				has_override = row.get("custom_rate_override") not in (None, "") and not row.get("is_bundle")
				if has_override:
					row_rate = 0.0
				# Only resolve for plain rows; bundle rows keep their existing best-effort
				# rate (bundle pricing is not a single price-list lookup).
				if row_rate <= 0 and not row.get("is_bundle"):
					_code = str(row.get("item_code") or "").strip()
					if _code:
						try:
							row_rate = float(
								_amend_resolve_item_rate(
									_code,
									_amend_price_list,
									customer=effective_customer_name,
								)
								or 0
							)
						except Exception:
							row_rate = 0.0
				submitted_total += row_rate * row_qty

	# A big cut is asked about, not forbidden (order 24853: one of two identical boxes
	# could not be removed). A cart worth nothing is never confirmable: that is a lossy
	# rebuild whose lines could not be priced, not a decision.
	is_large_reduction = source_grand_total > 0 and submitted_total < 0.5 * source_grand_total
	large_reduction_confirmed = (
		is_large_reduction and submitted_total > 0 and _is_truthy_flag(confirm_large_reduction)
	)
	if is_large_reduction and not large_reduction_confirmed:
		if inv_lock_acquired:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
			except Exception:
				pass
		return {
			"success": False,
			"request_id": request_id,
			"error": _(
				f"This edit cuts the order from {source_grand_total:.2f} to {submitted_total:.2f}, "
				f"more than half. If that is right, update the app, submit again and confirm."
			),
			"amendment_block_code": "suspicious_diff",
			"can_confirm": submitted_total > 0,
			"source_grand_total": source_grand_total,
			"submitted_total": submitted_total,
		}

	# H4: When the source invoice has a woo_order_id we must also hold the
	# Woo inbound lock so a concurrent webhook cannot race the cancel-then-submit
	# window and create a duplicate invoice against the same WooCommerce order.
	woo_lock_key = f"woo-order-{woo_order_id}" if woo_order_id else None
	woo_lock_acquired = False
	if woo_lock_key:
		try:
			woo_lock_result = frappe.db.sql("SELECT GET_LOCK(%s, 5)", (woo_lock_key,))
			woo_lock_acquired = bool(woo_lock_result and woo_lock_result[0] and woo_lock_result[0][0] == 1)
			if not woo_lock_acquired:
				if inv_lock_acquired:
					try:
						frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
					except Exception:
						pass
				return {
					"success": False,
					"request_id": request_id,
					"error": "The Woo order is currently being synced. Please retry in a moment.",
					"amendment_block_code": "woo_order_locked",
				}
		except Exception:
			woo_lock_acquired = False

	save_point = f"invoice_amendment_{hashlib.sha1(request_id.encode('utf-8')).hexdigest()[:10]}"
	try:
		frappe.db.savepoint(save_point)
	except Exception as savepoint_error:
		# Refuse HERE, before a single Payment Entry is cancelled. The old code set
		# `save_point = ""` and carried on, which disarmed the rollback in the
		# handler below — and that handler RETURNS a dict rather than re-raising, so
		# Frappe's teardown commits whatever partial state was reached. The reachable
		# end state was: gateway payment cancelled, replacement never created,
		# committed. Everything downstream of here assumes this savepoint exists.
		frappe.log_error(frappe.get_traceback(), f"Amendment savepoint failed for {invoice_id}")
		if woo_lock_acquired and woo_lock_key:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (woo_lock_key,))
			except Exception:
				pass
		if inv_lock_acquired:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
			except Exception:
				pass
		return {
			"success": False,
			"request_id": request_id,
			"error": _("This order could not be edited safely just now. Please try again."),
			"amendment_block_code": "amendment_savepoint_unavailable",
			"detail": str(savepoint_error),
		}

	try:
		# WHETHER this payment may be migrated was already settled by the post-lock
		# `fresh_eligibility` check above, which runs
		# `evaluate_amendment_payment_migration` before anything is cancelled.
		# What is left is to record each entry's SHAPE so it can be re-issued —
		# off the document this loop already loads, a line before `.cancel()`
		# destroys the evidence.

		# H1: Per-PE try/except so a single failed cancellation does not leave
		# previously-cancelled PEs orphaned against a still-submitted source invoice.
		payment_entries = _find_submitted_payment_entries(invoice_id)
		source_payment_rows: list[dict[str, Any]] = []
		pe_cancel_errors: list[str] = []
		for payment_entry_name in payment_entries:
			try:
				payment_entry = frappe.get_doc("Payment Entry", payment_entry_name)
				if int(payment_entry.get("docstatus") or 0) != 1:
					continue
				source_payment_rows.append(_capture_payment_entry_shape(payment_entry))
				payment_entry.flags.ignore_permissions = True
				payment_entry.cancel()
				cancelled_payment_entries.append(payment_entry.name)
			except Exception as pe_exc:
				pe_cancel_errors.append(f"{payment_entry_name}: {pe_exc}")

		if pe_cancel_errors:
			raise Exception(
				f"Failed to cancel {len(pe_cancel_errors)} payment "
				f"entry/entries: {'; '.join(pe_cancel_errors)}"
			)

		# Decided here, while the source is still intact; applied after the payment
		# is re-booked, and only when that payment covers the replacement in full
		# (see below). A dearer edit leaves a balance, and how THAT is collected is
		# the cashier's choice, so the client's method stands.
		prepaid_payment_method = _prepaid_amendment_payment_method(
			source_invoice,
			has_payment=any(
				str(row.get("payment_type") or "Receive") == "Receive" for row in source_payment_rows
			),
		)

		if cancelled_payment_entries:
			# Cancelling a Payment Entry writes back to the invoice it paid --
			# outstanding_amount, status and therefore `modified`. This document
			# was loaded before that happened, so its timestamp is now stale and
			# `.cancel()` raises TimestampMismatchError:
			#   "has been modified after you have opened it ... Please refresh".
			#
			# The window is the whole point: an UNPAID amendment has no Payment
			# Entry to cancel, so nothing touches the invoice in between and the
			# bug never fires. Only amending a PAID order hits it, which is why
			# it survived -- the unpaid path is the one that gets exercised.
			source_invoice.reload()

		# Carry any custom shipping request across (order 17575). Read the override
		# the request lifecycle wrote BEFORE the cancel, then unlink the requests so
		# neither the before_cancel guard nor Frappe's back-link check refuses it.
		# Inside the savepoint: a failure anywhere below re-links them to the source.
		source_shipping_override = {
			"override": source_invoice.get("custom_shipping_override"),
			"status": source_invoice.get("custom_shipping_override_status"),
			"territory": source_invoice.get("territory"),
		}
		carried_shipping_requests = _detach_custom_shipping_requests(invoice_id)

		# Same shape for a not-yet-dispatched Delivery Trip and for the pending fee
		# row of a paid-online sales-partner order: unlink before the cancel (the
		# before_cancel guard and the on_cancel row-release would otherwise refuse /
		# delete them), re-attach to the replacement below. A trip that has already
		# left raises here, which rolls everything back.
		source_state_label = str(source_invoice.get("custom_sales_invoice_state") or "").strip()
		carried_trip = _detach_delivery_trip(invoice_id, source_invoice)
		carried_partner_rows: list[dict[str, Any]] = []
		if any(str(row.get("payment_type") or "Receive") == "Receive" for row in source_payment_rows):
			carried_partner_rows = _detach_unsettled_partner_transactions(invoice_id)
		# With a partner row carried, the replacement is created WITHOUT payment_type.
		# "online" would make creation book a second partner Payment Entry AND a
		# second fee row, doubling the commission; the payment is re-booked from the
		# source's own entry (same partner receivable) and the row is re-pointed.
		replacement_payment_type = None if carried_partner_rows else payment_type

		source_invoice.flags.ignore_permissions = True
		source_invoice.flags.ignore_woo_outbound = True
		source_invoice.cancel()

		with _temporary_invoice_creation_form_context(
			required_delivery_datetime=effective_required_delivery_datetime,
			delivery_end_datetime=effective_delivery_end_datetime,
			delivery_slot_explicit=_amendment_delivery_slot_explicit(
				delivery_slot_explicit, effective_required_delivery_datetime, source_invoice
			),
		):
			# Lets invoice creation trust amended_from for customer-deal dating;
			# a direct create_pos_invoice call never carries this flag.
			frappe.flags.jarz_amendment_source = invoice_id
			# Read by invoice creation only via amendment_carry.trusted_carry(), which
			# also requires jarz_amendment_source to name the same source.
			frappe.flags.jarz_amendment_carry = amendment_carry
			try:
				creation_result = _create_amendment_invoice(
					cart_json,
					effective_customer_name,
					effective_pos_profile,
					None,
					effective_required_delivery_datetime,
					effective_shipping_address_name,
					effective_sales_partner,
					replacement_payment_type,
					effective_pickup,
					effective_payment_method,
					# 11th positional parameter of create_pos_invoice. Passed by keyword so
					# the mapping is unmistakable: dropping it is what silently re-priced
					# every amended B2B order at retail.
					price_list=effective_price_list,
					amended_from=invoice_id,
					woo_order_id=woo_order_id,
					suppress_shipping_income=effective_suppress_shipping_income,
					suppress_legacy_delivery_charges=effective_suppress_legacy_delivery_charges,
					custom_delivery_income=effective_custom_delivery_income,
					order_purpose=effective_order_purpose,
					commercial_policy=effective_commercial_policy,
					policy_reason=effective_policy_reason,
					employee_payment=effective_employee_payment,
					# The source's codes (or the operator's, when sent) are re-evaluated
					# against the edited cart; never passing them is how every amendment
					# dropped its promo discount.
					promo_codes=json.dumps(amendment_carry["promo_codes"])
					if amendment_carry.get("promo_codes")
					else None,
					# Only for a factory order, so every other amendment keeps its exact
					# call. Invoice creation re-runs the purpose / role / store checks.
					**({"fulfil_from_factory": True} if effective_fulfil_from_factory else {}),
				)
			finally:
				frappe.flags.jarz_amendment_source = None
				frappe.flags.jarz_amendment_carry = None

		replacement_invoice_name = creation_result.get("invoice_name") or creation_result.get("name") or ""
		if not replacement_invoice_name:
			frappe.throw(_("Invoice amendment did not return the replacement invoice name."))

		# Carry the settled payment across. Not wrapped in a try: a prepaid order
		# left unpaid is worse than a failed amendment, and the savepoint above
		# puts the source invoice and its payment back exactly as they were.
		rebooked_payment: dict[str, Any] = {}
		if source_payment_rows:
			rebooked_payment = _rebook_amendment_payment(
				replacement_invoice_name=replacement_invoice_name,
				source_payment_rows=source_payment_rows,
				logger=logger,
			)
			rebooked_payment_entries = rebooked_payment.get("payment_entries") or []
			# Fail only when money was still owed and nothing covered it. An
			# Employee counter-paid order arrives here already settled by invoice
			# creation, so "nothing re-booked" is success — throwing on it failed
			# every Employee cash amendment.
			if (
				flt(rebooked_payment.get("outstanding_before")) > _PAYMENT_TOLERANCE
				and not rebooked_payment_entries
			):
				frappe.throw(
					_(
						"The payment on {0} could not be carried over to {1}, "
						"so the order was not changed."
					).format(invoice_id, replacement_invoice_name)
				)
			# A replacement the carried payment settles in full keeps the source's
			# method: nothing is left to collect, so the method is only the record
			# of how the money arrived. Order 17612 (Kashier Card, 480 carried into
			# `kashier - J`) came back stamped "Cash" from the POS dialog and Woo
			# outbound pushed `cod`. Woo's sync is enqueued by name after commit, so
			# it reads this corrected value. Not wrapped in a try: the savepoint
			# rolls the whole amendment back rather than leave the label wrong.
			fully_covered = (
				flt(rebooked_payment.get("outstanding_before")) - flt(rebooked_payment.get("allocated"))
			) <= _PAYMENT_TOLERANCE
			if prepaid_payment_method and fully_covered:
				stamped_method = frappe.db.get_value(
					"Sales Invoice", replacement_invoice_name, "custom_payment_method"
				)
				if str(stamped_method or "").strip() != prepaid_payment_method:
					frappe.db.set_value(
						"Sales Invoice",
						replacement_invoice_name,
						"custom_payment_method",
						prepaid_payment_method,
						update_modified=False,
					)
					try:
						import logging

						# Explicit level: servers default every logger to ERROR.
						logger.setLevel(logging.WARNING)
						logger.warning(
							"amendment_prepaid_payment_method: %s kept %r from %s "
							"(requested %r); the carried payment covers it in full.",
							replacement_invoice_name,
							prepaid_payment_method,
							invoice_id,
							stamped_method,
						)
					except Exception:
						pass
			if rebooked_payment_entries:
				# Cosmetic, so it must never be able to undo the transfer it
				# describes: this sits inside the savepoint, and an exception
				# while FORMATTING a comment would roll back a correct,
				# money-carrying amendment. Names are coerced for the same reason.
				try:
					_add_invoice_audit_comment(
						replacement_invoice_name,
						(
							f"Payment carried over from {invoice_id}: "
							f"{', '.join(str(name) for name in rebooked_payment_entries)} "
							f"(allocated {flt(rebooked_payment.get('allocated')):.2f}, "
							f"unallocated {flt(rebooked_payment.get('unallocated')):.2f}). "
							"Superseded entries: "
							f"{', '.join(str(name) for name in cancelled_payment_entries) or 'none'}."
						),
					)
				except Exception as comment_error:
					logger.warning(
						{
							"event": "invoice_amendment_payment_comment_failed",
							"replacement_invoice": replacement_invoice_name,
							"error": str(comment_error),
						}
					)

		# Not wrapped in a try, for the same reason as the payment above: an
		# approved courier cost silently dropped would settle at the territory rate.
		carried_shipping: dict[str, Any] = {}
		if carried_shipping_requests:
			carried_shipping = _attach_custom_shipping_requests(
				source_invoice_name=invoice_id,
				replacement_invoice_name=replacement_invoice_name,
				shipping_requests=carried_shipping_requests,
				source_override=source_shipping_override,
				logger=logger,
			)
			try:
				_add_invoice_audit_comment(
					replacement_invoice_name,
					(
						f"Custom shipping carried over from {invoice_id}: "
						f"{', '.join(carried_shipping.get('shipping_requests') or [])} "
						f"({carried_shipping.get('override_status') or 'no status'}, "
						f"{flt(carried_shipping.get('override')):.2f})."
					),
				)
			except Exception as comment_error:
				logger.warning(
					{
						"event": "invoice_amendment_shipping_audit_comment_failed",
						"replacement_invoice": replacement_invoice_name,
						"error": str(comment_error),
					}
				)

		if carried_partner_rows:
			_attach_unsettled_partner_transactions(
				source_invoice_name=invoice_id,
				replacement_invoice_name=replacement_invoice_name,
				partner_rows=carried_partner_rows,
				logger=logger,
			)
			# Creation puts every partner order at "In Progress"; give the replacement
			# back the prep state the cashier had left the source in.
			created_state = str(
				frappe.db.get_value("Sales Invoice", replacement_invoice_name, "custom_sales_invoice_state")
				or ""
			).strip()
			if (
				source_state_label
				and created_state.lower() != source_state_label.lower()
				and _normalize_prep_state(source_state_label) in _ALLOWED_AMENDMENT_STATES
			):
				from jarz_pos.services.delivery_handling import update_submitted_sales_invoice_fields

				update_submitted_sales_invoice_fields(
					frappe.get_doc("Sales Invoice", replacement_invoice_name),
					{"custom_sales_invoice_state": source_state_label},
				)

		if carried_trip:
			# After the shipping override and the payment are on the replacement, so
			# the trip row copies the final grand_total / shipping expense.
			_attach_delivery_trip(
				replacement_invoice_name=replacement_invoice_name,
				trip_carry=carried_trip,
				logger=logger,
			)
			try:
				_add_invoice_audit_comment(
					replacement_invoice_name,
					f"Delivery trip {carried_trip['trip']} carried over from {invoice_id}.",
				)
			except Exception as comment_error:
				logger.warning(
					{
						"event": "invoice_amendment_trip_audit_comment_failed",
						"replacement_invoice": replacement_invoice_name,
						"error": str(comment_error),
					}
				)

		_mark_source_invoice_as_amended(
			invoice_id,
			replacement_invoice_name=replacement_invoice_name,
			request_id=request_id,
			initiated_by=initiated_by,
		)
		_add_invoice_audit_comment(
			invoice_id,
			(
				f"Invoice amended by {initiated_by}. Superseded by {replacement_invoice_name}. "
				f"Request ID: {request_id}."
			),
		)
		_add_invoice_audit_comment(
			replacement_invoice_name,
			(f"Created as amendment of {invoice_id} by {initiated_by}. " f"Request ID: {request_id}."),
		)
		if large_reduction_confirmed:
			_add_invoice_audit_comment(
				replacement_invoice_name,
				(
					f"{initiated_by} confirmed cutting the order by more than half: "
					f"{source_grand_total:.2f} to {submitted_total:.2f} before delivery."
				),
			)

		# Carry operational Jarz notes forward onto the live replacement so the
		# Kanban note badge + latest-note preview survive the cancel-and-recreate
		# amendment (notes are linked to the invoice by name, which changes here).
		_carry_over_invoice_notes(
			source_invoice_name=invoice_id,
			new_invoice_name=replacement_invoice_name,
			logger=logger,
		)

		# Same reason for the transfer proof (order 22069): a receipt left on the
		# cancelled source makes a paid InstaPay order look unproven and unpaid.
		_carry_over_payment_receipts(
			source_invoice_name=invoice_id,
			new_invoice_name=replacement_invoice_name,
			rebooked_payment_entries=list(rebooked_payment.get("payment_entries") or []),
			carried_amount=flt(rebooked_payment.get("allocated")) + flt(rebooked_payment.get("unallocated")),
			logger=logger,
		)

		# H3: Repoint WooCommerce Order Map from the cancelled source to the live
		# replacement and clear the cached hash so the next inbound webhook
		# re-evaluates the order rather than skipping as "unchanged".
		if woo_order_id:
			_repoint_woocommerce_order_map(
				woo_order_id=woo_order_id,
				new_invoice_name=replacement_invoice_name,
				logger=logger,
			)

		logger.info(
			{
				"event": "invoice_amendment_completed",
				"source_invoice": invoice_id,
				"replacement_invoice": replacement_invoice_name,
				"request_id": request_id,
				"cancelled_payment_entries": cancelled_payment_entries,
				"rebooked_payment_entries": rebooked_payment.get("payment_entries") or [],
			}
		)

		# H5: Notify all open clients so kanban boards refresh without a manual
		# page reload.  Fire-and-forget: a publish failure must never abort
		# the amendment that has already succeeded.
		try:
			from jarz_pos.utils.realtime import publish_invoice_event_by_name

			publish_invoice_event_by_name(
				"jarz_pos_invoice_amended",
				{
					"source_invoice_id": invoice_id,
					"replacement_invoice_id": replacement_invoice_name,
					"request_id": request_id,
					"timestamp": frappe.utils.now(),
				},
				replacement_invoice_name or invoice_id,
			)
		except Exception as pub_exc:
			logger.warning(
				{
					"event": "invoice_amendment_realtime_publish_failed",
					"source_invoice": invoice_id,
					"replacement_invoice": replacement_invoice_name,
					"error": str(pub_exc),
				}
			)

		return _build_invoice_amendment_response(
			request_id=request_id,
			source_invoice_name=invoice_id,
			replacement_invoice_name=replacement_invoice_name,
			cancelled_payment_entries=cancelled_payment_entries,
			rebooked_payment=rebooked_payment,
			carried_shipping_requests=carried_shipping.get("shipping_requests") or [],
		)
	except Exception as exc:
		if save_point:
			frappe.db.rollback(save_point=save_point)
		# WARNING, not ERROR. sentry_sdk's LoggingIntegration files every ERROR
		# record as its own Sentry event, so this record used to open a THIRD issue
		# for a single failed amendment (this one, plus the message + exception pair
		# from invoice_creation). The failure is still recorded in full by the
		# frappe.log_error below and by the exception event raised downstream; this
		# line now rides along as a breadcrumb instead of as a duplicate issue.
		logger.warning(
			{
				"event": "invoice_amendment_failed",
				"source_invoice": invoice_id,
				"request_id": request_id,
				"error": str(exc),
			}
		)
		frappe.log_error(frappe.get_traceback(), "submit_invoice_amendment failed")
		return {"success": False, "request_id": request_id, "error": str(exc)}
	finally:
		# Release locks in reverse acquisition order (woo first, then inv).
		if woo_lock_acquired and woo_lock_key:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (woo_lock_key,))
			except Exception:
				pass
		if inv_lock_acquired:
			try:
				frappe.db.sql("SELECT RELEASE_LOCK(%s)", (inv_lock_key,))
			except Exception:
				pass


@frappe.whitelist(allow_guest=False, methods=["POST"])
def submit_invoice_amendment(
	invoice_id: str,
	cart_json: Any = None,
	customer_name: str | None = None,
	shipping_address_name: str | None = None,
	pos_profile_name: str | None = None,
	required_delivery_datetime: str | None = None,
	delivery_end_datetime: str | None = None,
	sales_partner: str | None = None,
	payment_type: str | None = None,
	pickup: bool | int | str | None = None,
	payment_method: str | None = None,
	idempotency_key: str | None = None,
	pos_profile_override: bool | int | str | None = None,
	suppress_shipping_income: bool | int | None = None,
	suppress_legacy_delivery_charges: bool | int | None = None,
	zero_shipping_override: bool | int | str | None = None,
	expected_source_grand_total: float | None = None,
	expected_source_item_count: int | None = None,
	custom_delivery_income: float | str | None = None,
	reuse_source_cart: bool | int | str | None = None,
	price_list: str | None = None,
	employee_payment: str | None = None,
	delivery_slot_explicit: bool | int | str | None = None,
	keep_source_line_pricing: bool | int | str | None = None,
	promo_codes: Any = None,
	keep_source_promo_codes: bool | int | str | None = None,
	fulfil_from_factory: bool | int | str | None = None,
	confirm_large_reduction: bool | int | str | None = None,
) -> dict[str, Any]:
	"""Supersede a submitted invoice and recreate it from the edited POS cart payload.

	``fulfil_from_factory`` (ship from factory): omitted → the replacement keeps the
	source's ``custom_fulfilment_warehouse``; ``1`` / ``0`` → the operator's choice.
	The B2B-Supply-only and manager / B2B Sales Rep checks re-run on the replacement.

	``confirm_large_reduction=1``: the operator was shown a ``suspicious_diff`` refusal
	(cart under half the order's total, ``can_confirm`` true) and said it is right.

	``promo_codes`` (JSON list): the codes the operator left applied in the edit cart,
	authoritative when sent -- ``[]`` removes the source's codes. Omitted (older apps)
	→ the source's codes are carried. Before this was declared, a code added while
	amending was dropped silently (order 20029, 2026-10-30).
	``keep_source_promo_codes=1``: the app did not have the order's codes (a draft
	restored from local storage), so ``promo_codes`` only adds to them.

	``delivery_slot_explicit``: ``1`` when the operator picked the delivery slot,
	``0`` when the POS pre-selected it, omitted by older apps. Declared and passed
	to the job as an argument, so it reaches invoice creation even if the job
	stops running in-request; keeping the order's own start is explicit anyway.

	``employee_payment`` (Employee orders only): ``"credit"`` or ``"cash"``, same
	contract as ``create_pos_invoice``. Omit it and an Employee order whose employee
	already paid into a till is recreated as cash, anything else as credit — see
	:func:`_resolve_amendment_employee_payment`. Declared here for the same reason as
	``price_list``: Frappe drops undeclared whitelisted kwargs silently.

	Pass ``reuse_source_cart`` (with no ``cart_json``) for amendments that change
	only invoice-level data — delivery income, address, slot. The cart is then
	rebuilt server-side from the persisted invoice rows, which reproduces bundles
	exactly instead of relying on the client's lossy reconstruction.

	``price_list`` is the selling price list to re-price the replacement from. Omit it
	to keep whatever override the source invoice already carries (see
	:func:`_resolve_amendment_price_list`); an order with no override is unaffected.
	The parameter has to exist in THIS signature — Frappe silently discards whitelisted
	kwargs that the function does not declare, which is how the client's ``price_list``
	was being dropped and every amended B2B order re-priced at retail.

	``keep_source_line_pricing``: omitted (older apps) or ``1`` → every kept line that
	sends no ``custom_rate_override`` inherits the source's custom price. ``0`` → the
	app carried the prices itself, and a line without one was reset to list on purpose.
	The source's promo codes, header discount and zero-shipping marker are carried
	either way (see ``services/amendment_carry.py``).
	"""
	invoice_id = (invoice_id or "").strip()
	if not invoice_id:
		return {"success": False, "error": "invoice_id is required"}
	if not cart_json and not _is_truthy_flag(reuse_source_cart):
		return {"success": False, "error": "cart_json is required"}

	source_invoice = frappe.get_doc("Sales Invoice", invoice_id)
	requested_profile = (pos_profile_name or "").strip()
	_ensure_profile_scoped_invoice_access(
		source_invoice,
		action_label="invoice amendment",
		extra_profiles=[requested_profile] if requested_profile else None,
	)

	if not cart_json:
		# A server-rebuilt cart carries no line prices of its own, whatever flag the
		# client sent, so the job must inject the source's.
		keep_source_line_pricing = None
		try:
			cart_json = json.dumps(build_amendment_cart_from_invoice(source_invoice))
		except Exception as rebuild_error:
			frappe.log_error(frappe.get_traceback(), f"Amendment cart rebuild failed for {invoice_id}")
			return {
				"success": False,
				"error": str(rebuild_error) or _("This order could not be rebuilt automatically."),
				"amendment_block_code": "cart_rebuild_failed",
			}

	zero_shipping_override_enabled = _is_truthy_flag(zero_shipping_override)
	if zero_shipping_override_enabled:
		suppress_shipping_income = True
		suppress_legacy_delivery_charges = True

	existing_replacement = _find_existing_amendment_invoice(invoice_id)
	request_id = _build_invoice_amendment_request_id(
		invoice_id=invoice_id,
		cart_json=cart_json,
		pos_profile_name=pos_profile_name,
		customer_name=customer_name,
		shipping_address_name=shipping_address_name,
		required_delivery_datetime=required_delivery_datetime
		or _derive_required_delivery_datetime(source_invoice),
		delivery_end_datetime=_amendment_delivery_end(
			source_invoice, required_delivery_datetime, delivery_end_datetime
		),
		sales_partner=sales_partner if sales_partner is not None else source_invoice.get("sales_partner"),
		payment_type=payment_type,
		pickup=pickup,
		payment_method=payment_method
		if payment_method is not None
		else source_invoice.get("custom_payment_method"),
		suppress_shipping_income=suppress_shipping_income,
		suppress_legacy_delivery_charges=suppress_legacy_delivery_charges,
		zero_shipping_override=zero_shipping_override,
		custom_delivery_income=custom_delivery_income,
		price_list=price_list,
		provided_idempotency_key=idempotency_key,
		employee_payment=employee_payment,
		promo_codes=_parse_requested_promo_codes(promo_codes),
		keep_source_promo_codes=keep_source_promo_codes,
		fulfil_from_factory=fulfil_from_factory,
	)
	if existing_replacement:
		return _build_invoice_amendment_response(
			request_id=request_id,
			source_invoice_name=invoice_id,
			replacement_invoice_name=existing_replacement,
			already_processed=True,
		)

	if int(source_invoice.get("docstatus") or 0) != 1:
		return {"success": False, "request_id": request_id, "error": "Only submitted invoices can be amended"}

	eligibility = get_invoice_amendment_eligibility(source_invoice)
	if not eligibility.get("can_amend"):
		return {
			"success": False,
			"request_id": request_id,
			"error": eligibility.get("amendment_block_reason") or _("Invoice amendment is blocked."),
			"amendment_block_code": eligibility.get("amendment_block_code"),
		}

	# F1: refuse an edit that leaves a delivery order without a pin-grade address,
	# synchronously, so the app gets a real AddressPinRequired (switch off by default).
	from jarz_pos.services.delivery_pin_requirement import assert_amendment_pin

	assert_amendment_pin(source_invoice, shipping_address_name, pickup)

	return frappe.enqueue(
		"jarz_pos.api.manager._run_invoice_amendment_job",
		queue="short",
		timeout=1200,
		now=True,
		job_id=request_id,
		invoice_id=invoice_id,
		request_id=request_id,
		cart_json=cart_json,
		customer_name=customer_name,
		shipping_address_name=shipping_address_name,
		pos_profile_name=pos_profile_name,
		required_delivery_datetime=required_delivery_datetime,
		delivery_end_datetime=delivery_end_datetime,
		sales_partner=sales_partner,
		payment_type=payment_type,
		pickup=pickup,
		payment_method=payment_method,
		initiated_by=frappe.session.user,
		pos_profile_override=pos_profile_override,
		suppress_shipping_income=suppress_shipping_income,
		suppress_legacy_delivery_charges=suppress_legacy_delivery_charges,
		zero_shipping_override=zero_shipping_override,
		expected_source_grand_total=float(expected_source_grand_total)
		if expected_source_grand_total is not None
		else None,
		expected_source_item_count=int(expected_source_item_count)
		if expected_source_item_count is not None
		else None,
		custom_delivery_income=custom_delivery_income,
		price_list=price_list,
		employee_payment=employee_payment,
		delivery_slot_explicit=delivery_slot_explicit,
		keep_source_line_pricing=keep_source_line_pricing,
		promo_codes=promo_codes,
		keep_source_promo_codes=keep_source_promo_codes,
		# Only when the app sent it: an amendment that never mentions the switch
		# keeps exactly the job call it had before the switch existed.
		**({"fulfil_from_factory": fulfil_from_factory} if fulfil_from_factory is not None else {}),
		**(
			{"confirm_large_reduction": confirm_large_reduction}
			if confirm_large_reduction is not None
			else {}
		),
	)


def _get_invoice_warehouse_mismatches(inv: Any, expected_warehouse: str) -> list[dict[str, str]]:
	"""Return stock rows whose warehouse no longer matches the operational branch."""
	mismatches: list[dict[str, str]] = []
	for row in _get_transfer_stock_rows(inv):
		row_warehouse = str(getattr(row, "warehouse", "") or "").strip()
		if row_warehouse != expected_warehouse:
			mismatches.append(
				{
					"row_name": str(getattr(row, "name", "") or "").strip(),
					"item_code": str(getattr(row, "item_code", "") or "").strip(),
					"warehouse": row_warehouse or "blank",
				}
			)
	return mismatches


def _is_truthy_flag(value: bool | int | str | None) -> bool:
	"""Normalize common truthy flag inputs from whitelisted method arguments."""
	if isinstance(value, bool):
		return value
	return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


def _resolve_amendment_fulfil_from_factory(source_invoice: Any, requested: bool | int | str | None) -> bool:
	"""Ship-from-factory for the replacement invoice.

	An explicit ``1`` / ``0`` is the operator's choice on the edit screen and wins.
	A missing value (the kanban "set delivery income" amendment, an older app)
	keeps the source's: an order promised from the factory must not quietly start
	drawing on a branch because someone changed its address.
	"""
	if requested is not None and str(requested).strip() != "":
		return _is_truthy_flag(requested)
	return bool(_factory_fulfilment.invoice_factory_warehouse(source_invoice))


def _resolve_amendment_pickup(source_invoice: Any, pickup: bool | int | str | None) -> bool:
	"""Pickup mode for the replacement invoice.

	An explicit ``pickup`` (1 or 0) is the operator's choice on the edit screen and
	wins. Only a missing value (an app too old to send 0) inherits the source's flag.
	Until 2026-11-19 the source flag was OR-ed in unconditionally, so a pickup order
	could never be edited back to delivery: order 22088 was re-submitted twice as
	delivery and stayed pickup both times, with its 50 EGP fee suppressed.
	"""
	if pickup is None or (isinstance(pickup, str) and not pickup.strip()):
		return _is_truthy_flag(source_invoice.get("custom_is_pickup"))
	return _is_truthy_flag(pickup)


def _publish_invoice_reassignment_refresh(
	invoice: Any,
	*,
	old_branch: str | None,
	new_branch: str,
	old_state: str | None,
	new_state: str,
) -> None:
	"""Broadcast a board-refresh event for cross-session Kanban convergence."""
	invoice_summary = {
		"name": getattr(invoice, "name", None),
		"customer": invoice.get("customer"),
		"customer_name": invoice.get("customer_name"),
		"grand_total": invoice.get("grand_total"),
		"status": invoice.get("status"),
		"posting_date": str(invoice.get("posting_date")) if invoice.get("posting_date") else None,
		"posting_time": str(invoice.get("posting_time")) if invoice.get("posting_time") else None,
		"pos_profile": invoice.get("pos_profile"),
		"kanban_profile": new_branch,
	}
	payload = {
		"event": "invoice_reassigned",
		"invoice_id": getattr(invoice, "name", None),
		"old_profile": old_branch,
		"new_profile": new_branch,
		"old_state": old_state,
		"new_state": new_state,
		"old_state_key": None,
		"new_state_key": _state_key(new_state),
		"pos_profile": invoice.get("pos_profile"),
		"kanban_profile": new_branch,
		"acceptance_status": invoice.get("custom_acceptance_status"),
		"updated_by": frappe.session.user,
		"timestamp": frappe.utils.now(),
		"force_refresh": True,
		"invoice": invoice_summary,
	}
	try:
		# A transfer needs both sides to redraw: the branch losing the order has
		# to drop the card, the branch receiving it has to show it.
		both_branches = [b for b in (old_branch, new_branch) if b]
		publish_to_branches(WS_EVENTS.INVOICE_STATE_CHANGE, payload, both_branches)
		publish_to_branches(WS_EVENTS.KANBAN_UPDATE, payload, both_branches)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"Invoice reassignment realtime publish failed for {getattr(invoice, 'name', None)}",
		)


@frappe.whitelist(allow_guest=False)
def get_transfer_target_branches() -> dict[str, Any]:
	"""Return all enabled POS Profiles as transfer targets for any staff user.

	Transfer targets are intentionally NOT scoped to the user's assigned POS
	Profiles: staff must be able to push an order to any enabled branch. The
	source-side restriction (a user may only transfer orders that belong to
	their own assigned profile) is enforced separately in update_invoice_branch
	via _ensure_profile_scoped_invoice_access.

	The Factory Desk is never offered as a target: whoever physically holds the
	jars owns the card, and a branch order's jars are on the branch's shelf
	(feature factory-desk).
	"""
	from jarz_pos.utils.branches import exclude_desks

	profiles = exclude_desks(frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name") or [])
	return {
		"success": True,
		"branches": [{"name": profile, "title": profile} for profile in profiles],
	}


@frappe.whitelist(allow_guest=False)
def get_manager_dashboard_summary(company: str | None = None) -> dict[str, Any]:
	"""Return accessible branches (POS Profiles) and their cash balances.

	Args:
	    company: Optional company filter. If omitted, uses the single company of latest POS invoice or the user's default company.
	Returns:
	    { success, branches: [ { name, title, cash_account, balance } ], total_balance }
	"""
	_ensure_manager_dashboard_access()
	profiles = _current_user_allowed_profiles()
	if not profiles:
		return {
			"success": True,
			"branches": [],
			"total_balance": 0.0,
			"notice_code": "no_branch_assigned",
			"notice": _(
				"You are not assigned to any branch (POS Profile). Ask an "
				"administrator to add you to the branches you manage."
			),
		}

	# The Factory Desk has no cash account of its own since 7bee5be: its profile
	# resolves to the company's regular cash account, so a desk row would show
	# (and add to the total) the whole company's cash. Branches only here
	# (feature factory-desk).
	from jarz_pos.utils.branches import exclude_desks

	profiles = exclude_desks(profiles)

	# Try to get company if not given
	if not company:
		try:
			# Latest POS SI company
			row = frappe.get_all(
				"Sales Invoice", filters={"is_pos": 1}, fields=["company"], order_by="creation desc", limit=1
			)
			if row:
				company = row[0]["company"]
		except Exception:
			company = None
	balances: list[dict[str, Any]] = []
	total = 0.0
	for p in profiles:
		try:
			cash_acc = get_pos_cash_account(p, company) if company else None
			bal = 0.0
			if cash_acc and get_balance_on:
				try:
					bal = float(
						get_balance_on(account=cash_acc, date=frappe.utils.nowdate(), company=company)
					)  # type: ignore
				except Exception:
					bal = 0.0
			balances.append(
				{
					"name": p,
					"title": p,
					"cash_account": cash_acc,
					"balance": bal,
				}
			)
			total += bal
		except Exception:
			balances.append({"name": p, "title": p, "cash_account": None, "balance": 0.0})

	# Cash still out with couriers: the same net figure the Shift Monitor
	# shows (unsettled Courier Transactions, amount minus the courier's
	# shipping), per branch. Additive fields — an older client ignores them.
	courier_by_profile: dict[str, float] = {}
	courier_total = 0.0
	try:
		from jarz_pos.services.courier_carry import get_carried_balances

		carried = get_carried_balances(list(profiles))
		for group in carried.get("couriers") or []:
			prof = str(group.get("pos_profile") or "")
			courier_by_profile[prof] = flt(courier_by_profile.get(prof, 0.0) + flt(group.get("net_balance")))
		courier_total = flt(carried.get("total_net_balance"))
	except Exception:
		courier_by_profile, courier_total = {}, 0.0
	for row in balances:
		courier_bal = flt(courier_by_profile.get(row["name"], 0.0))
		row["courier_balance"] = courier_bal
		row["combined_balance"] = flt(flt(row.get("balance")) + courier_bal)

	# Today's orders that have not gone out yet, as they will settle with the
	# payment method already on them (cash in, courier fee out). Additive too.
	try:
		from jarz_pos.services.branch_cash_projection import project_today_cash

		projected = project_today_cash([row["name"] for row in balances])
	except Exception:
		frappe.log_error(frappe.get_traceback(), "manager dashboard: today's cash projection")
		projected = {}
	today_total = 0.0
	for row in balances:
		proj = projected.get(row["name"]) or {}
		today_net = flt(proj.get("net"))
		row["today_pending_orders"] = int(proj.get("orders") or 0)
		row["today_pending_cash_in"] = flt(proj.get("cash_in"))
		row["today_pending_courier_fees"] = flt(proj.get("courier_fees"))
		row["today_pending_net"] = today_net
		row["expected_end_of_day"] = flt(flt(row["combined_balance"]) + today_net)
		today_total += today_net

	return {
		"success": True,
		"branches": balances,
		"total_balance": total,
		"total_courier_balance": courier_total,
		"total_combined_balance": flt(total + courier_total),
		"total_today_pending_net": flt(today_total),
		"total_expected_end_of_day": flt(total + courier_total + today_total),
	}


@frappe.whitelist(allow_guest=False)
def get_pos_shift_monitor(
	from_date: str | None = None,
	to_date: str | None = None,
	pos_profile: str | None = None,
	status: str | None = None,
) -> dict[str, Any]:
	_ensure_shift_monitor_access()

	start_date = _coerce_shift_monitor_date(from_date, nowdate())
	end_date = _coerce_shift_monitor_date(to_date, nowdate())
	if start_date > end_date:
		frappe.throw(_("From date cannot be later than To date"))

	status_filter = _normalize_shift_monitor_status(status)
	# `accessible_profiles` drives the filter picker; `profiles` narrows the query.
	accessible_profiles = _current_user_shift_monitor_profiles()
	profiles = list(accessible_profiles)
	selected_profile = str(pos_profile or "").strip()
	if selected_profile:
		if selected_profile not in accessible_profiles:
			return {
				"success": True,
				"summary": {
					"open_count": 0,
					"closed_count": 0,
					"discrepancy_count": 0,
					"discrepancy_total": 0.0,
					"carried_out_count": 0,
					"carried_out_total": 0.0,
				},
				"courier_outstanding": {
					"couriers": [],
					"total_net_balance": 0.0,
					"transaction_count": 0,
					"carried_count": 0,
					"oldest_days_outstanding": 0,
				},
				"profiles": [{"name": profile, "title": profile} for profile in accessible_profiles],
				"shifts": [],
			}
		profiles = [selected_profile]

	if not profiles:
		return {
			"success": True,
			"summary": {
				"open_count": 0,
				"closed_count": 0,
				"discrepancy_count": 0,
				"discrepancy_total": 0.0,
				"carried_out_count": 0,
				"carried_out_total": 0.0,
			},
			"courier_outstanding": {
				"couriers": [],
				"total_net_balance": 0.0,
				"transaction_count": 0,
				"carried_count": 0,
				"oldest_days_outstanding": 0,
			},
			"profiles": [],
			"shifts": [],
			"notice_code": "no_branch_assigned",
			"notice": _(
				"You are not assigned to any branch (POS Profile). Ask an "
				"administrator to add you to the branches you manage."
			),
		}

	openings = frappe.get_all(
		"POS Opening Entry",
		filters={
			"docstatus": 1,
			"pos_profile": ["in", profiles],
			"period_start_date": [
				"between",
				[f"{start_date} 00:00:00", f"{end_date} 23:59:59"],
			],
		},
		fields=["name", "period_start_date", "period_end_date"],
		order_by="period_start_date desc, modified desc",
		limit=1000,
	)

	user_cache: dict[str, dict[str, str | None]] = {}
	rows: list[dict[str, Any]] = []
	discrepancy_total = 0.0
	discrepancy_count = 0
	open_count = 0
	closed_count = 0
	carried_out_total = 0.0
	carried_out_count = 0

	from jarz_pos.services.courier_carry import (
		get_carried_balances,
		get_shift_carry_stats_bulk,
	)

	courier_outstanding = get_carried_balances(profiles)
	carry_stats = get_shift_carry_stats_bulk([dict(row) for row in openings])

	for row in openings:
		opening = frappe.get_doc("POS Opening Entry", row["name"])
		payload = _build_shift_monitor_row(
			opening,
			user_cache=user_cache,
			carry=carry_stats.get(row["name"]),
		)
		if status_filter != "all" and payload["shift_status"] != status_filter:
			continue

		if payload["shift_status"] == "open":
			open_count += 1
		else:
			closed_count += 1

		difference_amount = flt(payload.get("difference_amount") or 0)
		if difference_amount != 0:
			discrepancy_count += 1
			discrepancy_total += difference_amount

		if int(payload.get("carried_out_count") or 0):
			carried_out_count += int(payload["carried_out_count"])
			carried_out_total += flt(payload.get("carried_out_amount") or 0)

		rows.append(payload)

	return {
		"success": True,
		"summary": {
			"open_count": open_count,
			"closed_count": closed_count,
			"discrepancy_count": discrepancy_count,
			"discrepancy_total": flt(discrepancy_total, 2),
			"carried_out_count": carried_out_count,
			"carried_out_total": flt(carried_out_total, 2),
		},
		# Money still with couriers RIGHT NOW, across every branch this user
		# monitors — deliberately not filtered by the date range, because the
		# question "who is holding our cash" is never about last week.
		"courier_outstanding": courier_outstanding,
		"filters": {
			"from_date": str(start_date),
			"to_date": str(end_date),
			"status": status_filter,
			"pos_profile": selected_profile or None,
		},
		# Filter options are every branch this user may monitor — not the
		# narrowed query set, which would collapse to the current selection.
		"profiles": [{"name": profile, "title": profile} for profile in accessible_profiles],
		"shifts": rows,
	}


@frappe.whitelist(allow_guest=False)
def get_manager_orders(
	branch: str | None = None,
	state: str | None = None,
	limit: int = 200,
	start: int = 0,
	channel: str | None = None,
) -> dict[str, Any]:
	"""Return a recent feed of POS invoices for selected branch or for all accessible branches.

	Args:
	  branch: POS Profile name; when omitted or 'all', includes all accessible profiles.
	  limit: Max invoices to return (default 200).
	  start: Offset for "load more" paging (default 0).
	  channel: ``b2c`` / ``b2b`` / omitted or ``all``.  Same purpose map as the
	    revenue dashboard (``financial_report.channel_for_purpose``): B2B is
	    ``B2B Supply``; B2C is every consumer order, so staff and sample orders
	    show under neither filter, only under All.
	Returns:
	  { success, invoices: [ ... ], has_more }
	"""
	_ensure_manager_dashboard_access()
	limit = max(1, min(int(limit or 200), 500))
	start = max(0, cint(start))
	channel = (channel or "").strip().lower()
	allowed = _current_user_allowed_profiles()
	if not allowed:
		# Passing the role gate but owning no branch used to return a bare empty
		# feed, which reads as "no orders today" rather than "you were never
		# added to a branch".
		return {
			"success": True,
			"invoices": [],
			"notice_code": "no_branch_assigned",
			"notice": _(
				"You are not assigned to any branch (POS Profile). Ask an "
				"administrator to add you to the branches you manage."
			),
		}

	profiles = allowed
	if branch and branch.lower() != "all":
		if branch in allowed:
			profiles = [branch]
		else:
			# No access to requested branch
			return {"success": True, "invoices": []}

	# Prefer filtering by custom_kanban_profile; fallback to pos_profile
	try:
		si_meta = frappe.get_meta("Sales Invoice")
		branch_filter_field = (
			"custom_kanban_profile" if si_meta.get_field("custom_kanban_profile") else "pos_profile"
		)
	except Exception:
		branch_filter_field = "pos_profile"

	fields = [
		"name",
		"customer",
		"customer_name",
		"posting_date",
		"posting_time",
		"grand_total",
		"net_total",
		"status",
		branch_filter_field,
		"custom_sales_invoice_state",
		"sales_invoice_state",
		"woo_order_id",
		"custom_order_purpose",
	]
	# Build filters
	filters: dict[str, Any] = {
		branch_filter_field: ["in", profiles],
		"docstatus": 1,
		"is_pos": 1,
	}
	# A list, so the purpose field can carry two conditions for B2C.
	extra_filters: list[list[Any]] = []
	if channel == "b2b":
		extra_filters.append(["custom_order_purpose", "=", "B2B Supply"])
	elif channel == "b2c":
		# Frappe wraps "not in" / "not like" in IFNULL, so legacy blank
		# purposes (consumer orders) stay in.
		extra_filters.append(["custom_order_purpose", "not in", ["B2B Supply", "Employee"]])
		extra_filters.append(["custom_order_purpose", "not like", "Sample%"])
	# Optional state filter
	try:
		state_field = (
			"custom_sales_invoice_state"
			if frappe.get_meta("Sales Invoice").get_field("custom_sales_invoice_state")
			else (
				"sales_invoice_state"
				if frappe.get_meta("Sales Invoice").get_field("sales_invoice_state")
				else None
			)
		)
	except Exception:
		state_field = None
	if state and state.lower() != "all" and state_field:
		# Map to canonical case from options (case-insensitive)
		try:
			options = _get_state_field_options()
			match = next((opt for opt in options if opt.lower() == state.lower()), None)
			canonical = match or state
		except Exception:
			canonical = state
		filters[state_field] = canonical

	rows = frappe.get_all(
		"Sales Invoice",
		filters=[[k, *(v if isinstance(v, list) else ["=", v])] for k, v in filters.items()] + extra_filters,
		fields=fields,
		# ``name`` breaks ties so a page boundary never repeats or skips an
		# order posted in the same second.
		order_by="posting_date desc, posting_time desc, name desc",
		limit_start=start,
		# One extra row says whether there is another page without a COUNT.
		limit_page_length=limit + 1,
	)
	has_more = len(rows) > limit
	rows = rows[:limit]
	# Normalize payload
	invs: list[dict[str, Any]] = []
	_woo_fallback = get_woo_order_ids(
		[r.get("name") for r in rows if normalize_woo_order_id(r.get("woo_order_id")) is None]
	)
	for r in rows:
		invs.append(
			{
				"name": r.get("name"),
				"woo_order_id": normalize_woo_order_id(r.get("woo_order_id"))
				or _woo_fallback.get(r.get("name")),
				"customer": r.get("customer"),
				"customer_name": r.get("customer_name") or r.get("customer"),
				"posting_date": str(r.get("posting_date")),
				"posting_time": str(r.get("posting_time")),
				"grand_total": float(r.get("grand_total") or 0),
				"net_total": float(r.get("net_total") or 0),
				"status": r.get("custom_sales_invoice_state")
				or r.get("sales_invoice_state")
				or r.get("status"),
				"branch": r.get(branch_filter_field),
				"order_purpose": r.get("custom_order_purpose") or "",
			}
		)
	return {"success": True, "invoices": invs, "has_more": has_more}


@frappe.whitelist(allow_guest=False)
def get_manager_states() -> dict[str, Any]:
	"""Return available Sales Invoice states (same list used by Kanban columns)."""
	_ensure_manager_dashboard_access()
	try:
		states = _get_state_field_options()
		return {"success": True, "states": states}
	except Exception as e:
		return {"success": False, "error": str(e), "states": []}


# ---------------------------------------------------------------------------
# Employee ledger — cash advances + unpaid Employee-purpose orders
# ---------------------------------------------------------------------------
# Two unrelated things are "money one employee owes the company":
#
#   1. an HRMS ``Employee Advance`` — party is the Employee, and
#   2. an Employee-purpose POS order — party is the Customer.
#
# Employee orders are settled ON THE EMPLOYEE'S ACCOUNT: the invoice is
# submitted and deliberately left as an unpaid receivable instead of being paid
# at the till. So the two live in different party spaces yet add up to a single
# per-person balance, and a manager chasing somebody needs that one number.
# ``jarz_pos.utils.employee_link`` owns the Customer <-> Employee join; this
# section owns the money.

#: How far back the ledger looks when the caller passes no dates.
#:
#: The shift monitor defaults to *today* because a shift IS a one-day object. A
#: balance is not. An advance taken six weeks ago and still unsettled is exactly
#: the row a manager opens this screen to find, and a one-day default would hide
#: it behind a reassuringly empty table. 90 days spans the month-end settlement
#: cycle roughly three times, so nothing routine falls out of the window.
_EMPLOYEE_LEDGER_DEFAULT_DAYS = 90

#: Advance statuses that can still carry a balance. Mirrors HRMS's own
#: ``get_employee_advance_balance`` (hrms/api/__init__.py): "Claimed" and
#: "Returned" advances are fully settled and would only add noise.
_EMPLOYEE_ADVANCE_OPEN_STATUSES = ["Paid", "Partially Paid", "Unpaid"]


def _log_employee_ledger_error(summary: str) -> None:
	"""Log a ledger failure without ever *becoming* the failure.

	``frappe.log_error`` writes an Error Log row, so it can itself raise (read-only
	replica, disk full, the DocType missing mid-migrate). Called from an ``except``
	block that would turn a degraded section into a 500, so it is wrapped.
	"""
	try:
		frappe.log_error(frappe.get_traceback(), summary)
	except Exception:
		pass


def _employee_ledger_currency() -> str:
	"""Presentation currency for the ledger totals.

	Every amount summed here is company-currency (advances and invoices are both
	posted in it), so one currency label for the whole payload is honest. Falls
	back to EGP the way ``setup/b2b_master_data._default_currency`` does.
	"""
	try:
		company = frappe.defaults.get_global_default("company")
		if company:
			currency = frappe.get_cached_value("Company", company, "default_currency")
			if currency:
				return str(currency)
	except Exception:
		pass
	return "EGP"


def _employee_ledger_branch_field() -> str:
	"""Sales Invoice field that carries the operational branch.

	Same resolution ``get_manager_orders`` uses: ``custom_kanban_profile`` is the
	branch an order currently belongs to (it moves on transfer), ``pos_profile``
	is where it was created and is read-only after submit.
	"""
	try:
		meta = frappe.get_meta("Sales Invoice")
		return "custom_kanban_profile" if meta.get_field("custom_kanban_profile") else "pos_profile"
	except Exception:
		return "pos_profile"


def _employee_ledger_state_field() -> str | None:
	"""Sales Invoice field holding the Kanban state, or None when absent."""
	try:
		meta = frappe.get_meta("Sales Invoice")
		if meta.get_field("custom_sales_invoice_state"):
			return "custom_sales_invoice_state"
		if meta.get_field("sales_invoice_state"):
			return "sales_invoice_state"
	except Exception:
		pass
	return None


def _employee_ledger_employee_meta(employee_ids: list[str]) -> dict[str, dict[str, str]]:
	"""``employee -> {employee_name, branch, user}`` for the ids in play.

	One bulk read rather than a lookup per row. Deliberately NOT filtered on
	``status="Active"``: a resigned employee who still owes money must keep
	appearing, otherwise the balance silently leaves the report the day HR marks
	them left — which is the day chasing it actually matters.
	"""
	wanted = sorted({str(e or "").strip() for e in employee_ids if str(e or "").strip()})
	if not wanted:
		return {}
	try:
		rows = (
			frappe.get_all(
				"Employee",
				filters={"name": ["in", wanted]},
				fields=["name", "employee_name", "branch", "user_id"],
				limit_page_length=0,
			)
			or []
		)
		return {
			row["name"]: {
				"employee_name": str(row.get("employee_name") or row["name"]),
				"branch": str(row.get("branch") or ""),
				"user": str(row.get("user_id") or ""),
			}
			for row in rows
		}
	except Exception:
		_log_employee_ledger_error("Employee ledger: bulk Employee read failed")

	# Degraded path: at least label the rows, so the money stays attributable.
	try:
		from jarz_pos.utils.employee_link import employee_display_names

		return {
			emp: {"employee_name": name, "branch": "", "user": ""}
			for emp, name in (employee_display_names(wanted) or {}).items()
		}
	except Exception:
		return {}


def _employee_ledger_delivery_notes(invoice_names: list[str]) -> dict[str, str]:
	"""``invoice -> submitted Delivery Note`` in one query.

	``_find_submitted_delivery_notes`` answers for a single invoice; the ledger
	lists hundreds, so it would be that many round trips. When an invoice has
	several notes the first by name is reported — the column is a "was it
	dispatched" hint, not an exhaustive list.
	"""
	wanted = [n for n in invoice_names if n]
	if not wanted:
		return {}
	try:
		rows = (
			frappe.get_all(
				"Delivery Note Item",
				filters={"against_sales_invoice": ["in", wanted], "docstatus": 1},
				fields=["parent", "against_sales_invoice"],
				limit_page_length=0,
			)
			or []
		)
	except Exception:
		_log_employee_ledger_error("Employee ledger: Delivery Note lookup failed")
		return {}
	mapping: dict[str, str] = {}
	for row in rows:
		invoice = str(row.get("against_sales_invoice") or "")
		note = str(row.get("parent") or "")
		if not invoice or not note:
			continue
		current = mapping.get(invoice)
		if current is None or note < current:
			mapping[invoice] = note
	return mapping


def _employee_ledger_bucket(
	people: dict[str, dict[str, Any]],
	*,
	key: str,
	employee: str = "",
	employee_name: str = "",
	customer: str = "",
	user: str = "",
	branch: str = "",
) -> dict[str, Any]:
	"""Get-or-create the per-person rollup row addressed by ``key``.

	The two passes know different things — the advances pass knows the employee's
	branch and login, the orders pass knows their Customer — so later passes fill
	blanks but never overwrite a value that is already known.
	"""
	row = people.get(key)
	if row is None:
		row = {
			"employee": employee,
			"employee_name": employee_name,
			"user": user,
			"branch": branch,
			"customer": customer,
			"advance_outstanding": 0.0,
			"order_outstanding": 0.0,
			"total_outstanding": 0.0,
			"advance_count": 0,
			"order_count": 0,
		}
		people[key] = row
		return row
	for field, value in (
		("employee", employee),
		("employee_name", employee_name),
		("user", user),
		("branch", branch),
		("customer", customer),
	):
		if value and not row.get(field):
			row[field] = value
	return row


def _empty_employee_ledger(
	*,
	filters: dict[str, Any],
	currency: str,
	hrms: bool,
	notice_code: str | None = None,
	notice: str | None = None,
) -> dict[str, Any]:
	"""The ledger payload with every section empty and every total zeroed.

	Same keys as a populated response so the client never branches on shape —
	only ``notice_code`` tells it *why* it is empty.
	"""
	payload: dict[str, Any] = {
		"success": True,
		"hrms_available": hrms,
		"filters": filters,
		"summary": {
			"advance_outstanding": 0.0,
			"order_outstanding": 0.0,
			"total_outstanding": 0.0,
			"advance_count": 0,
			"order_count": 0,
			"employee_count": 0,
			"currency": currency,
			# Always present, even here, so the client can label the figure the
			# same way on every response instead of special-casing empty states.
			"outstanding_is_all_time": True,
		},
		"employees": [],
		"advances": [],
		"orders": [],
	}
	if notice_code:
		payload["notice_code"] = notice_code
		payload["notice"] = notice
	return payload


def _employee_ledger_advance_rows(
	start_date: Any,
	end_date: Any,
	selected_employee: str,
	limit: int,
) -> tuple:
	"""Submitted, not-yet-settled Employee Advances in the window.

	Returns ``(rows, truncated)``. Every failure degrades to ``([], False)``:
	HRMS is not a ``required_app`` of this bench, so an absent or half-migrated
	Employee Advance table must leave the orders half of the ledger working.
	"""
	filters: dict[str, Any] = {
		"docstatus": 1,
		# Fully claimed / returned advances carry no balance and are history.
		"status": ["in", _EMPLOYEE_ADVANCE_OPEN_STATUSES],
		"posting_date": ["between", [f"{start_date} 00:00:00", f"{end_date} 23:59:59"]],
	}
	if selected_employee:
		filters["employee"] = selected_employee
	try:
		rows = (
			frappe.get_all(
				"Employee Advance",
				filters=filters,
				fields=[
					"name",
					"employee",
					"employee_name",
					"posting_date",
					"advance_amount",
					"paid_amount",
					"claimed_amount",
					"return_amount",
					"status",
					"purpose",
					"advance_account",
					"currency",
				],
				order_by="posting_date desc, modified desc",
				# +1 so truncation is detectable instead of guessed from a full page.
				limit_page_length=limit + 1,
			)
			or []
		)
	except Exception:
		_log_employee_ledger_error("Employee ledger: Employee Advance query failed")
		return [], False
	return rows[:limit], len(rows) > limit


def _employee_ledger_order_rows(
	start_date: Any,
	end_date: Any,
	profiles: list[str],
	customers: list[str] | None,
	limit: int,
	branch_field: str,
	state_field: str | None,
) -> tuple:
	"""Submitted Employee-purpose Sales Invoices in the window, branch-scoped.

	Returns ``(rows, truncated)``. ``customers`` is ``None`` when no employee
	filter is active; an empty list means "the requested employee maps to no
	Customer", which is a real empty result rather than an unfiltered query.

	Credit notes (``is_return``) are deliberately NOT excluded: a returned staff
	order carries a negative grand total and a negative outstanding, so leaving it
	in is what makes the balance drop when the goods come back.
	"""
	from jarz_pos.utils.employee_link import EMPLOYEE_ORDER_PURPOSE

	if customers is not None and not customers:
		return [], False
	try:
		if not frappe.get_meta("Sales Invoice").get_field("custom_order_purpose"):
			# Pre-fixture bench: the purpose field is not there yet, so no order
			# can be flagged as staff. Empty is correct; filtering would raise.
			return [], False
	except Exception:
		return [], False

	filters: dict[str, Any] = {
		"docstatus": 1,
		"custom_order_purpose": EMPLOYEE_ORDER_PURPOSE,
		"posting_date": ["between", [f"{start_date} 00:00:00", f"{end_date} 23:59:59"]],
		branch_field: ["in", profiles],
	}
	if customers is not None:
		filters["customer"] = ["in", customers]

	fields = [
		"name",
		"customer",
		"customer_name",
		"posting_date",
		"grand_total",
		"outstanding_amount",
		"status",
		branch_field,
	]
	if state_field:
		fields.append(state_field)

	try:
		rows = (
			frappe.get_all(
				"Sales Invoice",
				filters=filters,
				fields=fields,
				order_by="posting_date desc, modified desc",
				limit_page_length=limit + 1,
			)
			or []
		)
	except Exception:
		_log_employee_ledger_error("Employee ledger: Sales Invoice query failed")
		return [], False
	return rows[:limit], len(rows) > limit


def _employee_ledger_advance_out_of_branch(
	employee_branch: str,
	known_pos_profiles: set,
	allowed_profiles: set,
) -> bool:
	"""True when an advance belongs to a branch this user does not manage.

	``Employee Advance`` carries no POS Profile, so the employee's own HR branch
	is the only attribution available — and it is blank for most staff here. An
	advance is therefore excluded ONLY when its branch actually names a POS
	Profile the caller does not run; blank or non-POS branches stay visible.

	Shared by the listing pass and the balance pass on purpose: two copies of
	this rule would eventually disagree about whose money a manager can see.
	"""
	if not employee_branch:
		return False
	if employee_branch not in known_pos_profiles:
		return False
	return employee_branch not in allowed_profiles


def _employee_ledger_open_advance_rows(selected_employee: str) -> list[dict[str, Any]]:
	"""EVERY unsettled Employee Advance. No date filter, no row cap.

	This feeds the *balance*, and a balance has no window. An advance taken in
	January and never settled is precisely the row a manager opens this screen
	to find; filtering it by ``posting_date`` would drop it from a figure the
	client labels "total outstanding" — and the older and more delinquent the
	debt, the more certainly it would vanish.

	Uncapped for the same reason: truncating a list loses rows, truncating a
	balance states the wrong amount of money. The set is inherently small (only
	advances still in an open status) and only the fields the rollup needs are
	selected — the sum itself is done in Python, because ERPNext v16 rejects SQL
	functions in ``SELECT``.
	"""
	filters: dict[str, Any] = {
		"docstatus": 1,
		"status": ["in", _EMPLOYEE_ADVANCE_OPEN_STATUSES],
	}
	if selected_employee:
		filters["employee"] = selected_employee
	try:
		return (
			frappe.get_all(
				"Employee Advance",
				filters=filters,
				fields=[
					"employee",
					"employee_name",
					"paid_amount",
					"claimed_amount",
					"return_amount",
				],
				limit_page_length=0,
			)
			or []
		)
	except Exception:
		_log_employee_ledger_error("Employee ledger: open Employee Advance query failed")
		return []


def _employee_ledger_open_order_rows(
	profiles: list[str],
	customers: list[str] | None,
	branch_field: str,
) -> list[dict[str, Any]]:
	"""EVERY employee-purpose invoice still carrying an outstanding amount.

	All-time, uncapped, for the reasons in :func:`_employee_ledger_open_advance_rows`.
	A staff order unpaid since March is the whole point of the screen.

	Branch scoping still applies: "all-time" widens the DATE range, never the set
	of people whose money this user may see. Credit notes are included — their
	negative outstanding is what makes a returned order reduce the balance.
	"""
	from jarz_pos.utils.employee_link import EMPLOYEE_ORDER_PURPOSE

	if customers is not None and not customers:
		return []
	try:
		if not frappe.get_meta("Sales Invoice").get_field("custom_order_purpose"):
			return []
	except Exception:
		return []

	filters: dict[str, Any] = {
		"docstatus": 1,
		"custom_order_purpose": EMPLOYEE_ORDER_PURPOSE,
		branch_field: ["in", profiles],
		# Paid staff orders are history, not debt. Excluding them in SQL keeps
		# this query proportional to what is actually owed.
		"outstanding_amount": ["!=", 0],
	}
	if customers is not None:
		filters["customer"] = ["in", customers]

	try:
		return (
			frappe.get_all(
				"Sales Invoice",
				filters=filters,
				fields=["customer", "customer_name", "outstanding_amount"],
				limit_page_length=0,
			)
			or []
		)
	except Exception:
		_log_employee_ledger_error("Employee ledger: open Sales Invoice query failed")
		return []


@frappe.whitelist(allow_guest=False)
def get_employee_ledger(
	from_date: str | None = None,
	to_date: str | None = None,
	branch: str | None = None,
	employee: str | None = None,
	limit: int | str | None = 200,
) -> dict[str, Any]:
	"""What each employee owes the company, advances and staff orders together.

	**THE DATE WINDOW DESCRIBES ACTIVITY. IT NEVER LIMITS THE BALANCE.**

	Read that twice before changing anything here, because collapsing the two
	back into one filtered query is a very natural "simplification" and it
	silently breaks the only number on the screen that matters:

	* ``advances`` and ``orders`` are the ROWS LISTED, and they honour
	  ``from_date`` / ``to_date``. This is the activity feed.
	* ``summary.*_outstanding`` and ``employees[].*_outstanding`` are the
	  BALANCE, computed over EVERY open item regardless of date. An advance
	  taken in January, or a staff order unpaid since March, is exactly the debt
	  a manager is hunting for — and under a windowed total it would contribute
	  nothing while the client still labelled the figure "total outstanding".
	  The older and more delinquent the debt, the more certainly it would
	  disappear. ``summary.outstanding_is_all_time`` is always ``True`` so the
	  client can say so out loud.

	A consequence, and it is correct: somebody can appear in ``employees`` with a
	real balance and an EMPTY advances/orders list, because all their activity
	predates the window. The rollup is driven by what is owed, not by what is
	listed. The reverse also holds — somebody whose only activity in the window
	was a paid order appears with a zero balance.

	Two sources, one balance per person:

	* **Advances** — submitted ``Employee Advance`` rows whose status still allows
	  a balance. ``balance = paid_amount - (claimed_amount + return_amount)``,
	  exactly as HRMS computes it in ``get_employee_advance_balance``. An advance
	  that was approved but not yet disbursed (``Unpaid``, ``paid_amount`` 0) is
	  listed for visibility and contributes 0 — nothing has left the company yet.
	* **Orders** — submitted Sales Invoices with ``custom_order_purpose =
	  "Employee"``. Only ``outstanding_amount`` feeds the balance, which is the
	  whole point of the design: a staff order settled at the till contributes 0
	  while still appearing in ``orders`` as history, and one settled *on the
	  employee's account* stays an unpaid receivable and shows up as debt.

	Dates default to the **last 90 days**, NOT to today like the shift monitor.
	A shift is a one-day object; an activity feed is not. Both listed sections
	are capped at ``limit`` rows (200 by default, 500 max); if either is
	truncated the payload says so via ``notice_code = "results_truncated"``
	rather than dropping rows quietly. The all-time balance queries are
	deliberately UNCAPPED — truncating a list loses rows, truncating a balance
	states the wrong amount of money.

	Branch scoping is not symmetric, because the two sources are not:

	* Orders carry the POS Profile and are hard-filtered to the branches this
	  user is assigned to (managers included — only Administrator sees all).
	* ``Employee Advance`` has no POS Profile at all. It is attributed to the HR
	  ``Employee.branch``, which is frequently blank on this site. So an advance
	  is dropped only when its employee's branch names a POS Profile the caller
	  does NOT manage; an advance nobody can attribute is shown to everybody who
	  can open the ledger, because an advance nobody can see is one nobody
	  chases.

	An order whose Customer resolves to no Employee is still listed and still
	counted, with ``employee = ""`` and the customer name standing in for the
	employee name. Dropping it would quietly shrink the amount owed.

	HRMS is optional on this bench: when ``Employee Advance`` does not exist the
	response carries ``hrms_available: False``, an empty ``advances`` list and a
	zeroed advance summary. It never throws.

	Args:
	    from_date: Start of the ACTIVITY window (default: 89 days before today).
	        Does not affect any outstanding figure.
	    to_date: End of the ACTIVITY window (default: today). Likewise.
	    branch: POS Profile to narrow to; omitted or "all" means every assigned
	        branch. A branch the user is not assigned to returns an empty ledger
	        with ``notice_code = "branch_not_permitted"``. Applies to the
	        all-time balance queries too — "all-time" widens the date range,
	        never the set of people whose money this user may see.
	    employee: Restrict to one Employee (advances directly, orders through the
	        Customer that Employee is linked to).
	    limit: Max rows PER LISTED SECTION (advances, orders). Capped at 500.
	        The balance is never capped.

	Returns:
	    Flat dict: ``success``, ``hrms_available``, ``filters``, ``summary``,
	    ``employees`` (per-person rollup, highest ``total_outstanding`` first),
	    ``advances``, ``orders``, plus optional ``notice_code`` / ``notice``.

	    ``summary.advance_count`` / ``order_count`` and
	    ``employees[].advance_count`` / ``order_count`` count the ROWS LISTED IN
	    THE WINDOW — they are activity counts, not balance counts, and a person
	    with an out-of-window debt legitimately shows 0 against a non-zero
	    amount. ``summary.employee_count`` is the other way round: the number of
	    people who actually owe something all-time, so it can be smaller than
	    ``len(employees)``.
	"""
	_ensure_manager_dashboard_access()

	# Imported inside the endpoint, matching the local-import style used by
	# _build_shift_monitor_row / get_pos_shift_monitor for cross-module helpers.
	from jarz_pos.utils.employee_link import customers_for_employees, employees_for_customers, hrms_available

	try:
		limit = max(1, min(int(limit or 200), 500))
	except Exception:
		limit = 200

	end_date = _coerce_shift_monitor_date(to_date, nowdate())
	start_date = _coerce_shift_monitor_date(
		from_date, add_days(nowdate(), -(_EMPLOYEE_LEDGER_DEFAULT_DAYS - 1))
	)
	if start_date > end_date:
		frappe.throw(_("From date cannot be later than To date"))

	selected_branch = str(branch or "").strip()
	selected_employee = str(employee or "").strip()
	hrms = bool(hrms_available())
	currency = _employee_ledger_currency()
	filters_echo: dict[str, Any] = {
		"from_date": str(start_date),
		"to_date": str(end_date),
		"branch": selected_branch or None,
		"employee": selected_employee or None,
	}

	allowed = _current_user_allowed_profiles()
	if not allowed:
		# Passing the role gate while owning no branch is a setup problem, not an
		# empty ledger — say which, exactly as the other dashboard endpoints do.
		return _empty_employee_ledger(
			filters=filters_echo,
			currency=currency,
			hrms=hrms,
			notice_code="no_branch_assigned",
			notice=_(
				"You are not assigned to any branch (POS Profile). Ask an "
				"administrator to add you to the branches you manage."
			),
		)

	profiles = list(allowed)
	if selected_branch and selected_branch.lower() != "all":
		if selected_branch not in allowed:
			return _empty_employee_ledger(
				filters=filters_echo,
				currency=currency,
				hrms=hrms,
				notice_code="branch_not_permitted",
				notice=_("You are not assigned to branch {0}.").format(selected_branch),
			)
		profiles = [selected_branch]

	branch_field = _employee_ledger_branch_field()
	state_field = _employee_ledger_state_field()
	customer_filter: list[str] | None = None
	if selected_employee:
		# One employee -> the Customer they order as. No Customer means no staff
		# orders exist for them, which is an empty list, not an unfiltered query.
		customer_filter = [c for c in (customers_for_employees([selected_employee]) or {}).values() if c]

	# --- What is LISTED: the activity window --------------------------------
	advance_rows: list[dict[str, Any]] = []
	advances_truncated = False
	if hrms:
		advance_rows, advances_truncated = _employee_ledger_advance_rows(
			start_date, end_date, selected_employee, limit
		)
	order_rows, orders_truncated = _employee_ledger_order_rows(
		start_date, end_date, profiles, customer_filter, limit, branch_field, state_field
	)

	# --- What is OWED: every open item, all time ----------------------------
	# Deliberately NOT date-filtered. See the docstring: the window says which
	# rows are listed, never how much is owed. These two queries are the entire
	# reason the ledger can be trusted as a balance.
	open_advance_rows = _employee_ledger_open_advance_rows(selected_employee) if hrms else []
	open_order_rows = _employee_ledger_open_order_rows(profiles, customer_filter, branch_field)

	# --- Join: Customer -> Employee, once across BOTH row sets --------------
	order_customers = sorted(
		{
			str(r.get("customer") or "")
			for r in (list(order_rows) + list(open_order_rows))
			if r.get("customer")
		}
	)
	customer_to_employee = employees_for_customers(order_customers) if order_customers else {}

	employee_ids = {
		str(r.get("employee") or "")
		for r in (list(advance_rows) + list(open_advance_rows))
		if r.get("employee")
	}
	employee_ids.update(str(e) for e in customer_to_employee.values() if e)
	emp_meta = _employee_ledger_employee_meta(sorted(employee_ids))

	# Customer per employee, so an employee with advances but no orders in the
	# window still shows the account their staff orders would land on.
	employee_to_customer = customers_for_employees(sorted(employee_ids)) if employee_ids else {}

	# POS Profiles that exist at all — used to tell "this employee belongs to a
	# branch I do not manage" apart from "this employee's branch is not a POS
	# branch (or is blank)", which must NOT be filtered away.
	known_pos_profiles = set(_get_all_active_pos_profiles())
	allowed_profiles = set(profiles)

	# ``_shift_monitor_user_details`` resolves a login the same way the shift
	# monitor does, so the same person is labelled identically on both screens.
	user_cache: dict[str, dict[str, str | None]] = {}

	people: dict[str, dict[str, Any]] = {}

	def _person(employee_id: str, customer: str, display_name: str) -> dict[str, Any]:
		"""The rollup row for one person, keyed identically from every pass.

		Four passes write here — two balance, two listing — and they must land on
		the same row or a person's debt and their activity end up on separate
		lines. An order whose Customer resolves to no Employee keeps its own
		customer-keyed bucket rather than collapsing onto one anonymous row.
		"""
		if employee_id:
			key = f"EMP:{employee_id}"
		elif customer:
			key = f"CUST:{customer}"
		else:
			key = "UNATTRIBUTED"
		meta = emp_meta.get(employee_id, {}) if employee_id else {}
		return _employee_ledger_bucket(
			people,
			key=key,
			employee=employee_id,
			employee_name=display_name,
			customer=customer or (str(employee_to_customer.get(employee_id) or "") if employee_id else ""),
			user=str(meta.get("user") or ""),
			branch=str(meta.get("branch") or ""),
		)

	# --- Balance pass 1: advances (money only, all time) --------------------
	advance_total = 0.0
	for row in open_advance_rows:
		emp = str(row.get("employee") or "")
		meta = emp_meta.get(emp, {})
		if _employee_ledger_advance_out_of_branch(
			str(meta.get("branch") or ""), known_pos_profiles, allowed_profiles
		):
			continue
		# HRMS's own arithmetic. A negative balance (claimed beyond what was
		# paid) is left signed on purpose: it nets against the person's other
		# advances, which is the truthful "what do they owe overall".
		balance = flt(row.get("paid_amount")) - (
			flt(row.get("claimed_amount")) + flt(row.get("return_amount"))
		)
		if not balance:
			# Approved-but-undisbursed (nothing has left the company) and
			# exactly-settled advances owe nothing.
			continue
		advance_total += balance
		# The rollup names the PERSON, so the live Employee record wins here.
		# The listed advance row below keeps the name stored on the document,
		# which is what HRMS shows when you open it.
		_person(emp, "", str(meta.get("employee_name") or row.get("employee_name") or emp))[
			"advance_outstanding"
		] += balance

	# --- Balance pass 2: orders (money only, all time) ----------------------
	order_total = 0.0
	for row in open_order_rows:
		customer = str(row.get("customer") or "")
		customer_name = str(row.get("customer_name") or customer)
		emp = str(customer_to_employee.get(customer) or "")
		outstanding = flt(row.get("outstanding_amount"))
		if not outstanding:
			continue
		order_total += outstanding
		display = str(emp_meta.get(emp, {}).get("employee_name") or "") if emp else ""
		_person(emp, customer, display or customer_name)["order_outstanding"] += outstanding

	# --- Listing pass 1: advances in the window -----------------------------
	advances_payload: list[dict[str, Any]] = []
	advance_count = 0

	for row in advance_rows:
		emp = str(row.get("employee") or "")
		meta = emp_meta.get(emp, {})
		emp_branch = str(meta.get("branch") or "")
		if _employee_ledger_advance_out_of_branch(emp_branch, known_pos_profiles, allowed_profiles):
			continue

		emp_name = str(row.get("employee_name") or meta.get("employee_name") or emp)
		emp_user = str(meta.get("user") or "")
		if emp_user:
			details = _shift_monitor_user_details(emp_user, user_cache)
			emp_name = str(details.get("employee_name") or emp_name)

		paid = flt(row.get("paid_amount"))
		claimed = flt(row.get("claimed_amount"))
		returned = flt(row.get("return_amount"))
		# Per-row balance, for the feed. The person's TOTAL came from the
		# all-time pass above and is not touched here.
		balance = paid - (claimed + returned)

		advances_payload.append(
			{
				"name": row.get("name"),
				"employee": emp,
				"employee_name": emp_name,
				"posting_date": str(row.get("posting_date") or ""),
				"amount": flt(row.get("advance_amount"), 2),
				"paid_amount": flt(paid, 2),
				"claimed_amount": flt(claimed, 2),
				"return_amount": flt(returned, 2),
				"balance": flt(balance, 2),
				"status": row.get("status"),
				"purpose": row.get("purpose"),
				"branch": emp_branch,
				# Employee Advance names the account the money was paid FROM; there
				# is no "paying_account" field on the DocType.
				"paying_account": row.get("advance_account"),
				"currency": str(row.get("currency") or currency),
			}
		)

		advance_count += 1
		# Counts only. The money was already taken from the all-time pass, and
		# adding it again here would double it for anything inside the window.
		_person(emp, "", emp_name)["advance_count"] += 1

	# --- Listing pass 2: orders in the window -------------------------------
	delivery_notes = _employee_ledger_delivery_notes([str(r.get("name") or "") for r in order_rows])
	orders_payload: list[dict[str, Any]] = []
	order_count = 0

	for row in order_rows:
		invoice = str(row.get("name") or "")
		customer = str(row.get("customer") or "")
		customer_name = str(row.get("customer_name") or customer)
		emp = str(customer_to_employee.get(customer) or "")
		meta = emp_meta.get(emp, {}) if emp else {}
		# An unlinked customer keeps its own bucket instead of collapsing every
		# unlinked order onto one anonymous row — the money stays chaseable.
		emp_name = str(meta.get("employee_name") or "") if emp else ""
		if not emp_name:
			emp_name = customer_name
		outstanding = flt(row.get("outstanding_amount"))

		orders_payload.append(
			{
				"invoice": invoice,
				"employee": emp,
				"employee_name": emp_name,
				"customer": customer,
				"customer_name": customer_name,
				"branch": str(row.get(branch_field) or ""),
				"posting_date": str(row.get("posting_date") or ""),
				"grand_total": flt(row.get("grand_total"), 2),
				"outstanding_amount": flt(outstanding, 2),
				"status": row.get("status"),
				"state": row.get(state_field) if state_field else None,
				"delivery_note": delivery_notes.get(invoice),
			}
		)

		order_count += 1
		# Counts only — same reason as the advances pass above.
		_person(emp, customer, emp_name)["order_count"] += 1

	employees_payload: list[dict[str, Any]] = []
	for row in people.values():
		row["advance_outstanding"] = flt(row["advance_outstanding"], 2)
		row["order_outstanding"] = flt(row["order_outstanding"], 2)
		row["total_outstanding"] = flt(row["advance_outstanding"] + row["order_outstanding"], 2)
		employees_payload.append(row)
	# Biggest debt first; the name breaks ties so the order is stable between
	# requests (a jumping table reads as data changing when it has not).
	employees_payload.sort(key=lambda r: (-r["total_outstanding"], str(r.get("employee_name") or "")))

	# "How many people owe us money" — a balance question, so it counts balances,
	# not listed rows. Somebody whose only activity in the window was a paid
	# order is still IN `employees` (at zero) but is not one of these.
	employee_count = sum(1 for row in employees_payload if row["total_outstanding"])

	payload: dict[str, Any] = {
		"success": True,
		"hrms_available": hrms,
		"filters": filters_echo,
		"summary": {
			# All-time, by design. See the docstring.
			"advance_outstanding": flt(advance_total, 2),
			"order_outstanding": flt(order_total, 2),
			"total_outstanding": flt(advance_total + order_total, 2),
			# Activity counts: rows listed inside the window.
			"advance_count": advance_count,
			"order_count": order_count,
			"employee_count": employee_count,
			"currency": currency,
			# Lets the client label the figure honestly instead of implying the
			# date filter applies to it.
			"outstanding_is_all_time": True,
		},
		"employees": employees_payload,
		"advances": advances_payload,
		"orders": orders_payload,
	}

	if not hrms:
		payload["notice_code"] = "hrms_unavailable"
		payload["notice"] = _(
			"HR module is not installed, so cash advances are not included. "
			"Only employee orders are shown."
		)
	elif advances_truncated or orders_truncated:
		# Truncation is reported, never silent. The wording is careful: only the
		# LIST is cut. The outstanding totals are all-time and uncapped, so they
		# remain correct — saying otherwise would send a manager chasing a
		# shortfall that does not exist.
		payload["notice_code"] = "results_truncated"
		payload["notice"] = _(
			"Showing the first {0} rows per section. The outstanding totals are "
			"complete; only this list is cut short. Narrow the date range, a "
			"branch or an employee to see the rest."
		).format(limit)

	return payload


@frappe.whitelist(allow_guest=False)
def get_invoice_warehouse_alignment_report(
	company: str | None = None,
	branch: str | None = None,
	limit: int | str = 100,
) -> dict[str, Any]:
	"""List submitted POS invoices whose item warehouses no longer match the operational branch.

	Read-only, and gated the same as the rest of the Manager Dashboard
	(:func:`_ensure_manager_dashboard_access`) rather than the administrator-only
	tier: this used to require ``ROLES.ADMIN`` on top, which was fine while it was
	a developer utility but shut out the branch managers the mobile watchlist is
	for. ``repair_invoice_warehouse_alignment`` — the endpoint that actually
	rewrites invoice/item warehouses — keeps the stricter admin gate; only the
	report moved.

	Set-based since 2026-10: one query selects the candidate invoices with the
	``branch`` (operational profile = ``custom_kanban_profile`` or
	``pos_profile``), "no submitted Delivery Note" and "something is out of
	line" conditions applied in SQL **before** ``LIMIT``, and one more query
	loads the stock rows of just those invoices. Previously the limit was taken
	over every POS invoice first and then filtered in Python with a
	``get_doc`` per row, so a branch filter could return nothing even when that
	branch had misaligned invoices. ``limit`` (1..500) now caps the misaligned
	invoices returned. Messages and the response shape are unchanged.
	"""
	_ensure_manager_dashboard_access()
	frappe.has_permission("Sales Invoice", throw=True)

	try:
		limit_value = max(1, min(int(limit or 100), 500))
	except Exception:
		limit_value = 100

	branch = str(branch or "").strip() or None
	profile_expr = "COALESCE(NULLIF(si.custom_kanban_profile, ''), si.pos_profile)"
	conditions = ["si.docstatus = 1", "si.is_pos = 1"]
	params: dict[str, Any] = {"limit": limit_value}
	if company:
		conditions.append("si.company = %(company)s")
		params["company"] = company
	if branch:
		conditions.append(f"{profile_expr} = %(branch)s")
		params["branch"] = branch
	# A ship-from-factory order's lines sit on the factory store ON PURPOSE. It is
	# not drift, and the repair below must never "realign" it to the branch.
	try:
		if frappe.db.has_column("Sales Invoice", "custom_fulfilment_warehouse"):
			conditions.append("IFNULL(si.custom_fulfilment_warehouse, '') = ''")
	except Exception:
		pass

	# The OR-block is a superset of what the Python pass below reports, so the
	# LIMIT counts candidate problems, and the exact messages still come from
	# one place.
	candidates = (
		# nosemgrep: frappe-sql-format-injection -- profile_expr and conditions are code-built constants; company/branch/limit are bound params
		frappe.db.sql(
			f"""
        SELECT si.name, si.company, si.customer, si.posting_date, si.grand_total,
               {profile_expr} AS operational_profile,
               pp.name AS profile_found,
               pp.warehouse AS profile_warehouse,
               wh.name AS warehouse_found,
               wh.company AS warehouse_company
        FROM `tabSales Invoice` si
        LEFT JOIN `tabPOS Profile` pp ON pp.name = {profile_expr}
        LEFT JOIN `tabWarehouse` wh ON wh.name = TRIM(pp.warehouse)
        WHERE {" AND ".join(conditions)}
          AND NOT EXISTS (
              SELECT 1 FROM `tabDelivery Note Item` dni
              WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
          )
          AND (
              IFNULL({profile_expr}, '') = ''
              OR TRIM(IFNULL(pp.warehouse, '')) = ''
              OR wh.name IS NULL
              OR (IFNULL(si.company, '') != '' AND IFNULL(wh.company, '') != ''
                  AND si.company != wh.company)
              OR EXISTS (
                  SELECT 1
                  FROM `tabSales Invoice Item` sii
                  JOIN `tabItem` it ON it.name = sii.item_code AND it.is_stock_item = 1
                  WHERE sii.parent = si.name AND sii.parenttype = 'Sales Invoice'
                    AND TRIM(IFNULL(sii.warehouse, '')) != TRIM(pp.warehouse)
              )
          )
        ORDER BY si.modified DESC
        LIMIT %(limit)s
        """,
			params,
			as_dict=True,
		)
		or []
	)

	invoice_names = [str(r.get("name")) for r in candidates if r.get("name")]
	stock_rows_by_invoice: dict[str, list[dict[str, Any]]] = {}
	if invoice_names:
		for item_row in (
			frappe.db.sql(
				"""
            SELECT sii.parent, sii.name, sii.item_code, sii.warehouse
            FROM `tabSales Invoice Item` sii
            JOIN `tabItem` it ON it.name = sii.item_code AND it.is_stock_item = 1
            WHERE sii.parent IN %(invoices)s AND sii.parenttype = 'Sales Invoice'
            ORDER BY sii.parent, sii.idx
            """,
				{"invoices": tuple(invoice_names)},
				as_dict=True,
			)
			or []
		):
			stock_rows_by_invoice.setdefault(str(item_row.get("parent")), []).append(item_row)

	misaligned_invoices: list[dict[str, Any]] = []
	for row in candidates:
		invoice_name = row.get("name")
		if not invoice_name:
			continue
		operational_profile = row.get("operational_profile") or None
		posting_date = row.get("posting_date")
		base = {
			"invoice_id": invoice_name,
			"company": row.get("company"),
			"customer": row.get("customer"),
		}
		tail = {
			"posting_date": str(posting_date) if posting_date else None,
			"amount": float(row.get("grand_total") or 0),
			"delivery_notes": [],
		}

		if not operational_profile:
			misaligned_invoices.append(
				{
					**base,
					"operational_profile": None,
					"target_warehouse": None,
					**tail,
					"issue": "Invoice has no operational POS Profile configured.",
					"mismatches": [],
				}
			)
			continue

		# Same checks and wording as _resolve_pos_profile_warehouse and
		# _validate_transfer_target_warehouse, read from the joined columns.
		expected_warehouse = str(row.get("profile_warehouse") or "").strip()
		issue = None
		if not expected_warehouse:
			issue = f"Target POS Profile {operational_profile} has no warehouse configured."
		elif not row.get("warehouse_found"):
			issue = (
				f"Configured warehouse {expected_warehouse} for POS Profile "
				f"{operational_profile} was not found."
			)
		else:
			invoice_company = str(row.get("company") or "").strip()
			warehouse_company = str(row.get("warehouse_company") or "").strip()
			if invoice_company and warehouse_company and invoice_company != warehouse_company:
				issue = f"Target warehouse {expected_warehouse} belongs to a different company."
		if issue:
			misaligned_invoices.append(
				{
					**base,
					"operational_profile": operational_profile,
					"target_warehouse": None,
					**tail,
					"issue": issue,
					"mismatches": [],
				}
			)
			continue

		mismatches: list[dict[str, str]] = []
		for item_row in stock_rows_by_invoice.get(str(invoice_name), []):
			item_code = str(item_row.get("item_code") or "").strip()
			if not item_code:
				continue
			row_warehouse = str(item_row.get("warehouse") or "").strip()
			if row_warehouse != expected_warehouse:
				mismatches.append(
					{
						"row_name": str(item_row.get("name") or "").strip(),
						"item_code": item_code,
						"warehouse": row_warehouse or "blank",
					}
				)
		if mismatches:
			actual_warehouses = sorted({m.get("warehouse") for m in mismatches if m.get("warehouse")})
			misaligned_invoices.append(
				{
					**base,
					"operational_profile": operational_profile,
					"target_warehouse": expected_warehouse,
					"actual_warehouses": actual_warehouses,
					**tail,
					"issue": "Invoice item warehouses do not match the operational branch warehouse.",
					"mismatches": mismatches,
				}
			)

	return {"success": True, "count": len(misaligned_invoices), "invoices": misaligned_invoices}


@frappe.whitelist(allow_guest=False, methods=["POST"])
def repair_invoice_warehouse_alignment(
	company: str | None = None,
	branch: str | None = None,
	limit: int | str = 100,
	apply_changes: bool | int | str | None = False,
) -> dict[str, Any]:
	"""Dry-run or repair misaligned submitted invoices before Delivery Note creation."""
	_ensure_manager_dashboard_access()
	frappe.has_permission("Sales Invoice", throw=True)

	roles = set(frappe.get_roles())
	if not roles.intersection(ROLES.ADMIN):
		frappe.throw(_("Not permitted: administrator access required"), frappe.PermissionError)

	report = get_invoice_warehouse_alignment_report(company=company, branch=branch, limit=limit)
	apply_mode = _is_truthy_flag(apply_changes)
	if not apply_mode:
		report["mode"] = "dry_run"
		return report

	applied: list[dict[str, Any]] = []
	skipped: list[dict[str, Any]] = []
	meta = frappe.get_meta("Sales Invoice")

	for entry in report.get("invoices", []):
		invoice_id = entry.get("invoice_id")
		if not invoice_id:
			continue

		inv = frappe.get_doc("Sales Invoice", invoice_id)
		if _factory_fulfilment.invoice_factory_warehouse(inv):
			skipped.append({"invoice_id": invoice_id, "issue": "Ship-from-factory order; lines stay on the factory."})
			continue
		operational_profile = inv.get("custom_kanban_profile") or inv.get("pos_profile")
		if not operational_profile:
			skipped.append(
				{"invoice_id": invoice_id, "issue": "Invoice has no operational POS Profile configured."}
			)
			continue

		if _find_submitted_delivery_notes(inv.name):
			skipped.append(
				{
					"invoice_id": invoice_id,
					"issue": "Invoice already has a submitted Delivery Note; branch transfer is no longer allowed.",
				}
			)
			continue

		try:
			target_warehouse = _resolve_pos_profile_warehouse(operational_profile)
			_validate_transfer_target_warehouse(inv, target_warehouse)
			mismatches = _get_invoice_warehouse_mismatches(inv, target_warehouse)
			if not mismatches:
				skipped.append({"invoice_id": invoice_id, "issue": "Invoice is already aligned."})
				continue

			source_warehouses = sorted(
				{mismatch.get("warehouse") for mismatch in mismatches if mismatch.get("warehouse")}
			)
			for row in _get_transfer_stock_rows(inv):
				current_warehouse = str(getattr(row, "warehouse", "") or "").strip()
				if current_warehouse != target_warehouse:
					frappe.db.set_value(
						"Sales Invoice Item", row.name, "warehouse", target_warehouse, update_modified=False
					)
					row.warehouse = target_warehouse

			if meta.get_field("set_warehouse"):
				frappe.db.set_value(
					"Sales Invoice", inv.name, "set_warehouse", target_warehouse, update_modified=True
				)

			try:
				source_warehouse_label = ", ".join(source_warehouses) if source_warehouses else "none"
				inv.add_comment(
					"Edit",
					f"Warehouse alignment repair moved item warehouses from {source_warehouse_label} to {target_warehouse} for active kanban profile {operational_profile} by {frappe.session.user}.",
				)
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Invoice warehouse alignment repair comment failed")

			frappe.db.commit()
			applied.append(
				{
					"invoice_id": inv.name,
					"operational_profile": operational_profile,
					"target_warehouse": target_warehouse,
					"repaired_rows": len(mismatches),
				}
			)
		except Exception as exc:
			frappe.db.rollback()
			skipped.append({"invoice_id": invoice_id, "issue": str(exc)})

	return {
		"success": True,
		"mode": "apply",
		"count": report.get("count", 0),
		"applied_count": len(applied),
		"skipped_count": len(skipped),
		"applied": applied,
		"skipped": skipped,
	}


@frappe.whitelist(allow_guest=False)
def update_cancelled_invoice_status_fields(
	invoice_id: str,
	sales_invoice_state: str | None = None,
	acceptance_status: str | None = None,
) -> dict[str, Any]:
	"""Update selected workflow fields on a cancelled Sales Invoice.

	This keeps cancelled documents immutable in general while allowing managers
	to correct the two Jarz workflow fields that still matter operationally.
	"""
	_ensure_manager_dashboard_access()

	invoice_id = (invoice_id or "").strip()
	requested_state = (sales_invoice_state or "").strip()
	requested_acceptance = (acceptance_status or "").strip()

	if not invoice_id:
		return {"success": False, "error": "invoice_id is required"}
	if not requested_state and not requested_acceptance:
		return {"success": False, "error": "At least one field update is required"}

	try:
		inv = frappe.get_doc("Sales Invoice", invoice_id)
		frappe.has_permission("Sales Invoice", doc=inv, ptype="write", throw=True)

		if int(inv.get("docstatus") or 0) != 2:
			return {
				"success": False,
				"error": "Only cancelled Sales Invoices can be updated with this action",
			}

		meta = frappe.get_meta("Sales Invoice")
		updates: dict[str, Any] = {}
		update_fragments: list[str] = []

		if requested_state:
			state_options = _get_state_field_options()
			canonical_state = (
				_match_option(requested_state, state_options) if state_options else requested_state
			)
			if not canonical_state:
				return {"success": False, "error": f"Invalid Sales Invoice State: {requested_state}"}

			state_fields = [
				field_name
				for field_name in ("custom_sales_invoice_state", "sales_invoice_state")
				if meta.get_field(field_name)
			]
			if not state_fields:
				return {"success": False, "error": "Sales Invoice State field was not found on Sales Invoice"}

			if any(str(inv.get(field_name) or "").strip() != canonical_state for field_name in state_fields):
				for field_name in state_fields:
					updates[field_name] = canonical_state
				update_fragments.append(f"Sales Invoice State = {canonical_state}")

		if requested_acceptance:
			acceptance_options = _get_acceptance_field_options()
			canonical_acceptance = (
				_match_option(requested_acceptance, acceptance_options)
				if acceptance_options
				else requested_acceptance
			)
			if not canonical_acceptance:
				return {"success": False, "error": f"Invalid Acceptance Status: {requested_acceptance}"}

			if not meta.get_field("custom_acceptance_status"):
				return {"success": False, "error": "Acceptance Status field was not found on Sales Invoice"}

			current_acceptance = str(inv.get("custom_acceptance_status") or "").strip()
			if current_acceptance != canonical_acceptance:
				updates["custom_acceptance_status"] = canonical_acceptance
				if meta.get_field("custom_accepted_by"):
					updates["custom_accepted_by"] = (
						frappe.session.user if canonical_acceptance.lower() == "accepted" else None
					)
				if meta.get_field("custom_accepted_on"):
					updates["custom_accepted_on"] = (
						frappe.utils.now_datetime() if canonical_acceptance.lower() == "accepted" else None
					)
				update_fragments.append(f"Acceptance Status = {canonical_acceptance}")

		if not updates:
			return {
				"success": True,
				"invoice_id": inv.name,
				"sales_invoice_state": inv.get("custom_sales_invoice_state")
				or inv.get("sales_invoice_state"),
				"acceptance_status": inv.get("custom_acceptance_status"),
				"no_change": True,
			}

		previous_state = inv.get("custom_sales_invoice_state") or inv.get("sales_invoice_state")
		frappe.db.set_value("Sales Invoice", inv.name, updates, update_modified=True)
		# set_value bypasses doc hooks, so a manager's state correction is logged
		# explicitly (never raises).
		if requested_state and "custom_sales_invoice_state" in updates:
			record_state_change(
				inv.name,
				previous_state,
				updates["custom_sales_invoice_state"],
				"manager_correction",
				pos_profile=inv.get("pos_profile"),
			)
		inv.reload()

		try:
			inv.add_comment(
				"Edit",
				f"Cancelled invoice fields updated by {frappe.session.user}: {'; '.join(update_fragments)}",
			)
		except Exception:
			pass

		return {
			"success": True,
			"invoice_id": inv.name,
			"sales_invoice_state": inv.get("custom_sales_invoice_state") or inv.get("sales_invoice_state"),
			"acceptance_status": inv.get("custom_acceptance_status"),
			"accepted_by": inv.get("custom_accepted_by"),
			"accepted_on": inv.get("custom_accepted_on"),
		}
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "update_cancelled_invoice_status_fields failed")
		return {"success": False, "error": str(exc)}


@frappe.whitelist(allow_guest=False, methods=["POST"])
def update_invoice_branch(invoice_id: str, new_branch: str) -> dict[str, Any]:
	"""Reassign a submitted POS invoice by updating custom_kanban_profile.

	This is the only supported post-submit branch transfer path.

	Rules:
	- Only for submitted POS invoices (docstatus=1 and is_pos=1).
	- The target POS Profile must exist and be enabled. It does NOT have to be one
	  of the current user's assigned profiles — staff may transfer to any enabled branch.
	- Only custom_kanban_profile and transfer-related Kanban workflow fields are updated.
	- pos_profile remains unchanged after submit.
	- Source-side scoping is enforced: the user may only transfer an order whose current
	  profile is in their assigned POS Profiles (via _ensure_profile_scoped_invoice_access).
	- The reassignment touches modified and emits a realtime refresh event for other sessions.
	"""
	try:
		frappe.logger().info(f"Transfer invoice request: {invoice_id} -> {new_branch}")

		if not invoice_id:
			return {"success": False, "error": "invoice_id is required"}
		if not new_branch:
			return {"success": False, "error": "new_branch is required"}

		if not frappe.db.exists("Sales Invoice", invoice_id):
			return {"success": False, "error": f"Sales Invoice {invoice_id} was not found"}

		if not frappe.db.exists("POS Profile", new_branch):
			return {"success": False, "error": f"Target POS Profile {new_branch} was not found"}

		if int(frappe.db.get_value("POS Profile", new_branch, "disabled") or 0) == 1:
			return {"success": False, "error": f"Target POS Profile {new_branch} is disabled"}

		inv = frappe.get_doc("Sales Invoice", invoice_id)
		# Source-side scoping only: the user may transfer orders that belong to their
		# assigned profiles, but the target (new_branch) may be ANY enabled profile.
		_ensure_profile_scoped_invoice_access(
			inv,
			action_label="invoice transfer",
		)

		# Whoever holds the jars owns the card (owner, 2026-12-10): no order moves
		# onto the Factory Desk, and no desk order moves off it. With no desk on
		# the site this reads nothing and refuses nothing (feature factory-desk).
		from jarz_pos.services.factory_desk import desk_move_refusal

		desk_refusal = desk_move_refusal((inv.get("pos_profile"), inv.get("custom_kanban_profile")), new_branch)
		if desk_refusal:
			return {"success": False, "error": desk_refusal}

		frappe.logger().info(f"Invoice docstatus: {inv.get('docstatus')}, is_pos: {inv.get('is_pos')}")

		if int(inv.get("docstatus") or 0) != 1 or int(inv.get("is_pos") or 0) != 1:
			return {"success": False, "error": "Only submitted POS invoices can be reassigned"}
		meta = frappe.get_meta("Sales Invoice")
		if not meta.get_field("custom_kanban_profile"):
			return {"success": False, "error": "custom_kanban_profile field not found on Sales Invoice"}

		current_state = (
			inv.get("custom_sales_invoice_state")
			or inv.get("sales_invoice_state")
			or inv.get("custom_state")
			or inv.get("state")
			or "Received"
		)
		current_branch = inv.get("custom_kanban_profile") or inv.get("pos_profile")

		frappe.logger().info(f"Current state: '{current_state}'")
		frappe.logger().info(
			f"Invoice transfer validated: invoice={inv.name}, user={frappe.session.user}, old_branch={current_branch}, new_branch={new_branch}, state={current_state}"
		)

		# Normalize the state for comparison (strip and lowercase)
		normalized_state = _normalize_prep_state(current_state)

		frappe.logger().info(f"Normalized state: '{normalized_state}', Allowed: {_ALLOWED_TRANSFER_STATES}")

		# Only allow transfer from Received or In Progress states
		if normalized_state not in _ALLOWED_TRANSFER_STATES:
			frappe.log_error(
				f"Invoice {invoice_id} transfer blocked. State: '{current_state}' (normalized: '{normalized_state}'). Allowed: {_ALLOWED_TRANSFER_STATES}",
				"Invoice Transfer State Check",
			)
			return {
				"success": False,
				"error": f"Invoice can only be transferred when state is Received or In Progress. Current state: {current_state}",
			}

		existing_delivery_notes = _find_submitted_delivery_notes(inv.name)
		if existing_delivery_notes:
			return {
				"success": False,
				"error": "Invoice already has a submitted Delivery Note; branch transfer is no longer allowed.",
			}

		try:
			target_warehouse = _resolve_pos_profile_warehouse(new_branch)
			_validate_transfer_target_warehouse(inv, target_warehouse)
			# Ship from factory: only the board moves to the new branch. The jars
			# still leave the factory store, so the lines stay where they are and
			# the stock target below IS the factory store (a no-op rewrite).
			factory_warehouse = _factory_fulfilment.resolve_invoice_warehouse(inv)
			if factory_warehouse:
				target_warehouse = factory_warehouse
		except frappe.ValidationError as validation_error:
			return {"success": False, "error": str(validation_error)}

		stock_rows = _get_transfer_stock_rows(inv)
		source_warehouses = sorted(
			{
				str(getattr(row, "warehouse", "") or "").strip()
				for row in stock_rows
				if str(getattr(row, "warehouse", "") or "").strip()
			}
		)

		state_fields: list[str] = []
		for candidate in ["custom_sales_invoice_state", "sales_invoice_state", "custom_state", "state"]:
			if meta.get_field(candidate):
				state_fields.append(candidate)

		# Only update custom_kanban_profile, NOT pos_profile
		# pos_profile is read-only after invoice submission and cannot be changed
		updates: dict[str, Any] = {"custom_kanban_profile": new_branch}
		if meta.get_field("set_warehouse"):
			updates["set_warehouse"] = target_warehouse

		# Reset to Received state when transferring
		target_received = "Received"
		try:
			options = _get_state_field_options() or []
			# Prefer exact option match (case-insensitive) for Received / Recieved
			for opt in options:
				if opt.strip().lower() in {"received", "recieved"}:
					target_received = opt.strip()
					break
		except Exception:
			pass
		for field in state_fields:
			updates[field] = target_received

		# Reset acceptance status
		for field, value in {
			"custom_acceptance_status": "Pending",
			"custom_accepted_by": None,
			"custom_accepted_on": None,
		}.items():
			if meta.get_field(field):
				updates[field] = value

		# Handle delivery time: try to find closest matching period in new POS profile
		current_time_from = inv.get("custom_delivery_time_from")

		if current_time_from and meta.get_field("custom_delivery_time_from"):
			try:
				# Get delivery periods from new POS profile
				new_profile_doc = frappe.get_doc("POS Profile", new_branch)
				delivery_periods = new_profile_doc.get("custom_delivery_periods") or []

				if delivery_periods:
					# Find closest matching period based on time_from
					from datetime import datetime, time

					current_time = (
						datetime.strptime(str(current_time_from), "%H:%M:%S").time()
						if isinstance(current_time_from, str)
						else current_time_from
					)

					closest_period = None
					min_diff = float("inf")

					for period in delivery_periods:
						period_from = period.get("time_from")
						if period_from:
							period_time = (
								datetime.strptime(str(period_from), "%H:%M:%S").time()
								if isinstance(period_from, str)
								else period_from
							)
							# Calculate time difference in minutes
							diff = abs(
								(
									datetime.combine(datetime.today(), current_time)
									- datetime.combine(datetime.today(), period_time)
								).total_seconds()
								/ 60
							)
							if diff < min_diff:
								min_diff = diff
								closest_period = period

					if closest_period:
						updates["custom_delivery_time_from"] = closest_period.get("time_from")
						updates["custom_delivery_time_to"] = closest_period.get("time_to")
						if meta.get_field("custom_delivery_duration"):
							updates["custom_delivery_duration"] = closest_period.get("duration")
						if meta.get_field("custom_delivery_slot_label"):
							raw_label = closest_period.get("label") or ""
							if raw_label:
								updates["custom_delivery_slot_label"] = raw_label
							else:
								tf = closest_period.get("time_from") or ""
								tt = closest_period.get("time_to") or ""
								try:
									from datetime import datetime as _dt

									tf_ampm = (
										_dt.strptime(tf.split(".")[0], "%H:%M:%S").strftime("%I:%M %p")
										if tf
										else tf
									)
									tt_ampm = (
										_dt.strptime(tt.split(".")[0], "%H:%M:%S").strftime("%I:%M %p")
										if tt
										else tt
									)
									updates["custom_delivery_slot_label"] = f"{tf_ampm} - {tt_ampm}"
								except Exception:
									updates["custom_delivery_slot_label"] = f"{tf} - {tt}"
			except Exception as e:
				frappe.log_error(f"Error updating delivery time during transfer: {e!s}", "Invoice Transfer")

		# Use flags to bypass validation and permission checks for submitted invoices
		frappe.flags.ignore_permissions = True
		frappe.flags.ignore_validate = True

		try:
			for field, value in updates.items():
				frappe.db.set_value("Sales Invoice", inv.name, field, value, update_modified=True)
			# set_value bypasses doc hooks: log the reset to Received explicitly
			# (never raises). An admin branch transfer is the one deliberate
			# exception to "orders only move forward".
			record_state_change(
				inv.name,
				current_state,
				target_received,
				"transfer",
				pos_profile=new_branch,
			)
			for row in stock_rows:
				if not getattr(row, "name", None):
					raise frappe.ValidationError(
						_(
							f"Invoice row for item {getattr(row, 'item_code', '?')} is missing a name and cannot be moved."
						)
					)
				current_warehouse = str(getattr(row, "warehouse", "") or "").strip()
				if current_warehouse != target_warehouse:
					frappe.db.set_value(
						"Sales Invoice Item", row.name, "warehouse", target_warehouse, update_modified=False
					)
					row.warehouse = target_warehouse
			frappe.db.commit()
		except Exception as e:
			frappe.log_error(
				f"Error setting values during transfer: {e!s}\nUpdates: {updates}", "Invoice Transfer"
			)
			frappe.db.rollback()
			return {"success": False, "error": f"Failed to update invoice fields: {e!s}"}
		finally:
			frappe.flags.ignore_permissions = False
			frappe.flags.ignore_validate = False

		inv.reload()

		try:
			source_warehouse_label = ", ".join(source_warehouses) if source_warehouses else "none"
			inv.add_comment(
				"Edit",
				f"Invoice transferred from {current_branch} to {new_branch}. Item warehouses moved from {source_warehouse_label} to {target_warehouse} by {frappe.session.user}.",
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Invoice transfer audit comment failed")

		try:
			_publish_invoice_reassignment_refresh(
				inv,
				old_branch=current_branch,
				new_branch=new_branch,
				old_state=current_state,
				new_state=target_received,
			)
		except Exception:
			frappe.log_error(
				frappe.get_traceback(), "Invoice reassignment realtime publish failed during transfer"
			)

		try:
			notify_invoice_reassignment(inv, new_branch)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "notify_invoice_reassignment failed during transfer")
		try:
			frappe.db.commit()
		except Exception:
			pass
		frappe.logger().info(
			f"Invoice transfer completed: invoice={inv.name}, user={frappe.session.user}, old_branch={current_branch}, new_branch={new_branch}, old_state={current_state}, new_state={target_received}"
		)
		return {
			"success": True,
			"invoice_id": invoice_id,
			"new_branch": new_branch,
			"new_state": target_received,
			"target_warehouse": target_warehouse,
		}
	except Exception as e:
		frappe.logger().error(f"Update Invoice Branch Error: {e!s}")
		frappe.log_error(frappe.get_traceback(), "Manager API - Update Invoice Branch")
		return {"success": False, "error": str(e)}
