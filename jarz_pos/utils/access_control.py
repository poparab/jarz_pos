"""Centralised branch (POS Profile) access control and shift enforcement.

Before this module there were two independent answers to "which branches may
this user touch?":

* ``jarz_pos.api.kanban._get_current_user_pos_profiles`` — POS Profile User
  links only, no role bypass.
* ``jarz_pos.api.manager._current_user_allowed_profiles`` — same, but System
  Manager / POS Manager silently received *every* profile.

The two disagreed, so a manager could list an order in the manager feed and
then get a 403 opening the same order on the board.  Everything now resolves
through :func:`get_user_pos_profiles`.

Branch membership is the POS Profile User child table — a manager is scoped
exactly like a staff member and must be added to the branch.  ``Administrator``
is the single escape hatch so support access and background jobs keep working.

Shift enforcement lives here too because it asks the same question one step
further: not just "is this your branch?" but "is your branch open right now?".
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Optional

import frappe
from frappe import _

#: Users that bypass branch scoping entirely.
UNRESTRICTED_USERS = {"Administrator"}

#: ``frappe.flags`` that mean we are running outside a real user session.
#:
#: ``in_test`` is deliberately absent. Including it switched branch scoping off
#: for the whole test run, so no test could ever exercise the guard — the first
#: test written against it failed for that reason. Test suites run as
#: ``Administrator``, which is already unrestricted, so nothing needs the flag.
_SYSTEM_CONTEXT_FLAGS = (
	"in_install",
	"in_migrate",
	"in_patch",
	"in_import",
	"in_setup_wizard",
)


class BranchAccessError(frappe.PermissionError):
	"""Raised when a user acts on an invoice outside their assigned branches."""


class ShiftRequiredError(frappe.ValidationError):
	"""Raised when a cash/stock action is attempted with no open shift.

	Frappe surfaces the class name as ``exc_type`` on the JSON error response,
	which is what lets the Flutter client route the user to Start Shift instead
	of showing a generic red toast.
	"""


# ---------------------------------------------------------------------------
# Context helpers
# ---------------------------------------------------------------------------


def _is_system_context() -> bool:
	"""True when running under migrate/install/test rather than a user request."""
	flags = getattr(frappe, "flags", None)
	if flags is None:
		return False
	return any(bool(getattr(flags, flag, False)) for flag in _SYSTEM_CONTEXT_FLAGS)


def is_unrestricted_user(user: str | None = None) -> bool:
	"""True when *user* bypasses branch scoping (Administrator or system context)."""
	resolved = user or frappe.session.user
	return resolved in UNRESTRICTED_USERS or _is_system_context()


def _request_cache() -> dict[str, Any] | None:
	"""Per-request cache dict.

	Deliberately ``frappe.local`` rather than a module-level dict: a module-level
	cache is shared across users inside one worker process and has already
	caused cross-user leakage here once.
	"""
	cache = getattr(frappe.local, "jarz_access_cache", None)
	if cache is None:
		try:
			cache = {}
			frappe.local.jarz_access_cache = cache
		except Exception:
			return None
	return cache if isinstance(cache, dict) else None


# ---------------------------------------------------------------------------
# Branch resolution
# ---------------------------------------------------------------------------


def get_user_pos_profiles(user: str | None = None) -> list[str]:
	"""Return the enabled POS Profiles *user* is assigned to.

	Assignment is the POS Profile User child table for everyone, managers
	included.  ``Administrator`` receives every enabled profile.

	Returns an empty list when the user is assigned to no branch — callers that
	need a hard failure should use :func:`ensure_user_pos_profiles`.
	"""
	resolved = user or frappe.session.user
	if not resolved or resolved == "Guest":
		return []

	cache = _request_cache()
	cache_key = f"pos_profiles::{resolved}"
	if cache is not None and cache_key in cache:
		return list(cache[cache_key])

	profiles: list[str] = []
	try:
		if is_unrestricted_user(resolved):
			profiles = frappe.get_all("POS Profile", filters={"disabled": 0}, pluck="name") or []
		else:
			linked = (
				frappe.get_all(
					"POS Profile User",
					filters={"user": resolved, "parenttype": "POS Profile"},
					pluck="parent",
				)
				or []
			)
			if linked:
				profiles = (
					frappe.get_all(
						"POS Profile",
						filters={"name": ["in", list(set(linked))], "disabled": 0},
						pluck="name",
					)
					or []
				)
	except Exception:
		# Never fail the caller on a lookup error, but never fail *invisibly*
		# either — a silent [] here reads as "assigned to no branch" and would
		# hide the real cause behind an empty board.
		frappe.log_error(
			frappe.get_traceback(),
			f"Failed to resolve POS Profiles for {resolved}",
		)
		return []

	profiles = sorted({str(p).strip() for p in profiles if str(p or "").strip()})
	if cache is not None:
		cache[cache_key] = list(profiles)
	return profiles


def ensure_user_pos_profiles(
	user: str | None = None,
	*,
	action_label: str = "this action",
) -> list[str]:
	"""Like :func:`get_user_pos_profiles` but throws when the user has no branch.

	Used by write paths.  Read paths generally prefer the soft variant so the
	board can render an explanatory empty state rather than an error dialog.
	"""
	profiles = get_user_pos_profiles(user)
	if not profiles:
		frappe.throw(
			_(
				"You are not assigned to any branch (POS Profile), so {0} is not "
				"available. Ask a manager to add you to a branch."
			).format(action_label),
			BranchAccessError,
			title=_("No Branch Assigned"),
		)
	return profiles


def get_invoice_branch(inv: Any) -> str:
	"""Return the operational branch of an invoice.

	``custom_kanban_profile`` is the source of truth — ``pos_profile`` is frozen
	at submit and goes stale the moment an order is transferred between branches.
	"""
	if inv is None:
		return ""
	getter = inv.get if hasattr(inv, "get") else None
	if getter is None:
		return ""
	return str(getter("custom_kanban_profile") or getter("pos_profile") or "").strip()


def ensure_profile_scoped_invoice_access(
	inv: Any,
	*,
	action_label: str,
	extra_profiles: Sequence[str] | None = None,
) -> None:
	"""Assert the current user may act on *inv*'s branch.

	``extra_profiles`` covers actions that name a second branch (an amendment
	that re-targets a profile); every named branch must be one of the user's.
	"""
	if is_unrestricted_user():
		return

	allowed = set(ensure_user_pos_profiles(action_label=action_label))

	required: list[str] = []
	branch = get_invoice_branch(inv)
	if branch:
		required.append(branch)
	for profile in extra_profiles or []:
		cleaned = str(profile or "").strip()
		if cleaned:
			required.append(cleaned)

	unauthorized = sorted({p for p in required if p not in allowed})
	if unauthorized:
		frappe.throw(
			_(
				"Not permitted: {0} is limited to the branches you are assigned "
				"to. This order belongs to {1}."
			).format(action_label, ", ".join(unauthorized)),
			BranchAccessError,
			title=_("Wrong Branch"),
		)


def get_users_for_pos_profiles(profiles: Sequence[str]) -> list[str]:
	"""Return the users assigned to any of *profiles*.

	Used to address realtime events at the branch that owns an order instead of
	broadcasting them to every logged-in device.

	Disabled profiles are excluded, matching :func:`get_user_pos_profiles`. The
	two are opposite ends of the same rule — without this, a closed branch would
	still push live events to users who can no longer load those orders at all.
	"""
	requested = sorted({str(p).strip() for p in (profiles or []) if str(p or "").strip()})
	if not requested:
		return []

	try:
		filtered = (
			frappe.get_all(
				"POS Profile",
				filters={"name": ["in", requested], "disabled": 0},
				pluck="name",
			)
			or []
		)
		if not filtered:
			return []

		rows = (
			frappe.get_all(
				"POS Profile User",
				filters={"parent": ["in", filtered], "parenttype": "POS Profile"},
				fields=["user"],
			)
			or []
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Failed to load POS Profile users")
		return []

	users: list[str] = []
	seen: set[str] = set()
	for row in rows:
		user = row.get("user")
		if user and user not in seen:
			seen.add(user)
			users.append(user)
	return users


# ---------------------------------------------------------------------------
# Shift enforcement
# ---------------------------------------------------------------------------


def user_requires_pos_shift(user: str | None = None) -> bool:
	"""True when *user* must have an open shift to move cash or stock.

	Driven by ``User.custom_require_pos_shift`` — the same flag the Flutter
	client reads — so back end and front end cannot disagree about who is
	exempt.  Unrestricted users are never gated.
	"""
	resolved = user or frappe.session.user
	if not resolved or is_unrestricted_user(resolved):
		return False

	cache = _request_cache()
	cache_key = f"require_shift::{resolved}"
	if cache is not None and cache_key in cache:
		return bool(cache[cache_key])

	try:
		required = bool(int(frappe.db.get_value("User", resolved, "custom_require_pos_shift") or 0))
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"Failed to read custom_require_pos_shift for {resolved}",
		)
		required = False

	if cache is not None:
		cache[cache_key] = required
	return required


def get_open_shift_for_profile(pos_profile: str) -> dict[str, Any] | None:
	"""Return the open POS Opening Entry on *pos_profile*, or None.

	Queried directly rather than through ``jarz_pos.api.shift`` to keep that
	module free to import this one.
	"""
	profile = str(pos_profile or "").strip()
	if not profile:
		return None

	try:
		rows = (
			frappe.get_all(
				"POS Opening Entry",
				filters={"pos_profile": profile, "status": "Open", "docstatus": 1},
				fields=["name", "user", "pos_profile", "period_start_date"],
				order_by="period_start_date desc, modified desc",
				limit=1,
			)
			or []
		)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			f"Failed to look up open shift for {profile}",
		)
		return None

	return rows[0] if rows else None


def ensure_open_shift(pos_profile: str, *, action_label: str) -> None:
	"""Assert *pos_profile* has an open shift before money or stock moves.

	The check is "is this branch open?", not "did *you* open it?".  A branch can
	only hold one shift at a time, so requiring the caller to be the opener
	would lock out every other staff member working that branch.  What matters
	for the books is that the cash lands inside a shift window that somebody
	will be held to at close.

	Only applies to users carrying ``custom_require_pos_shift``; managers and
	back-office users configured without the flag are unaffected.

	Never for the Factory Desk: the desk has no shift at all (owner,
	2026-12-10; its cash goes to the regular cash account), so a shift could never be
	open and every desk action would be refused. Checked after the user flag so
	a user who needs no shift costs no extra read (feature factory-desk).
	"""
	profile = str(pos_profile or "").strip()
	if not profile or not user_requires_pos_shift():
		return

	from jarz_pos.utils.branches import is_factory_desk

	if is_factory_desk(profile):
		return

	if get_open_shift_for_profile(profile):
		return

	frappe.throw(
		_(
			"No open shift on branch {0}, so {1} is not allowed. Start a shift " "on this branch first."
		).format(profile, action_label),
		ShiftRequiredError,
		title=_("Shift Required"),
	)


def ensure_open_shift_for_invoice(inv: Any, *, action_label: str) -> None:
	""":func:`ensure_open_shift` for the branch that owns *inv*."""
	ensure_open_shift(get_invoice_branch(inv), action_label=action_label)


class ClosedShiftError(frappe.ValidationError):
	"""Raised when an action would rewrite the books of an already-closed shift.

	Distinct from :class:`ShiftRequiredError`: that one means "open a shift and
	retry", this one means "this can never be retried — use the return
	workflow", so the client must not offer a Start Shift affordance.
	"""


def find_closed_shift_covering(voucher_creation: Any) -> dict[str, Any] | None:
	"""Return the submitted POS Closing Entry whose window contains *voucher_creation*.

	Window only, for ANY branch. To decide whether a voucher may be cancelled use
	:func:`find_closed_shift_for_voucher`, which also requires the voucher to post
	to that shift's till; this one is its fallback when the ledger is unreadable.

	``jarz_pos.api.shift._get_shift_account_movements`` buckets a shift's cash
	movements by GL Entry ``creation`` between the shift's start and end, and
	filters ``is_cancelled = 0``.  Cancelling a voucher created inside a window
	that has already been closed therefore *retroactively* removes its rows from
	that closed shift — the reconciliation and the Cash-Over/Short journal entry
	posted at close stop matching the ledger they were computed from.

	Matching on the closing entry's own window (rather than the opening entry's
	start plus "now") is what makes this precise: an opening entry that is still
	open has no closing row, so a live shift never matches here and normal
	same-shift cancellations stay allowed.
	"""
	if not voucher_creation:
		return None

	try:
		rows = (
			frappe.get_all(
				"POS Closing Entry",
				filters={
					"docstatus": 1,
					"period_start_date": ["<=", voucher_creation],
					"period_end_date": [">=", voucher_creation],
				},
				fields=["name", "pos_profile", "period_start_date", "period_end_date"],
				limit=1,
			)
			or []
		)
	except Exception:
		# A detection failure must not silently permit the corrupting cancel,
		# but must not raise on its own either — the caller treats None as
		# "no closed shift found" and other guards still apply.
		frappe.log_error(
			frappe.get_traceback(),
			"find_closed_shift_covering failed",
		)
		return None

	return rows[0] if rows else None


def _voucher_ledger_accounts(doctype: str, name: str) -> set[str]:
	"""Every account *doctype* *name* currently posts to (live GL rows only)."""
	rows = (
		frappe.get_all(
			"GL Entry",
			filters={"voucher_type": doctype, "voucher_no": name, "is_cancelled": 0},
			fields=["account"],
			limit_page_length=0,
		)
		or []
	)
	return {str(row.get("account")).strip() for row in rows if row.get("account")}


def find_closed_shift_reconciling(voucher_creation: Any, accounts: Iterable[str]) -> dict[str, Any] | None:
	"""Return a closed shift that covers *voucher_creation* AND reconciles one of *accounts*.

	A shift reconciles exactly one account: its till, the account named after the
	POS Profile (``jarz_pos.api.shift._resolve_pos_profile_account``, the same
	resolver ``_get_shift_account_movements`` is fed from). Cancelling a voucher
	can only rewrite a closed shift's totals if it posts to that till, so this is
	the precise form of :func:`find_closed_shift_covering`:

	* it ignores other branches' shifts that merely close over the same minutes
	  (Woo #19201 was refused on a Dokki shift although it was a Nasr City order);
	* it ignores money that never touched a till — a Kashier / InstaPay / bank
	  receipt appears in no shift's reconciliation.

	Every covering entry is enumerated, not one arbitrary row: several branches
	close over the same window, and the first row is usually not the right one.
	Fails open on a lookup error, like :func:`find_closed_shift_covering`.
	"""
	wanted = {str(acc).strip() for acc in (accounts or []) if acc}
	if not voucher_creation or not wanted:
		return None
	try:
		from jarz_pos.api.shift import _resolve_pos_profile_account

		rows = (
			frappe.get_all(
				"POS Closing Entry",
				filters={
					"docstatus": 1,
					"period_start_date": ["<=", voucher_creation],
					"period_end_date": [">=", voucher_creation],
				},
				fields=["name", "pos_profile", "company", "period_start_date", "period_end_date"],
				limit_page_length=0,
			)
			or []
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "find_closed_shift_reconciling failed")
		return None

	for row in rows:
		try:
			till = _resolve_pos_profile_account(row.get("company"), row.get("pos_profile"), None, None)
		except Exception:
			continue
		if till and str(till).strip() in wanted:
			return row
	return None


def find_closed_shift_for_voucher(doctype: str, name: str) -> dict[str, Any] | None:
	"""The closed shift whose reconciled totals cancelling *doctype* *name* would rewrite.

	``None`` when there is none: the voucher was booked in a shift that is still
	open, or its money never touched a closed shift's till. If the voucher's
	ledger accounts cannot be read, falls back to the stricter window-only
	:func:`find_closed_shift_covering`, so an unreadable ledger never widens what
	may be cancelled.
	"""
	if not doctype or not name:
		return None
	try:
		created = frappe.db.get_value(doctype, name, "creation")
	except Exception:
		return None
	if not created:
		return None
	try:
		accounts = _voucher_ledger_accounts(doctype, name)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "closed-shift guard: ledger lookup failed")
		return find_closed_shift_covering(created)
	return find_closed_shift_reconciling(created, accounts)


def assert_vouchers_not_in_closed_shift(
	vouchers: Sequence[Any],
	*,
	action_label: str,
) -> None:
	"""Refuse *action_label* when cancelling any of *vouchers* would rewrite a closed shift.

	*vouchers* is a sequence of ``(doctype, name)`` pairs. A voucher is refused
	only when it was booked inside a closed shift's window AND posts to that
	shift's till (see :func:`find_closed_shift_for_voucher`); the first hit aborts.
	"""
	for doctype, name in vouchers or []:
		if not doctype or not name:
			continue
		closed = find_closed_shift_for_voucher(doctype, name)
		if not closed:
			continue
		frappe.throw(
			_(
				"{0} {1} was booked inside shift {2}, which is already closed. "
				"{3} would rewrite that shift's reconciled totals. Use the "
				"return workflow instead."
			).format(doctype, name, closed.get("name"), action_label.capitalize()),
			ClosedShiftError,
			title=_("Shift Already Closed"),
		)
