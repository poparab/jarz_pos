"""The Factory Desk: B2B orders the factory itself holds (feature factory-desk, owner 2026-12-10).

Owner rule: **whoever physically holds the jars owns the card.** Branch stock
makes a branch order; factory stock makes a Factory Desk order. The desk is a
POS Profile typed ``Factory Desk`` (``utils.branches``), so the kanban, both
dispatch routes, courier assignment and settlement, credit terms, amendments,
returns, labels and promo codes all work on it unchanged. Phase 1
(``services/factory_fulfilment.py``) already does everything stock-side through
``Sales Invoice.custom_fulfilment_warehouse``; the desk only stamps it, always.

What this module adds on top:

* **Setup** (:func:`ensure_factory_desk`, run by a migrate patch and again
  after every migrate, create-only): the ``Factory Desk`` POS Profile on the
  factory store, disabled until a manager switches it on in the app, and its
  ``Factory Desk`` cash till under Cash In Hand, which is what
  ``get_pos_cash_account("Factory Desk")`` resolves, so courier cash for desk
  orders lands there.
* **The on/off switch** (``Jarz POS Settings.factory_desk_enabled``) and the
  rule that, once it is on, a NEW branch order may no longer use the phase-1
  "Ship from factory" switch.
* **Booking rules**: B2B Supply only, the phase-1 role check, the factory store
  always (``invoice_creation``).
* **No shift.** A weekly till count replaces it: ``Jarz Till Count`` records
  expected vs counted and posts the difference to the same Cash Over/Short
  account a branch drawer's close uses.
* **Production demand**: booked, undispatched factory orders per item, for the
  daily plan and the production board.

Everything is reachable from the app (owner: never Frappe Desk).
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any

import frappe
from frappe import _

from jarz_pos.constants import ACCOUNTS, ROLES
from jarz_pos.services import factory_fulfilment as _ff
from jarz_pos.utils import branches as _branches

DESK_PROFILE_NAME = "Factory Desk"
#: The till's ``account_name``. Equal to the profile name on purpose: every
#: cash path resolves a profile's till BY NAME (``account_utils._get_cash_account``).
DESK_TILL_NAME = DESK_PROFILE_NAME
SETTINGS = _ff.SETTINGS
SETTING_ENABLED = "factory_desk_enabled"
TILL_COUNT_DOCTYPE = "Jarz Till Count"

#: Who may count the desk till without being a desk member: the same owner-level
#: trio that may configure the factory store (JARZ Manager / System Manager /
#: Administrator). A line-manager-tier user counts only as a PERMANENT desk member.
TILL_COUNT_ROLES = _ff.CONFIGURE_ROLES

#: Scalar POS Profile fields copied from a branch so the desk invoices, prices
#: and posts exactly like one. The shift location and the members are NOT
#: copied: the desk has no shift, and its members are chosen in Branch Access.
_COPIED_FIELDS = (
	"currency",
	"write_off_account",
	"write_off_cost_center",
	"write_off_limit",
	"selling_price_list",
	"customer",
	"cost_center",
	"income_account",
	"expense_account",
	"account_for_change_amount",
	"taxes_and_charges",
	"tax_category",
	"apply_discount_on",
	"ignore_pricing_rule",
	"update_stock",
	"allow_discount_change",
	"allow_rate_change",
	"print_format",
	"letter_head",
	"country",
	"custom_allow_delivery_partner",
	"custom_default_delivery_partner",
)

#: Board states whose goods will never leave (same as phase 1).
_CLOSED_STATES = ("Cancelled", "Returned")

MAX_TILL_COUNTS = 100

#: A desk order booked with a date only covers the working day: 10:00 for 12 h.
DESK_DAY_START = "10:00:00"
DESK_DAY_SECONDS = 12 * 3600


def _clean(value: Any) -> str:
	return value.strip() if isinstance(value, str) else ""


def _flag(value: Any) -> bool:
	"""A Check value or a request flag ("1", "true", 1, True). Anything else is off."""
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return int(value) == 1
	if isinstance(value, str):
		return value.strip().lower() in {"1", "true", "yes", "on"}
	return False


def _r2(value: Any) -> float:
	try:
		return round(float(value or 0), 2)
	except (TypeError, ValueError):
		return 0.0


def _roles(user: str | None = None) -> set[str]:
	try:
		return {str(r or "").strip() for r in (frappe.get_roles(user or frappe.session.user) or [])}
	except Exception:
		return set()


def _session_user() -> str:
	try:
		return str(frappe.session.user or "")
	except Exception:
		return ""


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def setting_on() -> bool:
	"""``Jarz POS Settings.factory_desk_enabled``. A never-saved value reads as off."""
	try:
		return _flag(frappe.db.get_single_value(SETTINGS, SETTING_ENABLED))
	except Exception:
		return False


def desk_enabled() -> bool:
	"""The switch is on AND the desk profile exists and is enabled. Never raises."""
	return setting_on() and _branches.factory_desk_profile() is not None


def desk_profile() -> str | None:
	"""The desk to book on, or None while the desk is off."""
	return _branches.factory_desk_profile() if setting_on() else None


def is_desk_member(user: str | None = None) -> bool:
	"""The caller would pass the desk's branch guard: a member (or Administrator).

	The same answer ``invoices._guard_branch_sale`` reaches through
	``access_control.get_user_pos_profiles``, so the app never offers a button
	the server then refuses.
	"""
	desk = desk_profile()
	if not desk:
		return False
	try:
		from jarz_pos.utils.access_control import get_user_pos_profiles

		return desk in (get_user_pos_profiles(user or _session_user()) or [])
	except Exception:
		return False


def config_keys() -> dict[str, Any]:
	"""The desk half of ``get_factory_fulfilment_config``."""
	profile = desk_profile()
	return {
		"desk_enabled": bool(profile),
		"desk_profile": profile,
		"desk_member": is_desk_member() if profile else False,
	}


# ---------------------------------------------------------------------------
# Booking rules
# ---------------------------------------------------------------------------


def assert_can_book_on_desk(order_purpose: str | None, company: str | None) -> str:
	"""Every refusal for an order booked on the desk; returns the factory store.

	Runs before anything is inserted (``invoice_creation`` STEP 3.55). The desk
	sells only to shops (B2B Supply) and only the people who may ship from the
	factory at all may book on it.
	"""
	if str(order_purpose or "").strip() != _ff.B2B_SUPPLY_PURPOSE:
		frappe.throw(_("The Factory Desk books B2B Supply orders only."))
	if not _ff.can_use_factory_fulfilment():
		frappe.throw(
			_("Not permitted: only a manager or a B2B Sales Rep can book on the Factory Desk."),
			frappe.PermissionError,
		)
	return _ff.assert_can_fulfil_from_factory(order_purpose, company)


def assert_branch_factory_switch_allowed(amended_from: str | None = None) -> None:
	"""Refuse the phase-1 switch on a NEW branch order once the desk is on.

	Owner (2026-12-10): with the desk live, a factory order belongs to the desk.
	An amendment of an order already booked that way (its source carries
	``custom_fulfilment_warehouse``) keeps working, so nothing in flight is
	stranded. With the desk off this does nothing: phase 1 is unchanged.
	"""
	if not desk_enabled():
		return
	source = _clean(amended_from)
	if source:
		try:
			stamped = frappe.db.get_value("Sales Invoice", source, _ff.INVOICE_FIELD)
		except Exception:
			stamped = None
		if _clean(stamped):
			return
	frappe.throw(_("Book factory orders on the Factory Desk."))


def desk_move_refusal(current_profiles: Any, target: str | None) -> str | None:
	"""Why an order may not move between ``current_profiles`` and ``target``, or None.

	Owner (2026-12-10): whoever holds the jars owns the card. A desk order's jars
	are in the factory store and a branch order's are on the branch shelf, so no
	move may cross the desk boundary in either direction: moving ONTO the desk
	and moving a desk order OFF it are both refused. ``current_profiles`` is the
	order's own ``pos_profile`` / ``custom_kanban_profile``. With no desk on the
	site this answers None without a read, so branch-to-branch moves are untouched.
	"""
	if not _branches.desk_profiles():
		return None
	sources = [p for p in (current_profiles or ()) if p]
	if _branches.is_factory_desk(target) or any(_branches.is_factory_desk(p) for p in sources):
		return _("Factory Desk orders stay on the desk; book a new order instead.")
	return None


def assert_amendment_stays_on_its_side(amended_from: str | None, pos_profile: str | None) -> None:
	"""An amendment may not carry an order across the desk boundary.

	The amendment job may rebook an order on another profile, which is a move by
	another name: a desk order rebooked on a branch (or a branch order on the
	desk) is refused with the same message as ``update_invoice_branch``. Desk to
	desk and branch to branch pass. No desk, or no source, costs no read.
	"""
	source = _clean(amended_from)
	if not source or not _branches.desk_profiles():
		return
	try:
		row = frappe.db.get_value(
			"Sales Invoice", source, ["pos_profile", "custom_kanban_profile"], as_dict=True
		)
	except Exception:
		row = None
	if not row:
		return
	source_on_desk = any(
		_branches.is_factory_desk(row.get(field)) for field in ("pos_profile", "custom_kanban_profile")
	)
	if source_on_desk != _branches.is_factory_desk(pos_profile):
		frappe.throw(_("Factory Desk orders stay on the desk; book a new order instead."))


def date_only_window(delivery_date: Any) -> tuple[str, str]:
	"""``(start, end)`` for a desk order booked with a date and no time window.

	The whole working day, 10:00-22:00, so the order reads as due that day rather
	than "late" from 01:00 (a 00:00 start was the first version). The end is sent
	on as ``delivery_end_datetime``, which ``_apply_delivery_slot_fields`` turns
	into ``custom_delivery_duration`` = 43200 s (a Duration field: no cap).
	"""
	day = str(delivery_date or "").strip()[:10]
	start = datetime.strptime(f"{day} {DESK_DAY_START}", "%Y-%m-%d %H:%M:%S")
	end = start + timedelta(seconds=DESK_DAY_SECONDS)
	return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def count_undispatched_desk_orders(profile: str | None) -> int:
	"""Submitted desk orders whose stock has not left yet (no submitted Delivery Note).

	Same population as ``factory_fulfilment.count_undispatched_factory_orders``,
	keyed on the desk instead of the store. Raises on a read failure: the caller
	is about to switch the desk off and must not guess "none".
	"""
	profile = _clean(profile)
	if not profile:
		return 0
	rows = frappe.db.sql(
		"""
		SELECT COUNT(*) FROM `tabSales Invoice` si
		WHERE si.docstatus = 1
		  AND IFNULL(si.is_return, 0) = 0
		  AND (si.pos_profile = %(profile)s OR si.custom_kanban_profile = %(profile)s)
		  AND IFNULL(si.custom_sales_invoice_state, '') NOT IN %(closed)s
		  AND NOT EXISTS (
		      SELECT 1 FROM `tabDelivery Note Item` dni
		      WHERE dni.against_sales_invoice = si.name AND dni.docstatus = 1
		  )
		""",
		{"profile": profile, "closed": _CLOSED_STATES},
	)
	try:
		return int((rows or [[0]])[0][0] or 0)
	except (TypeError, ValueError, IndexError):
		return 0


def set_desk_enabled(enabled: Any) -> bool:
	"""Switch the desk on or off from the app; returns the new state.

	On: the factory store must be usable; the desk profile is enabled (created
	first if the setup never could). Off: refused while desk orders are still
	waiting to go Out for Delivery, naming how many: switching off would leave
	them on a board nobody can open. Leaves an Info comment on Jarz POS Settings,
	since the app has no Desk history.
	"""
	if not _ff.can_configure_factory_fulfilment():
		frappe.throw(
			_("Not permitted: only a JARZ Manager can switch the Factory Desk on or off."), frappe.PermissionError
		)
	want = _flag(enabled)
	desk = _branches.any_desk_profile()
	if want and not desk:
		ensure_factory_desk()
		_branches.clear_cache()
		desk = _branches.any_desk_profile()
		if not desk:
			frappe.throw(
				_(
					"The Factory Desk is not set up yet. Set the Factory Finished-Goods Store first, "
					"then switch the desk on again."
				)
			)

	profile_on = bool(desk) and desk in _branches.desk_profiles(enabled_only=True)
	flag_on = setting_on()
	if want and profile_on and flag_on:
		return True
	if not want and not profile_on and not flag_on:
		return False

	if want:
		company = frappe.db.get_value("POS Profile", desk, "company") or _ff.default_company()
		problem = _ff.warehouse_problem(_ff.get_factory_warehouse(), company)
		if problem:
			frappe.throw(problem)
		frappe.db.set_value("POS Profile", desk, "disabled", 0)
		frappe.db.set_single_value(SETTINGS, SETTING_ENABLED, 1)
	else:
		pending = count_undispatched_desk_orders(desk) if desk else 0
		if pending:
			frappe.throw(
				_(
					"{0} Factory Desk order(s) have not gone Out for Delivery yet. Dispatch or cancel them "
					"first; switching the desk off now would strand them."
				).format(pending)
			)
		if desk:
			frappe.db.set_value("POS Profile", desk, "disabled", 1)
		frappe.db.set_single_value(SETTINGS, SETTING_ENABLED, 0)
	_branches.clear_cache()
	_comment(
		_("{0} switched the Factory Desk {1} (from the app).").format(
			_session_user(), _("on") if want else _("off")
		)
	)
	return want


def _comment(content: str) -> None:
	try:
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": SETTINGS,
				"reference_name": SETTINGS,
				"content": content,
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: settings comment failed")


# ---------------------------------------------------------------------------
# Setup (migrate patch + after_migrate; create-only, never raises)
# ---------------------------------------------------------------------------


def ensure_profile_type_field() -> bool:
	"""Create ``POS Profile.custom_profile_type`` if missing; True when created.

	The fixture defines it too, but fixtures sync at the very END of a migrate,
	after the post_model_sync patch that needs the column. Same name as the
	fixture row (``POS Profile-custom_profile_type``), so the later fixture sync
	updates this record instead of colliding with it.
	"""
	try:
		from jarz_pos.utils.cleanup import _ensure_custom_field

		return _ensure_custom_field(
			dt="POS Profile",
			fieldname=_branches.PROFILE_TYPE_FIELD,
			label="Profile Type",
			fieldtype="Select",
			insert_after="company",
			options="\n".join(_branches.PROFILE_TYPES),
			default=_branches.TYPE_BRANCH,
			in_standard_filter=1,
			description="Branch: a retail branch. Factory Desk: B2B orders shipped from the factory store "
			"(no shift, no slot grid, kept out of every branch-only screen).",
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: profile type field failed")
		return False


def ensure_factory_desk() -> dict[str, list[str]]:
	"""The desk profile and its till, if missing. Idempotent, create-only, never raises.

	Never modifies an existing record: a profile already named "Factory Desk"
	that is NOT typed a desk is left alone (it is somebody's branch), and a desk
	a manager adjusted keeps every change.
	"""
	log: dict[str, list[str]] = {"created": [], "existing": [], "skipped": []}
	try:
		if ensure_profile_type_field():
			log["created"].append("POS Profile-custom_profile_type")
		_branches.clear_cache()
		warehouse = _ff.get_factory_warehouse()
		if not warehouse:
			log["skipped"].append("Factory Finished-Goods Store not set")
			return log
		company = _clean(frappe.db.get_value("Warehouse", warehouse, "company"))
		if not company:
			log["skipped"].append(f"warehouse {warehouse} has no company")
			return log
		_ensure_till_account(company, log)
		_ensure_desk_profile(warehouse, company, log)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: setup failed")
		log["skipped"].append("setup failed (see Error Log)")
	finally:
		_branches.clear_cache()
	try:
		frappe.logger("factory_desk", allow_site=True).warning(f"factory_desk setup: {log}")
	except Exception:
		pass
	return log


def ensure_factory_desk_after_migrate() -> None:
	"""after_migrate entry: same as :func:`ensure_factory_desk`, committed."""
	log = ensure_factory_desk()
	if log.get("created"):
		try:
			frappe.db.commit()
		except Exception:
			pass


def _ensure_till_account(company: str, log: dict[str, list[str]]) -> str | None:
	existing = frappe.db.get_value(
		"Account", {"company": company, "account_name": DESK_TILL_NAME, "is_group": 0}, "name"
	)
	if existing:
		log["existing"].append(existing)
		return existing
	parent = frappe.db.get_value(
		"Account", {"company": company, "account_name": ACCOUNTS.CASH_IN_HAND, "is_group": 1}, "name"
	)
	if not parent:
		log["skipped"].append(f"no {ACCOUNTS.CASH_IN_HAND} group for {company}")
		return None
	try:
		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": DESK_TILL_NAME,
				"parent_account": parent,
				"company": company,
				"root_type": "Asset",
				"report_type": "Balance Sheet",
				"account_type": "Cash",
				"is_group": 0,
				"account_currency": frappe.db.get_value("Company", company, "default_currency"),
			}
		)
		doc.flags.ignore_permissions = True
		doc.insert()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: till account failed")
		log["skipped"].append("till account insert failed")
		return None
	log["created"].append(doc.name)
	return doc.name


def _field_ready() -> bool:
	"""True once the POS Profile table carries ``custom_profile_type`` (a separate seam for tests)."""
	try:
		return bool(frappe.db.has_column("POS Profile", _branches.PROFILE_TYPE_FIELD))
	except Exception:
		return False


def _template_profile(company: str) -> str | None:
	"""The enabled branch of ``company`` the desk copies its setup from (first by name)."""
	names = frappe.get_all(
		"POS Profile", filters={"disabled": 0, "company": company}, pluck="name", order_by="name asc"
	)
	branches = [n for n in _branches.exclude_desks(list(names or [])) if n]
	return branches[0] if branches else None


def _ensure_desk_profile(warehouse: str, company: str, log: dict[str, list[str]]) -> str | None:
	existing = _branches.any_desk_profile()
	if existing:
		log["existing"].append(f"POS Profile {existing}")
		return existing
	if frappe.db.exists("POS Profile", DESK_PROFILE_NAME):
		log["skipped"].append(f"POS Profile {DESK_PROFILE_NAME} exists but is not typed Factory Desk; left alone")
		return None
	if not _field_ready():
		# Without the type column the new profile would be saved untyped, i.e. as a
		# BRANCH: every exclusion would miss it. Better no desk than that.
		log["skipped"].append("POS Profile.custom_profile_type missing; desk not created")
		return None
	template = _template_profile(company)
	if not template:
		log["skipped"].append(f"no enabled branch POS Profile of {company} to copy the setup from")
		return None
	src = frappe.get_doc("POS Profile", template)

	doc = frappe.new_doc("POS Profile")
	doc.set("__newname", DESK_PROFILE_NAME)
	doc.name = DESK_PROFILE_NAME
	for field in _COPIED_FIELDS:
		value = src.get(field)
		if value not in (None, ""):
			doc.set(field, value)
	doc.company = company
	doc.warehouse = warehouse
	# Disabled until a manager switches the desk on in the app.
	doc.disabled = 1
	doc.set(_branches.PROFILE_TYPE_FIELD, _branches.TYPE_FACTORY_DESK)
	for row in src.get("payments") or []:
		doc.append(
			"payments",
			{
				"mode_of_payment": row.get("mode_of_payment"),
				"default": row.get("default"),
				"allow_in_returns": row.get("allow_in_returns"),
			},
		)
	if doc.get("payments") and not any(int(r.get("default") or 0) for r in doc.payments):
		doc.payments[0].default = 1
	# The cart lists products by the profile's item groups: without them the desk sells nothing.
	for row in src.get("item_groups") or []:
		doc.append("item_groups", {"item_group": row.get("item_group")})
	for row in src.get("customer_groups") or []:
		doc.append("customer_groups", {"customer_group": row.get("customer_group")})
	try:
		doc.flags.ignore_permissions = True
		doc.insert(ignore_permissions=True)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: desk profile failed")
		log["skipped"].append("desk profile insert failed")
		return None
	log["created"].append(f"POS Profile {doc.name} (copied from {template})")
	return doc.name


# ---------------------------------------------------------------------------
# The till (no shift; a weekly count instead)
# ---------------------------------------------------------------------------


def can_count_till(user: str | None = None) -> bool:
	"""JARZ Manager / System Manager / Administrator, or a line-manager-tier PERMANENT desk member.

	Permanent, not a day access: a day grant is for working the desk, not for
	signing off its cash (same rule as ``branch_access.manageable_profiles``).
	"""
	user = user or _session_user()
	if not user or user == "Guest":
		return False
	if user == ROLES.ADMINISTRATOR:
		return True
	roles = _roles(user)
	if roles & TILL_COUNT_ROLES:
		return True
	if not roles & ROLES.LINE_MANAGER_TIER:
		return False
	desk = _branches.any_desk_profile()
	if not desk:
		return False
	try:
		from jarz_pos.services.branch_access import _is_permanent_member

		return bool(_is_permanent_member(user, desk))
	except Exception:
		return False


def _can_view_till(user: str | None = None) -> bool:
	user = user or _session_user()
	if can_count_till(user):
		return True
	if _roles(user) & ROLES.MANAGER:
		return True
	return is_desk_member(user)


def _desk_company() -> str | None:
	desk = _branches.any_desk_profile()
	company = None
	if desk:
		try:
			company = frappe.db.get_value("POS Profile", desk, "company")
		except Exception:
			company = None
	return _clean(company) or _ff.default_company()


def till_account(company: str | None = None) -> str | None:
	"""The desk's cash till: the leaf named like the desk profile. None when missing."""
	company = _clean(company) or _desk_company()
	if not company:
		return None
	names = []
	desk = _branches.any_desk_profile()
	if desk:
		names.append(desk)
	if DESK_TILL_NAME not in names:
		names.append(DESK_TILL_NAME)
	for name in names:
		try:
			account = frappe.db.get_value(
				"Account", {"company": company, "account_name": name, "is_group": 0}, "name"
			)
		except Exception:
			account = None
		if _clean(account):
			return account
	return None


def _balance(account: str, company: str | None) -> float:
	from erpnext.accounts.utils import get_balance_on

	return _r2(get_balance_on(account=account, company=company, date=frappe.utils.nowdate()))


def _full_name(user: str | None) -> str | None:
	if not user:
		return None
	try:
		return frappe.db.get_value("User", user, "full_name") or user
	except Exception:
		return user


def _count_rows(account: str | None, limit: int) -> list[dict[str, Any]]:
	if not account:
		return []
	try:
		rows = frappe.get_all(
			TILL_COUNT_DOCTYPE,
			filters={"till_account": account},
			fields=[
				"name",
				"posting_date",
				"expected_amount",
				"counted_amount",
				"difference",
				"journal_entry",
				"remarks",
				"counted_by",
				"creation",
			],
			order_by="posting_date desc, creation desc",
			limit_page_length=limit,
		)
	except Exception:
		return []
	return [dict(r) for r in rows or []]


def _count_payload(row: dict[str, Any]) -> dict[str, Any]:
	return {
		"name": row.get("name"),
		"posting_date": str(row.get("posting_date") or "")[:10] or None,
		"expected_amount": _r2(row.get("expected_amount")),
		"counted_amount": _r2(row.get("counted_amount")),
		"difference": _r2(row.get("difference")),
		"journal_entry": row.get("journal_entry") or None,
		"remarks": row.get("remarks") or None,
		"counted_by": row.get("counted_by"),
		"counted_by_name": _full_name(row.get("counted_by")),
	}


def till_status() -> dict[str, Any]:
	"""``{till_account, balance, last_count, days_since_count, can_count}`` for the caller.

	Never raises for an ordinary user: someone with no business seeing the
	till gets the same keys, empty, with ``can_count: False``, so the app can
	hide the screen without an error dialog.
	"""
	user = _session_user()
	can_count = can_count_till(user)
	empty = {
		"till_account": None,
		"balance": None,
		"last_count": None,
		"days_since_count": None,
		"can_count": False,
	}
	if not (can_count or _can_view_till(user)):
		return empty
	company = _desk_company()
	account = till_account(company)
	if not account:
		return {**empty, "can_count": can_count}
	try:
		balance = _balance(account, company)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: till balance failed")
		balance = None
	last_rows = _count_rows(account, 1)
	last = last_rows[0] if last_rows else None
	days = None
	last_payload = None
	if last:
		last_payload = {
			"date": str(last.get("posting_date") or "")[:10] or None,
			"counted": _r2(last.get("counted_amount")),
			"difference": _r2(last.get("difference")),
			"by": _full_name(last.get("counted_by")),
		}
		try:
			days = (
				frappe.utils.getdate(frappe.utils.nowdate()) - frappe.utils.getdate(last.get("posting_date"))
			).days
		except Exception:
			days = None
	return {
		"till_account": account,
		"balance": balance,
		"last_count": last_payload,
		"days_since_count": days,
		"can_count": can_count,
	}


def till_counts(limit: Any = 20) -> list[dict[str, Any]]:
	"""The desk till's counts, newest first."""
	if not _can_view_till():
		frappe.throw(_("Not permitted: the Factory Desk till is for managers."), frappe.PermissionError)
	try:
		limit = max(1, min(int(limit or 20), MAX_TILL_COUNTS))
	except (TypeError, ValueError):
		limit = 20
	return [_count_payload(r) for r in _count_rows(till_account(), limit)]


def _parse_amount(value: Any) -> float:
	try:
		amount = float(value)
	except (TypeError, ValueError):
		frappe.throw(_("Enter the cash you counted as a number."))
	if not math.isfinite(amount) or amount < 0:
		frappe.throw(_("The counted cash cannot be negative."))
	return round(amount, 2)


def _existing_count(client_request_id: str | None) -> dict[str, Any] | None:
	if not client_request_id:
		return None
	try:
		name = frappe.db.get_value(TILL_COUNT_DOCTYPE, {"client_request_id": client_request_id}, "name")
	except Exception:
		name = None
	if not name:
		return None
	row = frappe.db.get_value(
		TILL_COUNT_DOCTYPE,
		name,
		[
			"name",
			"posting_date",
			"expected_amount",
			"counted_amount",
			"difference",
			"journal_entry",
			"remarks",
			"counted_by",
		],
		as_dict=True,
	)
	return dict(row) if row else {"name": name}


def _over_short_account(company: str) -> str:
	"""The Cash Over/Short account a branch drawer's close posts to (same resolver)."""
	from jarz_pos.api.shift import _get_or_create_cash_over_short_account

	return _get_or_create_cash_over_short_account(company)


def _post_difference_je(
	*, company: str, till: str, difference: float, expected: float, counted: float, count_name: str
) -> str:
	"""Book the count's difference: over = Dr till / Cr Over-Short; short = the reverse.

	Mirrors ``api.shift._create_discrepancy_journal_entry`` so a desk count and
	a branch close read the same way on the Cash Over/Short ledger.
	"""
	over_short = _over_short_account(company)
	amount = abs(_r2(difference))
	je = frappe.new_doc("Journal Entry")
	je.voucher_type = "Journal Entry"
	je.company = company
	je.posting_date = frappe.utils.nowdate()
	je.user_remark = _(
		"Factory Desk till count {0}: expected {1}, counted {2}, difference {3}"
	).format(count_name, expected, counted, _r2(difference))
	if difference > 0:
		je.append("accounts", {"account": till, "debit_in_account_currency": amount, "credit_in_account_currency": 0})
		je.append(
			"accounts", {"account": over_short, "debit_in_account_currency": 0, "credit_in_account_currency": amount}
		)
	else:
		je.append(
			"accounts", {"account": over_short, "debit_in_account_currency": amount, "credit_in_account_currency": 0}
		)
		je.append("accounts", {"account": till, "debit_in_account_currency": 0, "credit_in_account_currency": amount})
	je.flags.ignore_permissions = True
	je.insert(ignore_permissions=True)
	je.submit()
	return je.name


def record_till_count(
	counted_amount: Any, remarks: str | None = None, client_request_id: str | None = None
) -> dict[str, Any]:
	"""Count the desk till: record expected vs counted and book the difference.

	* ``expected`` is the till's ledger balance at the moment of the count, read
	  under a row lock on the till account so two counts cannot both book the
	  same difference.
	* A non-zero difference posts one Journal Entry against Cash Over/Short; a
	  zero difference posts none but the count is still recorded (it is the
	  proof the cash was checked).
	* ``client_request_id`` makes a retry return the first count instead of
	  booking the difference twice.
	"""
	if not can_count_till():
		frappe.throw(
			_("Not permitted: only a JARZ Manager or a line manager of the Factory Desk can count its till."),
			frappe.PermissionError,
		)
	amount = _parse_amount(counted_amount)
	crid = _clean(client_request_id)[:140] or None
	prior = _existing_count(crid)
	if prior:
		return {**_count_payload(prior), "deduplicated": True}

	company = _desk_company()
	account = till_account(company)
	if not account:
		frappe.throw(_("The Factory Desk till account was not found. Run the setup (bench migrate) first."))

	# Serialise counts of this till: the balance read and the JE must not interleave.
	frappe.db.sql("SELECT name FROM `tabAccount` WHERE name = %s FOR UPDATE", (account,))
	expected = _balance(account, company)
	difference = _r2(amount - expected)

	doc = frappe.get_doc(
		{
			"doctype": TILL_COUNT_DOCTYPE,
			"till_account": account,
			"pos_profile": _branches.any_desk_profile(),
			"posting_date": frappe.utils.nowdate(),
			"expected_amount": expected,
			"counted_amount": amount,
			"difference": difference,
			"remarks": _clean(remarks) or None,
			"counted_by": _session_user(),
			"client_request_id": crid,
		}
	)
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		prior = _existing_count(crid)
		if prior:
			return {**_count_payload(prior), "deduplicated": True}
		raise

	journal_entry = None
	if abs(difference) >= 0.005:
		journal_entry = _post_difference_je(
			company=company,
			till=account,
			difference=difference,
			expected=expected,
			counted=amount,
			count_name=doc.name,
		)
		doc.db_set("journal_entry", journal_entry, update_modified=False)

	return {
		**_count_payload(
			{
				"name": doc.name,
				"posting_date": doc.get("posting_date"),
				"expected_amount": expected,
				"counted_amount": amount,
				"difference": difference,
				"journal_entry": journal_entry,
				"remarks": doc.get("remarks"),
				"counted_by": doc.get("counted_by"),
			}
		),
		"till_account": account,
		"deduplicated": False,
	}


# ---------------------------------------------------------------------------
# Production demand (daily plan + production board)
# ---------------------------------------------------------------------------


def annotate_b2b_demand(items: Any, code_key: str = "item_code") -> Any:
	"""Add ``b2b_committed_qty`` / ``b2b_order_count`` / ``b2b_next_delivery_date`` to each item.

	Booked, undispatched factory orders (desk and phase-1 alike) are CONFIRMED
	demand: the jars are sold, only not yet made or not yet out. Mutates the item
	dicts in place and returns the same list, so a caller (and its cache) keeps
	its object identity. With no factory store configured nothing is added at
	all, so a site without the feature returns exactly what it did. Never raises.
	"""
	try:
		if not items or not _ff.get_factory_warehouse():
			return items
		codes = [i.get(code_key) for i in items if isinstance(i, dict) and i.get(code_key)]
		demand = _ff.committed_factory_demand(codes)
		for item in items:
			if not isinstance(item, dict):
				continue
			info = demand.get(str(item.get(code_key) or "")) or {}
			item["b2b_committed_qty"] = float(info.get("qty") or 0.0)
			item["b2b_order_count"] = int(info.get("orders") or 0)
			item["b2b_next_delivery_date"] = info.get("next_delivery_date")
	except Exception:
		frappe.log_error(frappe.get_traceback(), "factory_desk: production demand failed")
	return items


def with_b2b_demand(payload: Any) -> Any:
	"""``payload`` (``{"items": [...]}``) with :func:`annotate_b2b_demand` applied; same object."""
	if isinstance(payload, dict) and isinstance(payload.get("items"), list):
		annotate_b2b_demand(payload["items"])
	return payload
