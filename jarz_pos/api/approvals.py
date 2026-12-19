"""Everything waiting on the caller's approval, counted, for the side menu.

One call answers "does anything need me?" across every approval queue in the
app, so the drawer (and the badge on its menu button) can say so on every
screen without the manager opening five of them to find out.

Each queue reports only when the caller may actually act on it, using the SAME
role predicate its own endpoint enforces. That is the rule the drawer keeps
relearning: a count for a queue whose Approve button answers 403 is a promise
the screen cannot keep. The client therefore does no role logic of its own for
this indicator — a queue missing from the answer is one the caller cannot act on.

Counts only, no rows. The client polls this roughly once a minute while the app
is open, so every queue has to stay a ``COUNT(*)`` (plus, for the month-paged
screens, a single ``LIMIT 1`` read).

A failure in one queue never hides the others: it is logged and that queue is
left out, because a manager seeing four of five counts beats seeing none.
"""

from __future__ import annotations

from typing import Any, Optional

import frappe

from jarz_pos.constants import STATUS

#: Queue keys — the wire contract with the Flutter client
#: (``PendingApprovalQueue.key``). Renaming one silently drops that row there.
Q_EXPENSES = "expenses"
Q_EMPLOYEE_ADVANCES = "employee_advances"
Q_ITEM_REQUESTS = "item_requests"
Q_PAYMENT_RECEIPTS = "payment_receipts"
Q_CUSTOM_SHIPPING = "custom_shipping"
#: Task Board (``api.tasks``): open work on my plate, and cards waiting on my review.
Q_TASKS_ASSIGNED = "tasks_assigned"
Q_TASKS_REVIEW = "tasks_review"
#: B2B credit collections (``api.settlement_terms``): shops overdue or due today.
Q_CREDIT_COLLECTIONS = "credit_collections"
#: Branch Weekly Count (``api.branch_weekly_count``): staff counts waiting for a
#: line manager of the branch.
Q_BRANCH_COUNTS = "branch_counts"
#: Recurring checklists (``api.checklists``): today's checkpoints still to do at
#: the places I work, plus the ones set for me personally.
Q_CHECKLIST_DUE = "checklist_due"


#: One Error Log row per broken queue per this many seconds. The endpoint is
#: polled every minute by every manager, so an unthrottled persistent fault
#: would write thousands of identical rows a day.
_LOG_THROTTLE_SECONDS = 900


def _log(key: str) -> None:
	"""Throttled ``frappe.log_error`` that cannot itself raise (it can; see employee_advances._log)."""
	try:
		cache_key = f"jarz_pos:approvals_error:{key}"
		cache = frappe.cache()
		if cache.get_value(cache_key):
			return
		cache.set_value(cache_key, 1, expires_in_sec=_LOG_THROTTLE_SECONDS)
		frappe.log_error(
			title=f"get_pending_approvals: {key} queue failed",
			message=frappe.get_traceback(),
		)
	except Exception:
		pass


def _month_of(value: Any) -> str | None:
	text = str(value or "").strip()
	return text[:7] if len(text) >= 7 else None


# ── Queues ───────────────────────────────────────────────────────────────────
# Each returns None when the caller may not act on the queue, else a dict with
# at least ``count``. ``oldest_month`` is carried by the month-paged screens
# (Expenses, Advances): they open on the current month, so without it a request
# filed last month is counted here and invisible there.


def _expenses_queue() -> dict[str, Any] | None:
	from jarz_pos.api.expenses import _is_manager

	if not _is_manager():
		return None
	# ``status`` rather than docstatus alone: a rejected request stays a draft
	# (docstatus 0, status "Rejected"), and counting it would badge a request
	# there is nothing left to do about.
	filters = {"docstatus": 0, "status": STATUS.PENDING_APPROVAL}
	count = int(frappe.db.count("Jarz Expense Request", filters=filters) or 0)
	oldest = None
	if count:
		rows = frappe.get_all(
			"Jarz Expense Request",
			filters=filters,
			fields=["expense_month"],
			order_by="expense_month asc",
			limit=1,
		)
		oldest = _month_of(rows[0].get("expense_month")) if rows else None
	return {"count": count, "oldest_month": oldest}


def _employee_advances_queue() -> dict[str, Any] | None:
	from jarz_pos.api.employee_advances import _can_approve, hrms_available

	if not _can_approve() or not hrms_available():
		return None
	# A rejection deletes the draft, so every remaining draft is awaiting a
	# decision — the same reading the Advances screen's pending_count uses.
	filters = {"docstatus": 0}
	count = int(frappe.db.count("Employee Advance", filters=filters) or 0)
	oldest = None
	if count:
		rows = frappe.get_all(
			"Employee Advance",
			filters=filters,
			fields=["posting_date"],
			order_by="posting_date asc",
			limit=1,
		)
		oldest = _month_of(rows[0].get("posting_date")) if rows else None
	return {"count": count, "oldest_month": oldest}


def _item_requests_queue() -> dict[str, Any] | None:
	from jarz_pos.api import purchase_request

	# Reviewers only: "Accept" is the review action, and a requester's own open
	# requests are waiting on somebody else, not on them.
	if not purchase_request._can_review():
		return None
	filters: dict[str, Any] = {
		"material_request_type": "Purchase",
		"docstatus": 1,
		"status": ["in", list(purchase_request.OPEN_STATUSES)],
	}
	if purchase_request._has_ack_fields():
		filters["custom_jarz_acknowledged_at"] = ["is", "not set"]
	return {"count": int(frappe.db.count("Material Request", filters=filters) or 0)}


def _payment_receipts_queue() -> dict[str, Any] | None:
	from jarz_pos.api import payment_receipts

	# The confirm gate with no branch named answers "may this user confirm
	# anywhere"; the count is then limited to the caller's own branches exactly
	# as the receipts list is (an empty scope means none, never "all").
	if not payment_receipts._has_payment_receipt_confirm_access(None):
		return None
	scope = payment_receipts._receipt_branch_scope()
	if not scope:
		return {"count": 0}
	count = frappe.db.count(
		"POS Payment Receipt",
		filters={
			"status": payment_receipts.RECEIPT_STATUS_UNCONFIRMED,
			"pos_profile": ["in", scope],
		},
	)
	return {"count": int(count or 0)}


def _custom_shipping_queue() -> dict[str, Any] | None:
	from jarz_pos.api.custom_shipping import _can_approve_shipping

	if not _can_approve_shipping():
		return None
	# Mirrors get_pending_custom_shipping_requests, which the Manager Dashboard
	# lists from: the badge must not count fewer than the list it leads to.
	count = frappe.db.count("Custom Shipping Request", filters={"docstatus": 0, "status": "Pending"})
	return {"count": int(count or 0)}


def _task_board_viewer():
	"""The caller's Task Board viewer, or None when they are not a board user.

	Same gate the board itself enforces (``api.tasks._require_board``), so a
	task count never leads to a screen that answers 403.
	"""
	from jarz_pos.services import task_board

	viewer = task_board.get_viewer(frappe.session.user)
	return viewer if viewer.is_board_user else None


def _tasks_assigned_queue() -> dict[str, Any] | None:
	from jarz_pos.services import task_board

	viewer = _task_board_viewer()
	if viewer is None:
		return None
	# Two COUNT(*)s: open cards assigned to me + my open subtasks on live cards.
	return {"count": task_board.count_assigned_open(viewer.user)}


def _tasks_review_queue() -> dict[str, Any] | None:
	from jarz_pos.services import task_board

	viewer = _task_board_viewer()
	if viewer is None:
		return None
	# Cards In Review that this caller may approve: the ones they created, or
	# every one for a full-access user -- exactly set_status's approve rule.
	return {"count": task_board.count_review_waiting(viewer)}


def _credit_collections_queue() -> dict[str, Any] | None:
	from jarz_pos.api.manager import _has_manager_dashboard_access
	from jarz_pos.api.settlement_terms import count_collections_needing_attention

	# The credit-ledger read gate (credit._ensure_credit_ledger_access is this
	# predicate plus a throw), so the badge never leads to a 403.
	if not _has_manager_dashboard_access():
		return None
	# Customers whose settlement is overdue or due today, in the caller's
	# branches -- the top of get_collections_due. Cached per user (the badge is
	# polled every minute and this walks every open credit invoice).
	return {"count": int(count_collections_needing_attention() or 0)}


def _branch_counts_queue() -> dict[str, Any] | None:
	from jarz_pos.api import branch_weekly_count

	# Approvers only, and only the branches they can act on: the same predicate
	# and scope approve_weekly_count enforces, so the badge never leads to a
	# Review screen whose Approve button answers 403.
	# Reviewers too: they may reject a pending count (never approve it).
	if not (branch_weekly_count.is_count_approver() or branch_weekly_count.is_count_reviewer()):
		return None
	return {"count": branch_weekly_count.count_pending_in_scope()}


def _checklist_due_queue() -> dict[str, Any] | None:
	from jarz_pos.services import checklists as cl

	# Nobody who works nowhere and has no personal checkpoint today sees a tile.
	# No generation here: this is polled every minute and the 15-minute cycle
	# (plus every checklist load) already makes today's items.
	user = frappe.session.user
	now = frappe.utils.now_datetime()
	today = cl.business_date(now)
	locations = cl.my_locations(user, today)
	# ONE query over existing items: how many are mine at all today (decides the
	# tile) and how many of those are still open to tick.
	row = frappe.db.sql(
		"""
		SELECT COALESCE(SUM(assigned_user = %(user)s), 0),
		       COALESCE(SUM(status = 'Pending' AND closes_at > %(now)s), 0)
		FROM `tabJarz Checklist Item`
		WHERE period_start <= %(today)s AND period_end >= %(today)s
		  AND (assigned_user = %(user)s OR location IN %(locations)s)
		""",
		{"user": user, "now": now, "today": today, "locations": tuple(locations) or ("",)},
	)
	person_all, pending = (int(row[0][0]), int(row[0][1])) if row else (0, 0)
	if not locations and not person_all:
		return None
	return {"count": pending}


_QUEUES: list[tuple] = [
	(Q_EXPENSES, _expenses_queue),
	(Q_EMPLOYEE_ADVANCES, _employee_advances_queue),
	(Q_ITEM_REQUESTS, _item_requests_queue),
	(Q_PAYMENT_RECEIPTS, _payment_receipts_queue),
	(Q_CUSTOM_SHIPPING, _custom_shipping_queue),
	(Q_TASKS_ASSIGNED, _tasks_assigned_queue),
	(Q_TASKS_REVIEW, _tasks_review_queue),
	(Q_CREDIT_COLLECTIONS, _credit_collections_queue),
	(Q_BRANCH_COUNTS, _branch_counts_queue),
	(Q_CHECKLIST_DUE, _checklist_due_queue),
]


@frappe.whitelist()
def get_pending_approvals() -> dict[str, Any]:
	"""Counts of everything awaiting the caller's decision.

	Returns ``{"eligible", "total", "queues": [{"key", "count", ...}]}``.

	``eligible`` is False when the caller may act on no queue at all — the
	client stops polling for such a user instead of asking every minute for an
	answer that cannot change. ``queues`` lists every queue the caller may act
	on, including ones at zero, in a fixed order.
	"""
	queues: list[dict[str, Any]] = []
	eligible = False
	for key, build in _QUEUES:
		try:
			result = build()
		except Exception:
			_log(key)
			# The caller may well be entitled to this queue; staying eligible
			# keeps the client polling so the count returns once it recovers.
			eligible = True
			continue
		if result is None:
			continue
		eligible = True
		queues.append({"key": key, **result})
	return {
		"eligible": eligible,
		"total": sum(int(q.get("count") or 0) for q in queues),
		"queues": queues,
	}
