"""Branch-number chats are managers' monitoring logs (see ``services.chat_wa_accounts``).

Jarz Chat Conversation / Message / Draft / Note grant read to Moderator and line managers, so
Desk and ``/api/resource`` would expose a branch number's chats to them. These hooks narrow
that grant: a user who may not see a number (``hidden_numbers``) sees no conversation on it and
nothing that hangs off such a conversation, which also covers the private files attached to
its messages. Hooks only narrow, they never grant. They fail closed: if the hidden numbers
cannot be worked out, access is refused.

Code that runs with ``ignore_permissions`` (the inbox API, the webhook ingest) never reaches
these hooks.
"""

from __future__ import annotations

from typing import Any

import frappe

CONVERSATION = "Jarz Chat Conversation"


def _hidden(user: str | None) -> list[str]:
	from jarz_pos.services import chat_wa_accounts

	return chat_wa_accounts.hidden_numbers(user or frappe.session.user)


def _in_list(values: list[str]) -> str:
	return ", ".join(frappe.db.escape(v) for v in values)


def _conditions(user: str | None, column_sql: str, via_conversation: bool) -> str:
	try:
		hidden = _hidden(user)
	except Exception:
		# Fail closed: no row at all.
		return "1 = 0"
	if not hidden:
		return ""
	numbers = _in_list(hidden)
	if via_conversation:
		return (
			f"ifnull({column_sql}, '') not in (select name from `tab{CONVERSATION}` "
			f"where business_number in ({numbers}))"
		)
	return f"ifnull({column_sql}, '') not in ({numbers})"


def conversation_conditions(user: str | None = None, doctype: str | None = None) -> str:
	return _conditions(user, f"`tab{CONVERSATION}`.business_number", False)


def message_conditions(user: str | None = None, doctype: str | None = None) -> str:
	return _conditions(user, "`tabJarz Chat Message`.conversation", True)


def draft_conditions(user: str | None = None, doctype: str | None = None) -> str:
	return _conditions(user, "`tabJarz Chat Draft`.conversation", True)


def note_conditions(user: str | None = None, doctype: str | None = None) -> str:
	return _conditions(user, "`tabJarz Chat Note`.conversation", True)


def _allowed(number: Any, user: str | None) -> bool:
	if not number:
		return True
	try:
		from jarz_pos.services import chat_wa_accounts

		return chat_wa_accounts.can_see_number(str(number), user or frappe.session.user)
	except Exception:
		return False


def conversation_has_permission(doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False):
	get = doc.get if hasattr(doc, "get") else (lambda k, d=None: getattr(doc, k, d))
	return _allowed(get("business_number"), user)


def child_has_permission(doc: Any, ptype: str = "read", user: str | None = None, debug: bool = False):
	"""Message / Draft / Note: allowed unless the parent conversation is on a hidden number."""
	get = doc.get if hasattr(doc, "get") else (lambda k, d=None: getattr(doc, k, d))
	conversation = get("conversation")
	if not conversation:
		return True
	try:
		number = frappe.db.get_value(CONVERSATION, conversation, "business_number")
	except Exception:
		return False
	return _allowed(number, user)
