"""Savepoint rollback that also drops the commit callbacks queued since the savepoint.

``frappe.db.rollback(save_point=...)`` only undoes SQL: callbacks registered with
``frappe.db.after_commit`` / ``before_commit`` while the savepoint was open (a push,
a realtime event, an enqueued job) survive it and fire on the request's final
commit although the work they announce was rolled back. ``mark()`` snapshots the
queue lengths before the guarded block; ``rollback_to()`` rolls the savepoint back
AND truncates both queues to that snapshot, so callbacks queued earlier in the
request are kept.
"""

from __future__ import annotations

import frappe


def mark() -> tuple[int, int]:
	"""Queue lengths (after_commit, before_commit) right now."""
	return (_size(getattr(frappe.db, "after_commit", None)), _size(getattr(frappe.db, "before_commit", None)))


def rollback_to(save_point: str, snapshot: tuple[int, int]) -> None:
	"""Roll back to ``save_point`` and discard commit callbacks queued after ``snapshot``."""
	frappe.db.rollback(save_point=save_point)
	_truncate(getattr(frappe.db, "after_commit", None), snapshot[0])
	_truncate(getattr(frappe.db, "before_commit", None), snapshot[1])


def _size(manager) -> int:
	try:
		return len(manager._functions)
	except Exception:
		return 0


def _truncate(manager, size: int) -> None:
	try:
		queue = manager._functions
		while len(queue) > size:
			queue.pop()
	except Exception:
		pass
