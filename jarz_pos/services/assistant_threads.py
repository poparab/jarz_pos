"""Staff Assistant v8: conversations (threads) over ``Jarz Assistant Request`` rows.

A conversation is the set of requests of ONE user sharing ``thread`` (the name of the first request of it).
Old rows have no ``thread``: such a row is its own conversation (its id is its own name).
Everything here is own-only (``user = caller``) and parameterized.
"""

from __future__ import annotations

import json
from typing import Any

import frappe
from frappe import _

REQUEST = "Jarz Assistant Request"
TABLE = "`tabJarz Assistant Request`"
#: ``IFNULL(NULLIF(thread, ''), name)``: the conversation id of any row, old or new.
THREAD_EXPR = "IFNULL(NULLIF(`thread`, ''), `name`)"

CONTEXT_REQUESTS = 6
CONTEXT_MAX_CHARS = 2500
INPUT_CHARS = 240
OUTCOME_CHARS = 300
TURNS_MAX = 40
THREADS_MAX = 50
SEARCH_MAX = 60
TITLE_CHARS = 80
_DRAFT_KEYS = ("item_name", "item_code", "title", "qty", "uom", "amount", "source_text")


def _one_line(value: Any, limit: int) -> str:
	text = " ".join(str(value or "").split())
	return text[:limit]


def _first_line(value: Any, limit: int) -> str:
	for raw in str(value or "").splitlines():
		raw = raw.strip()
		if raw:
			return raw[:limit]
	return ""


def clean_thread(thread: Any) -> str:
	return str(thread or "").strip()[:140]


def _stamp(value: Any) -> str | None:
	if not value:
		return None
	if hasattr(value, "strftime"):
		return value.strftime("%Y-%m-%d %H:%M:%S")
	return str(value)[:19]


def conversation_root(user: str, thread: str) -> str | None:
	"""The conversation id ``thread`` belongs to, when it is one of ``user``'s (own-only), else None.

	Any own row's name resolves to its conversation's root (a non-first batch row or a follow-up row never
	forks a conversation); a legacy row with no ``thread`` is its own root.
	"""
	if not thread:
		return None
	rows = frappe.db.sql(
		f"SELECT {THREAD_EXPR} FROM {TABLE} WHERE `user` = %s AND (`name` = %s OR `thread` = %s) "
		"ORDER BY (`name` = %s) DESC LIMIT 1",
		(user, thread, thread, thread),
	)
	if not rows:
		return None
	row = rows[0]
	return str(row[0] if isinstance(row, (list, tuple)) else next(iter(row.values())))


def is_conversation_of(user: str, thread: str) -> bool:
	"""True when ``thread`` is a conversation of ``user`` (a row named so, or rows tagged so). Own-only."""
	return conversation_root(user, thread) is not None


def require_conversation(user: str, thread: Any) -> str:
	"""The ROOT id of one of the caller's own conversations, else a generic refusal (no leak)."""
	root = conversation_root(user, clean_thread(thread))
	if not root:
		frappe.throw(_("Conversation not found"))
	return root


# ── context for the model ───────────────────────────────────────────────


def _draft_summary(raw: Any) -> str:
	try:
		data = json.loads(raw) if isinstance(raw, str) else raw
	except (TypeError, ValueError):
		return ""
	if not isinstance(data, dict):
		return ""
	head: dict[str, Any] = {}
	for key, value in data.items():
		if value in (None, "", [], {}):
			continue
		if isinstance(value, (str, int, float, bool)):
			head[key] = value
		elif isinstance(value, list) and value and key in ("lines", "items", "subtasks"):
			bits = []
			for entry in value[:4]:
				if isinstance(entry, dict):
					bits.append(" ".join(str(entry[k]) for k in _DRAFT_KEYS if entry.get(k) not in (None, "")))
			head[key] = [b for b in bits if b]
	if not head:
		return ""
	return json.dumps(head, ensure_ascii=False, default=str)


def _outcome(row: dict[str, Any]) -> str:
	if row.get("answer"):
		return _one_line(row["answer"], OUTCOME_CHARS)
	if row.get("result_name"):
		return _one_line(f"{row.get('result_doctype') or ''} {row['result_name']}", OUTCOME_CHARS)
	summary = _draft_summary(row.get("draft_json"))
	if summary:
		return _one_line(summary, OUTCOME_CHARS)
	return str(row.get("status") or "")


def context_lines(rows: list[dict[str, Any]]) -> str:
	"""``rows`` oldest first -> the conversation block (<= 2500 chars; the oldest lines go first)."""
	lines = []
	for row in rows:
		said = _one_line(row.get("input_text") or row.get("transcript"), INPUT_CHARS)
		lines.append(f"- {row.get('kind')} ({row.get('status')}): user said: {said} → {_outcome(row)}")
	while len(lines) > 1 and len("\n".join(lines)) > CONTEXT_MAX_CHARS:
		lines.pop(0)
	return "\n".join(lines)[:CONTEXT_MAX_CHARS]


def conversation_block(user: str, thread: str | None, exclude: str | None = None) -> str:
	"""The last 6 OTHER requests of the conversation, oldest first, one line each ("" when there are none).

	Never raises: the context is a help, a failure to read it must not fail the request.
	"""
	thread = clean_thread(thread)
	if not thread:
		return ""
	try:
		found = frappe.db.sql(
			"SELECT `name`, `kind`, `status`, `input_text`, `transcript`, `answer`, `draft_json`, "
			f"`result_doctype`, `result_name` FROM {TABLE} "
			"WHERE `user` = %s AND (`name` = %s OR `thread` = %s) AND `name` != %s "
			"ORDER BY `creation` DESC, `name` DESC LIMIT %s",
			(user, thread, thread, exclude or "", CONTEXT_REQUESTS * 3),
			as_dict=True,
		)
	except Exception:
		return ""
	rows = [
		r
		for r in (found or [])
		if not (r.get("status") == "Discarded" and not (r.get("input_text") or r.get("transcript")))
	][:CONTEXT_REQUESTS]
	rows.reverse()
	return context_lines(rows) if rows else ""


def history_for_model(block: str) -> str:
	"""The draft model's text for the block (it goes into the per-call user content only)."""
	return (
		"Earlier in this conversation (context only — act ONLY on the new message below; use it to resolve "
		'"it", "the same", "and yesterday?", names and amounts mentioned before):\n'
		f"<earlier_conversation>\n{block}\n</earlier_conversation>"
	)


# ── endpoints' logic ────────────────────────────────────────────────────


def list_threads(user: str, limit: int = 30, start: int = 0, search: str = "") -> dict[str, Any]:
	"""The caller's conversations, last activity first, with a title and a preview."""
	try:
		limit = int(limit)
	except (TypeError, ValueError):
		limit = 30
	limit = max(1, min(limit, THREADS_MAX))
	try:
		start = max(0, int(start))
	except (TypeError, ValueError):
		start = 0
	search = str(search or "").strip()[:SEARCH_MAX]

	sql = f"SELECT {THREAD_EXPR} AS tid, MAX(`creation`) AS last_at FROM {TABLE} WHERE `user` = %s GROUP BY tid"
	params: list[Any] = [user]
	if search:
		like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
		sql += (
			" HAVING SUM(CASE WHEN `input_text` LIKE %s OR `transcript` LIKE %s OR `answer` LIKE %s "
			"THEN 1 ELSE 0 END) > 0"
		)
		params += [like, like, like]
	sql += " ORDER BY last_at DESC, tid DESC LIMIT %s OFFSET %s"
	params += [limit + 1, start]
	heads = frappe.db.sql(sql, tuple(params), as_dict=True) or []
	has_more = len(heads) > limit
	heads = heads[:limit]
	if not heads:
		return {"threads": [], "has_more": False}

	ids = [h["tid"] for h in heads]
	marks = ", ".join(["%s"] * len(ids))
	rows = frappe.db.sql(
		f"SELECT `name`, {THREAD_EXPR} AS tid, `kind`, `status`, `input_text`, `transcript`, `answer`, `creation` "
		f"FROM {TABLE} WHERE `user` = %s AND {THREAD_EXPR} IN ({marks}) ORDER BY `creation` ASC, `name` ASC",
		tuple([user, *ids]),
		as_dict=True,
	) or []
	grouped: dict[str, list[dict[str, Any]]] = {}
	for row in rows:
		grouped.setdefault(row["tid"], []).append(row)

	out = []
	for head in heads:
		turns = grouped.get(head["tid"]) or []
		if not turns:
			continue
		first, last = turns[0], turns[-1]
		out.append(
			{
				"thread": head["tid"],
				"title": _first_line(first.get("input_text") or first.get("transcript"), TITLE_CHARS),
				"last_at": _stamp(head.get("last_at") or last.get("creation")),
				"count": len(turns),
				"last_kind": last.get("kind"),
				"last_status": last.get("status"),
				"preview": _one_line(
					last.get("answer") or last.get("input_text") or last.get("transcript"), TITLE_CHARS
				),
			}
		)
	return {"threads": out, "has_more": has_more}


def get_thread(user: str, thread: str) -> dict[str, Any]:
	"""The last 40 requests of one of the caller's conversations, oldest first, each as ``get_request`` shows it."""
	from jarz_pos.services import assistant as svc

	thread = require_conversation(user, thread)
	names = frappe.db.sql(
		f"SELECT `name` FROM {TABLE} WHERE `user` = %s AND (`name` = %s OR `thread` = %s) "
		"ORDER BY `creation` DESC, `name` DESC LIMIT %s",
		(user, thread, thread, TURNS_MAX),
	)
	turns = []
	for row in reversed(names or []):
		name = row[0] if isinstance(row, (list, tuple)) else row.get("name")
		turns.append(svc.request_view(frappe.get_doc(REQUEST, name)))
	return {"thread": thread, "turns": turns}
