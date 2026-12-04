"""Recurring-checklist scheduler pass (cron ``*/15 * * * *``, site time Africa/Cairo).

One pass every quarter hour, in this order, each step in its own ``try`` so one
failure never costs the rest:

1. **Generate** today's Items for every active template (idempotent).
2. **Due soon** -- Pending items with an explicit due time inside the next
   60 minutes and not yet reminded: ONE digest push per location to the people
   working there today (rostered there + open-shift holders); a Person item goes
   to that person. Items with no due time (end of business day) are not
   "due soon" -- nobody wants a push at 03:00.
3. **Overdue** -- Pending items past ``due_at`` but still open and not yet
   alerted: ONE digest per location to the alert recipients (line managers of
   that branch + every manager).
4. **Missed** -- Pending items past ``closes_at`` become ``Missed`` (on time,
   always). One that was never overdue-alerted (a daily item with no due time
   simply runs out of day) goes in a "missed" digest.

Quiet hours: the two MANAGER digests (overdue, missed) are only sent 09:00 ->
23:59 site time. Anything that crossed its line in the night keeps its flags
unset and goes out in the first run after 09:00 (the missed digest then says
"yesterday"). The staff due-soon rule is unchanged.

What was sent is written on the rows (``reminded_due_soon``, ``alerted_overdue``,
``alerted_missed``) BEFORE the push is queued, so a re-run never sends twice.
The decisions are the pure functions in ``services.checklists``; this module
reads, writes the bookkeeping and queues. Capped (``CYCLE_BATCH_CAP``), never raises.
"""

from __future__ import annotations

import datetime
from typing import Any

import frappe

from jarz_pos.services import checklists as cl

ITEM_FIELDS = [
	"name",
	"title",
	"location",
	"assigned_user",
	"status",
	"period_start",
	"due_at",
	"closes_at",
	"reminded_due_soon",
	"alerted_overdue",
	"alerted_missed",
]


def _safe_log(title: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), title[:140])
	except Exception:
		pass


def _queue(
	event: str,
	location: str,
	recipients,
	title: str,
	body: str,
	item: str | None = None,
	key: str = "",
) -> bool:
	from jarz_pos.api.notifications import enqueue_checklist_notification

	return bool(enqueue_checklist_notification(event, location, recipients, title, body, item, key))


def _group(rows: list[Any]) -> dict[tuple[str, str], list[Any]]:
	"""Rows by target: ('location', loc) or ('user', user)."""
	groups: dict[tuple[str, str], list[Any]] = {}
	for row in rows:
		if row.get("location"):
			groups.setdefault(("location", row["location"]), []).append(row)
		elif row.get("assigned_user"):
			groups.setdefault(("user", row["assigned_user"]), []).append(row)
	return groups


def _digest(
	event: str,
	groups: dict[tuple[str, str], list[Any]],
	today: datetime.date,
	summary: dict[str, int],
	yesterday: bool = False,
) -> None:
	"""One push per group. *event* decides the recipients: floor staff for due_soon, alert recipients otherwise."""
	for (kind, target), rows in groups.items():
		try:
			if kind == "location":
				label = cl.location_label(target)
				recipients = (
					cl.staff_today(target, today) if event in cl.STAFF_EVENTS else cl.alert_recipients(target)
				)
				person = False
			else:
				label = cl.user_full_name(target)
				recipients = [target] if event in cl.STAFF_EVENTS else cl.alert_recipients_for_user(target)
				person = True
			title, body = cl.digest_text(event, len(rows), label, person=person, yesterday=yesterday)
			if recipients and _queue(
				event, target if kind == "location" else "", recipients, title, body, key=f"{kind}-{target}"
			):
				summary["pushes"] += 1
		except Exception:
			summary["errors"] += 1
			_safe_log(f"checklist_cycle: {event} digest for {target} failed")


def _select(extra_filters: dict[str, Any], status: str = cl.ST_PENDING) -> list[Any]:
	filters: dict[str, Any] = {"status": status, **extra_filters}
	return (
		frappe.get_all(
			cl.ITEM_DOCTYPE,
			filters=filters,
			fields=ITEM_FIELDS,
			order_by="due_at asc, name asc",
			limit_page_length=cl.CYCLE_BATCH_CAP,
		)
		or []
	)


def _mark(rows: list[Any], values: dict[str, Any]) -> None:
	for row in rows:
		frappe.db.set_value(cl.ITEM_DOCTYPE, row["name"], values, update_modified=False)


def _step_due_soon(now: datetime.datetime, today: datetime.date, summary: dict[str, int]) -> None:
	horizon = now + datetime.timedelta(minutes=cl.DUE_SOON_WINDOW_MINUTES)
	rows = _select({"reminded_due_soon": 0, "due_at": ["between", [now, horizon]]})
	# End-of-day defaults are not "due soon": only items with a real due time.
	rows = [r for r in rows if cl.has_explicit_due(cl.as_date(r.get("period_start")), r.get("due_at"))]
	if not rows:
		return
	_mark(rows, {"reminded_due_soon": 1})
	_digest(cl.EV_DUE_SOON, _group(rows), today, summary)
	summary["due_soon"] += len(rows)


def _step_overdue(now: datetime.datetime, today: datetime.date, summary: dict[str, int]) -> None:
	# Quiet hours: nothing is flagged or sent before 09:00. What went overdue in
	# the night keeps its flags unset and is announced by the first run after 09:00
	# (or, if it closes first, by the missed digest).
	if not cl.manager_digest_allowed(now):
		return
	rows = _select(
		{"alerted_overdue": 0, "due_at": ["<", now], "closes_at": [">", now]},
	)
	if not rows:
		return
	_mark(rows, {"alerted_overdue": 1})
	_digest(cl.EV_OVERDUE, _group(rows), today, summary)
	summary["overdue"] += len(rows)


def _step_missed(now: datetime.datetime, today: datetime.date, summary: dict[str, int]) -> None:
	# Closing always happens on time...
	closing = _select({"closes_at": ["<=", now]})
	if closing:
		_mark(closing, {"status": cl.ST_MISSED})
		summary["missed"] += len(closing)
	# ...the digest to managers waits for the quiet hours to end. Select Missed
	# rows never announced (not overdue-alerted either), at most two days back.
	if not cl.manager_digest_allowed(now):
		return
	horizon = now - datetime.timedelta(days=cl.MISSED_DIGEST_LOOKBACK_DAYS)
	rows = _select(
		{
			"alerted_overdue": 0,
			"alerted_missed": 0,
			"closes_at": ["between", [horizon, now]],
		},
		status=cl.ST_MISSED,
	)
	if not rows:
		return
	_mark(rows, {"alerted_missed": 1})
	older = all((cl.as_date(r.get("period_start")) or today) < today for r in rows)
	_digest(cl.EV_MISSED, _group(rows), today, summary, yesterday=older)


def run_checklist_cycle(now: datetime.datetime | None = None) -> dict[str, int]:
	"""Scheduler entry point. Returns ``{generated, due_soon, overdue, missed, pushes, errors}``. Never raises."""
	summary = {"generated": 0, "due_soon": 0, "overdue": 0, "missed": 0, "pushes": 0, "errors": 0}
	try:
		if not frappe.db.exists("DocType", cl.TEMPLATE_DOCTYPE) or not frappe.db.exists(
			"DocType", cl.ITEM_DOCTYPE
		):
			return summary
		from frappe.utils import now_datetime

		now = now or now_datetime()
		today = cl.business_date(now)
		cl.clear_cache()
		try:
			summary["generated"] = cl.generate_items(today, now)
		except Exception:
			summary["errors"] += 1
			_safe_log("checklist_cycle: generation failed")
		for step in (_step_due_soon, _step_overdue, _step_missed):
			try:
				step(now, today, summary)
			except Exception:
				summary["errors"] += 1
				_safe_log(f"checklist_cycle: {getattr(step, '__name__', 'step')} failed")
	except Exception:
		summary["errors"] += 1
		_safe_log("checklist_cycle: pass failed")
	return summary
