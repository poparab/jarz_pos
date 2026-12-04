"""Working the task board from the Staff Assistant (Version 7).

Three jobs, all through the board's own public endpoints (``api/tasks``); no rule of the board is repeated here
(who may assign, which status moves are allowed, who may see a card). ``services/task_board`` read helpers are
used only to WARN at draft time.

- ``load_open_tasks``: the catalog's OPEN TASKS section (visible, not archived, not Done or Done < 7 days).
- ``task_update_draft``: one existing task plus the operations the note asked for.
- ``confirm_update``: runs the operations in a fixed order through the endpoints. None of them commits (checked
  2026-12-04: no ``frappe.db.commit`` in ``api/tasks.py`` / ``services/task_board.py``; the push notifications are
  ``enqueue_after_commit``), so the caller's confirm savepoint rolls everything back when one operation fails.
"""

from __future__ import annotations

import importlib
from typing import Any

import frappe
from frappe import _

from jarz_pos.services import assistant_lang as lang_mod

STATUSES = ("To Do", "In Progress", "In Review", "Done")
PRIORITIES = ("Normal", "High", "Urgent")
MAX_OPEN_TASKS = 40
DONE_KEEP_DAYS = 7
_PRIORITY_RANK = {"Urgent": 0, "High": 1, "Normal": 2}
#: Words that name the card, not its content ("تاسك الفريزر" matches the task "الفريزر").
_FILLER = frozenset({"تاسك", "التاسك", "مهمه", "المهمه", "مهمة", "المهمة", "task", "the", "على", "علي"})


def _api() -> Any:
	return importlib.import_module("jarz_pos.api.tasks")


def _board() -> Any:
	return importlib.import_module("jarz_pos.services.task_board")


def _log(what: str, exc: Exception) -> None:
	try:
		frappe.log_error(title=f"assistant: {what} failed", message=f"{type(exc).__name__}: {exc}"[:500])
	except Exception:
		pass


def can_use_board(user: str, roles: set[str]) -> bool:
	"""The board's own gate (``viewer.is_board_user``), falling back to its role part."""
	from jarz_pos.constants import ROLES

	try:
		return bool(_board().get_viewer(user).is_board_user)
	except Exception:
		return bool(set(roles) & set(ROLES.TASK_MANAGER))


def _s(value: Any) -> str:
	return str(value).strip() if value not in (None, "") else ""


# ── the catalog ──────────────────────────────────────────────────────────


def load_open_tasks(limit: int = MAX_OPEN_TASKS, search: str | None = None) -> list[dict[str, Any]]:
	"""Up to ``limit`` open cards the caller can see, most urgent then most recent first. ``[]`` on any failure."""
	try:
		kwargs: dict[str, Any] = {"view": "all", "done_days": DONE_KEEP_DAYS}
		if search:
			kwargs["search"] = search
		res = _api().get_board(**kwargs) or {}
	except Exception as exc:
		_log("open tasks", exc)
		return []
	cards = [c for col in (res.get("columns") or {}).values() for c in col or [] if not c.get("archived")]
	cards.sort(key=lambda c: str(c.get("modified") or ""), reverse=True)
	cards.sort(key=lambda c: (c.get("status") == "Done", _PRIORITY_RANK.get(c.get("priority"), 2)))
	cards = cards[:limit]
	subs: dict[str, list[dict[str, Any]]] = {}
	names = [c["name"] for c in cards if c.get("name")]
	if names:
		try:
			rows = frappe.db.sql(
				"""select parent, name, title, is_done, assigned_to from `tabJarz Task Subtask`
				where parenttype = 'Jarz Task' and parent in %(names)s order by parent, idx""",
				{"names": tuple(names)},
				as_dict=True,
			)
		except Exception as exc:
			_log("open task subtasks", exc)
			rows = []
		for r in rows:
			subs.setdefault(r["parent"], []).append(
				{"id": r["name"], "title": r.get("title") or "", "done": bool(r.get("is_done")), "assigned_to": r.get("assigned_to") or None}
			)
	return [
		{
			"name": c["name"],
			"title": c.get("title") or c["name"],
			"assignee": c.get("assigned_to"),
			"assignee_label": c.get("assigned_to_name") or c.get("assigned_to"),
			"status": c.get("status"),
			"due_date": c.get("due_date"),
			"priority": c.get("priority"),
			"subtasks": subs.get(c["name"], []),
		}
		for c in cards
	]


def catalog_lines(tasks: list[dict[str, Any]]) -> list[str]:
	"""``name | title | assignee | status | due | subtasks: <id>:<title>[x]`` (``[x]`` = done)."""
	out = []
	for t in tasks:
		subs = " ; ".join(f"{s['id']}:{s['title']}{'[x]' if s.get('done') else ''}" for s in t.get("subtasks") or [])
		out.append(
			f"{t['name']} | {t['title']} | {t.get('assignee_label') or ''} | {t.get('status') or ''} | "
			f"{t.get('due_date') or ''} | subtasks: {subs}"
		)
	return out


def task_options(tasks: list[dict[str, Any]]) -> dict[str, str]:
	return {t["name"]: f"{t['title']} {t.get('assignee_label') or ''}".strip() for t in tasks}


def _strip_filler(text: Any) -> str:
	words = [w for w in str(text or "").split() if w.casefold() not in _FILLER]
	return " ".join(words)


def ref_rows(tasks: list[dict[str, Any]], hit: Any) -> list[dict[str, Any]]:
	"""``search_refs(kind="task")`` rows: ``value`` = name, ``label`` = title, ``description`` = ``assignee · status``."""
	out = []
	for t in tasks:
		if not hit(t["title"], t["name"], t.get("assignee_label")):
			continue
		desc = " · ".join(x for x in (t.get("assignee_label"), t.get("status")) if x)
		out.append({"value": t["name"], "label": t["title"], "sub": desc, "description": desc})
	return out


# ── the draft ────────────────────────────────────────────────────────────


def _task_block(t: dict[str, Any], users: dict[str, str]) -> dict[str, Any]:
	return {
		"name": t["name"],
		"title": t["title"],
		"assignee": t.get("assignee"),
		"assignee_label": t.get("assignee_label"),
		"status": t.get("status"),
		"due_date": t.get("due_date"),
		"priority": t.get("priority"),
		"subtasks": [
			{
				"id": s["id"],
				"title": s["title"],
				"done": bool(s.get("done")),
				"assigned_to": s.get("assigned_to"),
				"assignee_label": users.get(s.get("assigned_to")) or s.get("assigned_to"),
			}
			for s in t.get("subtasks") or []
		],
	}


def _words(text: Any) -> list[str]:
	from jarz_pos.services import assistant as a

	return [w for w in a.normalize_alias(_strip_filler(text)).split() if w]


def match_subtasks(words_list: list[str], subtasks: list[dict[str, Any]]) -> tuple[str | None, bool]:
	"""The one open subtask whose title holds all the words; ``(id, ambiguous)``."""
	if not words_list:
		return None, False
	from jarz_pos.services import assistant as a

	hits = [
		s["id"]
		for s in subtasks
		if not s.get("done") and all(w in a.normalize_alias(s["title"]) for w in words_list)
	]
	if len(hits) == 1:
		return hits[0], False
	return None, len(hits) > 1


def subtask_person(
	line: dict[str, Any], users: dict[str, str], warnings: list[str], what: str
) -> tuple[str | None, str | None, str]:
	"""``(user, label, words_as_said)`` of a subtask's person (the flat line's ``item_code`` / ``qty_text``)."""
	from jarz_pos.services import assistant as a

	ref, text = a._text(line.get("item_code")), a._text(line.get("qty_text"))
	if not (ref or text):
		return None, None, ""
	who, many = a._find_ref(ref, text, users)
	if many:
		warnings.append(f"Several people match '{text}' for {what}: " + ", ".join(users[k] for k in many[:5]))
	elif not who:
		warnings.append(f"'{text or ref}' (for {what}) is not a task board user: pick the person")
	return who, (users.get(who) if who else None), text or ""


def create_subtasks(
	lines: list[dict[str, Any]], ctx: dict[str, Any], warnings: list[str]
) -> list[dict[str, Any]]:
	"""The ``subtasks`` of a new task from the flat ``lines`` (source_text title, item_code / qty_text person, uom due)."""
	from jarz_pos.services import assistant as a

	users: dict[str, str] = ctx.get("task_users") or {}
	out = []
	for ln in lines:
		title = a._text(ln.get("source_text"))
		if not title:
			continue
		who, label, said = subtask_person(ln, users, warnings, f"'{title}'")
		out.append(
			{
				"title": title,
				"assigned_to": who,
				"assigned_label": label,
				"assigned_text": said,
				"due_date": a._upcoming(ln.get("uom"), ctx, warnings, f"due date of '{title}'"),
			}
		)
	return out


def task_update_draft(sec: dict[str, Any], ctx: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
	"""``{"task": {...}, "ops": {...}}``; the task is matched on the server (``ref`` name, else words)."""
	from jarz_pos.services import assistant as a

	tasks: list[dict[str, Any]] = ctx.get("open_tasks") or []
	users: dict[str, str] = ctx.get("task_users") or {}
	caller = ctx.get("caller")
	by_name = {t["name"]: t for t in tasks}
	found, many = a._find_ref(sec.get("ref"), _strip_filler(sec.get("ref_text")) or None, task_options(tasks))
	if many:
		warnings.append(
			"Several tasks match '" + (a._text(sec.get("ref_text")) or "") + "': "
			+ ", ".join(by_name[k]["title"] for k in many[:5])
		)
	elif not found:
		warnings.append("Pick the task")
	task = by_name.get(found) if found else None
	block = _task_block(task, users) if task else {
		"name": None, "title": None, "assignee": None, "assignee_label": None, "status": None,
		"due_date": None, "priority": None, "subtasks": [],
	}
	reason_needed = False
	ops: dict[str, Any] = {
		"new_status": None,
		"reassign_to": None,
		"reassign_label": None,
		"due_date": None,
		"priority": None,
		"add_subtasks": [],
		"done_subtasks": [],
		"comment": None,
		"log": None,
		"archive": bool(sec.get("archive")),
	}
	said_status = a._text(sec.get("new_status"))
	if said_status:
		status = a._pick_option(said_status, list(STATUSES))
		if not status:
			warnings.append(f"Unknown status '{said_status}'")
		else:
			if task and status == task.get("status"):
				pass  # already there: nothing to do, nothing to warn about
			else:
				ops["new_status"], reason_needed = _warn_transition(task, status, caller, warnings)
	ref2, ref2_text = a._text(sec.get("reassign_ref")), a._text(sec.get("reassign_text"))
	if ref2 or ref2_text:
		who, many2 = a._find_ref(ref2, ref2_text, users)
		if many2:
			warnings.append("Several people match '" + (ref2_text or "") + "': " + ", ".join(users[k] for k in many2[:5]))
		elif not who:
			warnings.append("Pick who the task goes to")
		ops["reassign_to"], ops["reassign_label"] = who, users.get(who) if who else None
	ops["due_date"] = a._upcoming(sec.get("due_date"), ctx, warnings, "due date")
	ops["priority"] = a._pick_option(sec.get("priority"), list(PRIORITIES))
	for ln in sec.get("lines") or []:
		if not isinstance(ln, dict):
			continue
		title = a._text(ln.get("source_text"))
		if not title:
			continue
		if a._num(ln.get("qty")) >= 1:  # a subtask to tick
			sid, ambiguous = match_subtasks(_words(title), block["subtasks"])
			if sid:
				if sid not in ops["done_subtasks"]:
					ops["done_subtasks"].append(sid)
			else:
				warnings.append(
					f"Several subtasks match '{title}'" if ambiguous else f"No open subtask matches '{title}'"
				)
		else:
			who, label, said = subtask_person(ln, users, warnings, f"'{title}'")
			ops["add_subtasks"].append(
				{
					"title": title,
					"assigned_to": who,
					"assigned_label": label,
					"assigned_text": said,
					"due_date": a._upcoming(ln.get("uom"), ctx, warnings, f"due date of '{title}'"),
				}
			)
	ops["comment"] = a._text(sec.get("comment"))
	ops["log"] = a._text(sec.get("log"))
	if ops["new_status"] and reason_needed:
		ops["reason_needed"] = not (ops["comment"] or ops["log"])
		if ops["reason_needed"]:
			warnings.append(f"A reason is needed to move this task to {ops['new_status']}")
	if not (
		ops["new_status"] or ops["reassign_to"] or ops["due_date"] or ops["priority"] or ops["add_subtasks"]
		or ops["done_subtasks"] or ops["comment"] or ops["log"] or ops["archive"]
	):
		warnings.append("Nothing to change on the task was said")
	return {"task": block, "ops": ops}


def _warn_transition(
	task: dict[str, Any] | None, status: str, caller: Any, warnings: list[str]
) -> tuple[str, bool]:
	"""``(status to send, reason required)``. "Done" said by an assignee who may only send the work to review
	becomes In Review (said in a warning); any other move the board would refuse is only warned about: the
	endpoint decides at confirm."""
	if not task or not caller:
		return status, False
	try:
		tb = _board()
		doc = frappe.get_doc("Jarz Task", task["name"])
		viewer = tb.get_viewer(caller)
		allowed = tb.allowed_transitions(doc, viewer)
		needs = set(tb.needs_reason_for(doc, viewer))
	except Exception:
		return status, False
	if status in allowed:
		return status, status in needs
	if status == "Done" and "In Review" in allowed:
		warnings.append("You can only send this task to review, not close it: set to In Review")
		return "In Review", "In Review" in needs
	warnings.append(
		f"You may not move this task from {task.get('status')} to {status} (allowed: {', '.join(allowed) or 'none'})"
	)
	return status, False


def reason_required(name: str, status: str, user: str) -> bool:
	"""Live check at confirm: does the board want a reason for this move by this user?"""
	try:
		tb = _board()
		doc = frappe.get_doc("Jarz Task", name)
		return status in set(tb.needs_reason_for(doc, tb.get_viewer(user)))
	except Exception:
		return False


def current_status(name: str, fallback: Any) -> Any:
	try:
		return frappe.db.get_value("Jarz Task", name, "status") or fallback
	except Exception:
		return fallback


def default_ask_back(draft: dict[str, Any]) -> str | None:
	if not (draft.get("task") or {}).get("name"):
		return lang_mod.pick("أنهي تاسك؟", "Which task?")
	if (draft.get("ops") or {}).get("reason_needed"):
		return lang_mod.pick("إيه السبب؟", "What is the reason?")
	return None


def label(final: dict[str, Any]) -> str:
	t = final.get("task") or {}
	return str(t.get("title") or "")


# ── the confirm ──────────────────────────────────────────────────────────


def _clean_ops(draft: dict[str, Any]) -> tuple[str, dict[str, Any]]:
	"""The task name and the operations, rebuilt from known keys only (the client's extra keys are ignored)."""
	task = draft.get("task") if isinstance(draft.get("task"), dict) else {}
	ops = draft.get("ops") if isinstance(draft.get("ops"), dict) else {}
	name = _s(task.get("name"))
	return name, ops


def confirm_update(draft: dict[str, Any], user: str, target: Any) -> dict[str, Any]:
	"""Run the operations through the board's endpoints, in order. Raises on the first refusal (the caller rolls back).

	Order: update_task (reassign, due date, priority) -> add subtasks -> tick subtasks -> comment -> log ->
	set_status -> archive. ``target(module, func)`` resolves an endpoint (the assistant's own test hook).
	"""
	from jarz_pos.services import assistant as a

	name, ops = _clean_ops(draft)
	if not name:
		a._invalid(_("Pick the task"))
	known_ids = {s.get("id") for s in (draft.get("task") or {}).get("subtasks") or [] if isinstance(s, dict)}
	call = lambda fn, **kw: target("tasks", fn)(**kw)  # noqa: E731
	done: list[str] = []

	reassign = _s(ops.get("reassign_to"))
	due = a._clean_date(ops.get("due_date"), _("The due date"))
	priority = a._pick_option(ops.get("priority"), list(PRIORITIES))
	if reassign or due or priority:
		kw: dict[str, Any] = {"name": name}
		if reassign:
			kw["assigned_to"] = reassign
		if due:
			kw["due_date"] = due
		if priority:
			kw["priority"] = priority
		call("update_task", **kw)
		done.append("update")
	for sub in ops.get("add_subtasks") or []:
		if not isinstance(sub, dict) or not a._text(sub.get("title")):
			continue
		call(
			"add_subtask",
			name=name,
			title=a._text(sub.get("title")),
			assigned_to=_s(sub.get("assigned_to")) or None,
			due_date=a._clean_date(sub.get("due_date"), _("The subtask due date")),
		)
		done.append("subtask")
	for sid in ops.get("done_subtasks") or []:
		sid = _s(sid)
		if sid and (not known_ids or sid in known_ids):
			call("set_subtask_done", name=name, subtask_id=sid, done=1)
			done.append("tick")
	mentions = [u for u in {reassign or _s((draft.get("task") or {}).get("assignee"))} if u and u != user]
	comment = a._text(ops.get("comment"))
	if comment:
		call("add_entry", name=name, kind="Comment", content=comment, mentions=mentions)
		done.append("comment")
	log = a._text(ops.get("log"))
	if log:
		call("add_entry", name=name, kind="Log", content=log, mentions=[])
		done.append("log")
	status = a._pick_option(ops.get("new_status"), list(STATUSES))
	if status and status != current_status(name, (draft.get("task") or {}).get("status")):
		kw2: dict[str, Any] = {"name": name, "status": status}
		if reason_required(name, status, user):
			reason = comment or log
			if not reason:
				a._invalid(_("A reason is needed to move the task to {0}").format(status))
			kw2["reason"] = reason
		call("set_status", **kw2)
		done.append("status")
	if ops.get("archive"):
		call("archive_task", name=name, archived=1)
		done.append("archive")
	if not done:
		a._invalid(_("Nothing to change on the task"))
	return {
		"doctype": "Jarz Task",
		"name": name,
		"result": {"task": name, "operations": done},
		"message": f"Task {name}: " + ", ".join(done),
	}
