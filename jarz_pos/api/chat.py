"""Chat inbox API for moderators: conversations, AI drafts, replies, metrics.

URL prefix: ``/api/method/jarz_pos.api.chat.<function>``

Every endpoint's first statement is :func:`_gate` (CHAT_ROLES, Administrator
bypass). Reads and writes after the gate use ``ignore_permissions``: the gate
*is* the permission model for the inbox, and the DocType permissions only
govern Desk.

Nothing here sends a message on its own. ``send_message`` and ``send_draft``
are the only paths to a customer, and both are a moderator's tap.

Server-side rules the client cannot skip:

* a complaint draft cannot be sent unedited;
* a planted draft sent unedited is **blocked** (never sent), and the real draft
  takes its place;
* any outbound message supersedes the conversation's live drafts.

Endpoint names avoid "create": the Flutter offline queue replays any failed
POST whose path contains it.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _

from jarz_pos.constants import CHAT_ROLES, ROLES
from jarz_pos.services import chat_common as cc
from jarz_pos.services import chat_notes

_DRAFT_LOCK_SECONDS = 60
_MAX_LIST = 100
_MAX_MESSAGES = 200


def _gate(roles=CHAT_ROLES) -> None:
	if frappe.session.user == ROLES.ADMINISTRATOR:
		return
	frappe.only_for(list(roles))


def _int(value: Any, default: int, maximum: int) -> int:
	try:
		number = int(value)
	except (TypeError, ValueError):
		number = default
	if number <= 0:
		number = default
	return min(number, maximum)


def _conversation_or_throw(name: Any) -> Any:
	name = str(name or "").strip()
	row = frappe.db.get_value(cc.CONVERSATION, name, cc.summary_fields(), as_dict=True) if name else None
	if not row:
		frappe.throw(_("Conversation {0} not found.").format(name or "?"), frappe.DoesNotExistError)
	from jarz_pos.services import chat_wa_accounts

	chat_wa_accounts.assert_can_access(row)
	return row


def _guard_conversation(name: Any) -> None:
	"""Refuse a user who may not see this conversation's number (branch chats are manager-only)."""
	from jarz_pos.services import chat_wa_accounts

	if name:
		chat_wa_accounts.assert_can_access(str(name))


def _guard_message(message: Any) -> None:
	_guard_conversation(frappe.db.get_value(cc.MESSAGE, str(message or "").strip(), "conversation"))


def _guard_row_conversation(doctype: str, name: Any) -> None:
	_guard_conversation(frappe.db.get_value(doctype, str(name or "").strip(), "conversation"))


def _draft_or_throw(name: Any) -> Any:
	row = cc.load_draft_row(str(name or "").strip()) if name else None
	if not row:
		frappe.throw(_("Draft {0} not found.").format(name or "?"), frappe.DoesNotExistError)
	_guard_row_conversation(cc.DRAFT, name)
	return row


def _claim(key: str) -> bool:
	"""Short Redis claim so two moderators cannot act on one draft at once."""
	try:
		# nosemgrep: frappe-cache-breaks-multitenancy -- key goes through cache.make_key(), which adds the per-site prefix
		cache = frappe.cache()
		return bool(cache.set(cache.make_key(key), 1, ex=_DRAFT_LOCK_SECONDS, nx=True))
	except Exception:
		return True


def _release(key: str) -> None:
	try:
		cache = frappe.cache()
		cache.delete(cache.make_key(key))
	except Exception:
		pass


def _promote_real_draft(real: str | None) -> dict[str, Any] | None:
	"""Held real draft -> Pending, returned as the next draft to review."""
	if not real:
		return None
	status = frappe.db.get_value(cc.DRAFT, real, "status")
	if status != "Held":
		return None
	frappe.db.set_value(cc.DRAFT, real, "status", "Pending", update_modified=True)
	return cc.load_draft(real)


def _review_fields(user: str) -> dict[str, Any]:
	return {"reviewed_by": user, "reviewed_at": cc.now()}


# ── reads ───────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["GET", "POST"])
def get_conversations(
	status: str | None = "Open",
	channel: str | None = None,
	search: str | None = None,
	mine: int | str | None = 0,
	limit: int | str | None = 30,
	before: str | None = None,
	exclude_closed: int | str | None = 0,
	category: str | None = None,
	business_number: str | None = None,
) -> dict[str, Any]:
	"""Inbox list, newest activity first. ``before`` is a ``last_message_at`` cursor.

	``business_number``: empty = every number, ``main`` = only the main WhatsApp number's chats,
	otherwise the name of a ``Jarz WhatsApp Number``.

	``category`` filters by who is writing: ``Supplier``, ``Content Creator``,
	``Other``, or ``Customer`` (which also includes chats not classified yet).
	``category_counts`` counts the Supplier and Content Creator chats still in play.

	``exclude_closed`` with ``status="all"`` is the app's "Open" tab: every chat
	still in play, waiting (Open) or already replied to (Answered).
	"""
	_gate()
	limit_n = _int(limit, 30, _MAX_LIST)
	filters: list[list[Any]] = []
	status = str(status or "Open").strip()
	if status.lower() != "all":
		if status not in ("Open", "Answered", "Closed"):
			frappe.throw(_("Unknown status filter: {0}").format(status))
		filters.append([cc.CONVERSATION, "status", "=", status])
	elif str(exclude_closed or "0") in ("1", "true", "True"):
		filters.append([cc.CONVERSATION, "status", "!=", "Closed"])
	if channel:
		if channel not in cc.CHANNELS:
			frappe.throw(_("Unknown channel: {0}").format(channel))
		filters.append([cc.CONVERSATION, "channel", "=", channel])
	if str(mine or "0") in ("1", "true", "True"):
		filters.append([cc.CONVERSATION, "assigned_to", "=", frappe.session.user])
	if before:
		filters.append([cc.CONVERSATION, "last_message_at", "<", before])
	from jarz_pos.services import chat_wa_accounts

	hidden = chat_wa_accounts.hidden_numbers() if cc.has_business_columns() else []
	if hidden:
		# Managers-only chats: "not in" is null-safe, so main-number chats always pass.
		filters.append([cc.CONVERSATION, "business_number", "not in", hidden])
	number = str(business_number or "").strip()
	if number and cc.has_business_columns():
		if number == "main":
			filters.append([cc.CONVERSATION, "business_number", "is", "not set"])
		else:
			filters.append([cc.CONVERSATION, "business_number", "=", number])
	category = str(category or "").strip()
	if category:
		if category not in cc.CONTACT_CATEGORIES:
			frappe.throw(_("Unknown category: {0}").format(category))
		if category == "Customer":
			# Customer = Customer or not classified yet; "not in" is null-safe in Frappe.
			others = [c for c in cc.CONTACT_CATEGORIES if c != "Customer"]
			filters.append([cc.CONVERSATION, "contact_category", "not in", others])
		else:
			filters.append([cc.CONVERSATION, "contact_category", "=", category])

	or_filters: list[list[Any]] = []
	term = str(search or "").strip()
	if term:
		like = f"%{term}%"
		or_filters = [
			[cc.CONVERSATION, "contact_name", "like", like],
			[cc.CONVERSATION, "phone", "like", like],
			[cc.CONVERSATION, "last_message_preview", "like", like],
			[cc.CONVERSATION, "external_id", "like", like],
			[cc.CONVERSATION, "name", "like", like],
		]
		try:
			from jarz_pos.utils.phone import phone_search_terms

			for extra in phone_search_terms(term):
				if extra and extra != term:
					or_filters.append([cc.CONVERSATION, "phone", "like", f"%{extra}%"])
		except Exception:
			pass

	rows = frappe.get_all(
		cc.CONVERSATION,
		filters=filters,
		or_filters=or_filters or None,
		fields=cc.summary_fields(),
		order_by="last_message_at desc, modified desc",
		limit_page_length=limit_n + 1,
		ignore_permissions=True,
	)
	has_more = len(rows) > limit_n
	rows = rows[:limit_n]
	pending = cc.pending_draft_conversations([r.name for r in rows])
	from jarz_pos.services.chat_notes import open_note_counts

	note_counts = open_note_counts([r.name for r in rows])
	at = cc.now()
	return {
		"conversations": [cc.serialize_summary(r, r.name in pending, at, note_counts.get(r.name, 0)) for r in rows],
		"has_more": has_more,
		"open_count": frappe.db.count(cc.CONVERSATION, _visible_filters({"status": "Open"})),
		"category_counts": _category_counts(),
	}


def _customer_suggestion(conv: Any) -> dict[str, Any] | None:
	"""The customer the chat's phone (or a typed one) points at, for the one-tap link. Never raises."""
	if conv.customer:
		return None
	try:
		from jarz_pos.services import chat_customer_match as match

		return match.suggestion_for(conv.name)
	except Exception:
		return None


def _visible_filters(filters: dict[str, Any]) -> dict[str, Any]:
	"""*filters* limited to MAIN-number chats, for everyone.

	Inbox figures (open count, drawer badge, category counts) are the main inbox's: a branch
	number's chats are counted only in ``get_chat_metrics().by_number``.
	"""
	if cc.has_business_columns():
		return {**filters, "business_number": ["is", "not set"]}
	return filters


def _hidden_clause(params: dict[str, Any]) -> str:
	"""Raw-SQL twin of :func:`_visible_filters`."""
	return " and business_number is null" if cc.has_business_columns() else ""


def _category_counts() -> dict[str, int]:
	"""Supplier and Content Creator chats that are not Closed. Never raises."""
	counts = {"Supplier": 0, "Content Creator": 0}
	try:
		params: dict[str, Any] = {}
		rows = frappe.db.sql(
			"""
			select contact_category, count(*)
			from `tabJarz Chat Conversation`
			where status != 'Closed' and contact_category in ('Supplier', 'Content Creator')
			"""
			+ _hidden_clause(params)
			+ " group by contact_category",
			params,
		)
		for name, number in rows or []:
			counts[name] = int(number or 0)
	except Exception:
		pass
	return counts


@frappe.whitelist(methods=["POST"])
def get_conversation(name: str, limit: int | str | None = 50, before: str | None = None) -> dict[str, Any]:
	"""One thread: summary, messages (oldest to newest), the Pending draft, the customer card.

	Opening a thread marks it read (``unread_count`` = 0) and, on WhatsApp,
	sends blue ticks for the newest inbound message in the background. That is
	a write, so this is POST only: a forged GET link cannot mark a thread read.
	"""
	_gate()
	conv = _conversation_or_throw(name)
	limit_n = _int(limit, 50, _MAX_MESSAGES)
	filters: dict[str, Any] = {"conversation": conv.name}
	if before:
		filters["timestamp"] = ["<", before]
	rows = frappe.get_all(
		cc.MESSAGE,
		filters=filters,
		fields=cc.message_fields(),
		order_by="timestamp desc, creation desc",
		limit_page_length=limit_n + 1,
		ignore_permissions=True,
	)
	has_more = len(rows) > limit_n
	rows = list(reversed(rows[:limit_n]))

	if int(conv.unread_count or 0) > 0 and not before:
		frappe.db.set_value(cc.CONVERSATION, conv.name, "unread_count", 0, update_modified=False)
		# A branch number's chats are only monitored: never send the customer read receipts.
		if conv.channel == cc.WHATSAPP and not conv.get("business_number"):
			wamid = next(
				(
					r.external_message_id
					for r in reversed(rows)
					if r.direction == "Inbound" and r.external_message_id
				),
				None,
			)
			if wamid:
				try:
					frappe.enqueue(
						"jarz_pos.services.chat_meta_client.wa_mark_read",
						queue="short",
						timeout=60,
						wamid=wamid,
					)
				except Exception:
					pass
		cc.publish_chat_update(conv.name, "status")

	from jarz_pos.services import chat_media_send as ms

	summary = cc.load_summary(conv.name)
	if summary is not None:
		summary["can_send_media"] = ms.can_send_media(conv.channel)
		summary["reaction_choices"] = ms.reaction_choices(conv.channel)
		from jarz_pos.services.chat_fact_approval import can_approve

		summary["can_approve_facts"] = can_approve()
	return {
		"conversation": summary,
		"messages": [cc.serialize_message(r, conv.channel) for r in rows],
		"draft": cc.pending_draft(conv.name),
		"customer": cc.customer_card(conv.customer),
		"customer_suggestion": _customer_suggestion(conv),
		"notes": chat_notes.list_notes(conv.name),
		"has_more": has_more,
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_order_prefill(conversation: str, with_order: int | str | None = None) -> dict[str, Any]:
	"""What the order screen needs to start an order from this chat.

	With ``with_order=1`` the AI also reads the order out of the chat (items,
	bundles, a new address or phone, notes); see ``chat_order.order_from_chat``.
	``precomputed`` is true when that read was already done in the background
	(``chat_order.precompute_job``) and the chat has not changed since.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	customer = None
	if conv.customer:
		row = frappe.db.get_value(
			"Customer", conv.customer, ["name", "customer_name", "mobile_no"], as_dict=True
		)
		if row:
			customer = {"name": row.name, "customer_name": row.customer_name, "mobile_no": row.mobile_no}
	phone = conv.phone or (customer or {}).get("mobile_no") or None
	out = {
		"customer": customer,
		"phone": phone,
		"contact_name": conv.contact_name or None,
		"precomputed": False,
	}
	if frappe.utils.cint(with_order):
		from jarz_pos.services import chat_order

		# Prepared in the background when the customer's last message came in; it
		# is served only while no message has been added since (see chat_order).
		prepared = chat_order.cached_prefill(conv.name)
		if prepared:
			result = prepared["result"]
			chat_order.record_usage(conv.name, result["order"], result.get("_usage") or {})
			chat_order.drop_prefill(conv.name)
			out["precomputed"] = True
		else:
			result = chat_order.order_from_chat(conv.name)
		out.update({k: v for k, v in result.items() if not k.startswith("_")})
	return out


@frappe.whitelist(methods=["GET", "POST"])
def get_customer_orders(conversation: str, limit: int | str | None = None) -> dict[str, Any]:
	"""The linked customer's past orders, newest first, with their lines, address and courier.

	``{"customer": name | None, "orders": [...]}``; see ``chat_reorder.customer_orders``.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services import chat_reorder

	customer = conv.customer or None
	return {
		"customer": customer,
		"orders": chat_reorder.customer_orders(customer, limit) if customer else [],
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_reorder_prefill(conversation: str, invoice: str) -> dict[str, Any]:
	"""``get_order_prefill``'s answer, with the order built from a past *invoice* (no AI).

	The invoice must belong to the chat's linked customer.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	if not conv.customer:
		frappe.throw(_("Link this chat to a customer first."))
	invoice = str(invoice or "").strip()
	owner = frappe.db.get_value("Sales Invoice", invoice, "customer") if invoice else None
	if not owner:
		frappe.throw(_("Order {0} not found.").format(invoice or "?"), frappe.DoesNotExistError)
	if owner != conv.customer:
		frappe.throw(_("Order {0} belongs to another customer.").format(invoice), frappe.PermissionError)
	from jarz_pos.services import chat_reorder
	from jarz_pos.services.chat_settings import get_chat_settings
	from jarz_pos.services.chat_wa_accounts import conversation_pos_profile

	row = frappe.db.get_value(
		"Customer", conv.customer, ["name", "customer_name", "mobile_no"], as_dict=True
	)
	customer = (
		{"name": row.name, "customer_name": row.customer_name, "mobile_no": row.mobile_no} if row else None
	)
	result = chat_reorder.order_from_invoice(invoice, conversation_pos_profile(conv, get_chat_settings()))
	return {
		"customer": customer,
		"phone": conv.phone or (customer or {}).get("mobile_no") or None,
		"contact_name": conv.contact_name or None,
		"precomputed": False,
		**{k: v for k, v in result.items() if not k.startswith("_")},
	}


@frappe.whitelist(methods=["GET", "POST"])
def get_chat_metrics(from_date: str | None = None, to_date: str | None = None) -> dict[str, Any]:
	"""Inbox metrics for a date range (default: the last 7 days). ``by_number`` splits it per WhatsApp number."""
	_gate()
	from jarz_pos.services import chat_wa_accounts
	from jarz_pos.services.chat_metrics import get_metrics

	return get_metrics(from_date, to_date, hidden=chat_wa_accounts.hidden_numbers())


@frappe.whitelist(methods=["GET", "POST"])
def get_business_numbers() -> list[dict[str, Any]]:
	"""The WhatsApp numbers the inbox runs on: the main number first, then every extra one."""
	_gate()
	from jarz_pos.services import chat_wa_accounts

	rows = chat_wa_accounts.list_numbers()
	hidden = set(chat_wa_accounts.hidden_numbers())
	return [r for r in rows if r["name"] not in hidden]


@frappe.whitelist(methods=["POST"])
def activate_business_number(name: str) -> dict[str, Any]:
	"""Connect an extra number (System Manager only): subscribe its WABA, read its phone info and
	request the coexistence history sync. Run it within 24 h of onboarding and accept "Share chat
	history" on the branch phone. Never raises for a Meta failure: see ``errors``."""
	_gate((ROLES.SYSTEM_MANAGER,))
	from jarz_pos.services import chat_wa_accounts

	name = str(name or "").strip()
	if not name or not frappe.db.exists(chat_wa_accounts.NUMBER_DOCTYPE, name):
		frappe.throw(_("WhatsApp number {0} not found.").format(name or "?"), frappe.DoesNotExistError)
	return chat_wa_accounts.activate_number(name)


@frappe.whitelist(methods=["GET", "POST"])
def get_unread_total() -> dict[str, Any]:
	"""Drawer badge: open conversations and total unread messages."""
	_gate()
	open_count = frappe.db.count(cc.CONVERSATION, _visible_filters({"status": "Open"}))
	params: dict[str, Any] = {}
	rows = frappe.db.sql(
		"""
		select coalesce(sum(unread_count), 0)
		from `tabJarz Chat Conversation`
		where status != 'Closed'
		"""
		+ _hidden_clause(params),
		params,
	)
	return {"open_count": int(open_count or 0), "unread_total": int((rows[0][0] if rows else 0) or 0)}


# ── replies and drafts ──────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def send_message(conversation: str, text: str) -> dict[str, Any]:
	"""Send a free-typed reply. Supersedes any live draft of the conversation."""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services.chat_send import send_text

	message = send_text(conv.name, text, frappe.session.user)
	return {"message": message}


@frappe.whitelist(methods=["POST"])
def send_media() -> dict[str, Any]:
	"""Send one photo / video / voice note / file (multipart: ``conversation``, ``caption``, ``file``)."""
	_gate()
	conv = _conversation_or_throw(frappe.form_dict.get("conversation"))
	upload = (getattr(frappe, "request", None) and frappe.request.files.get("file")) or None
	if upload is None:
		frappe.throw(_("No file was uploaded."))
	from jarz_pos.services import chat_media_send as ms

	content = upload.read()
	message = ms.send_media(
		conv.name,
		frappe.session.user,
		upload.filename or "",
		content,
		upload.mimetype or upload.content_type,
		frappe.form_dict.get("caption"),
	)
	return {"message": message}


@frappe.whitelist(methods=["POST"])
def react_to_message(message: str, emoji: str | None = "") -> dict[str, Any]:
	"""Put our emoji on a customer's message (``emoji=""`` removes it)."""
	_gate()
	_guard_message(message)
	from jarz_pos.services import chat_media_send as ms

	return ms.react(str(message or "").strip(), emoji, frappe.session.user)


@frappe.whitelist(methods=["POST"])
def delete_message(message: str) -> dict[str, Any]:
	"""Delete our public comment reply for everyone (Facebook / Instagram comments only)."""
	_gate()
	_guard_message(message)
	from jarz_pos.services import chat_revise as rv

	return rv.delete_message(str(message or "").strip(), frappe.session.user)


@frappe.whitelist(methods=["POST"])
def edit_message(message: str, text: str) -> dict[str, Any]:
	"""Edit our public Facebook comment reply (Instagram comments and DMs cannot be edited)."""
	_gate()
	_guard_message(message)
	from jarz_pos.services import chat_revise as rv

	return rv.edit_message(str(message or "").strip(), text, frappe.session.user)


# nosemgrep: guest-whitelisted-method -- serves one file for a random 1-hour token minted when staff send it on Instagram; the token is the credential, unknown / expired tokens get 404
@frappe.whitelist(allow_guest=True, methods=["GET"])
def media_link(token: str | None = None) -> Any:
	"""Public, expiring link to a private chat file. Instagram fetches DM attachments by URL."""
	from werkzeug.wrappers import Response

	from jarz_pos.services import chat_media_send as ms

	found = ms.resolve_media_token(token)
	if found is None:
		return Response("Not found", status=404, mimetype="text/plain")
	content, mime, filename = found
	response = Response(content, status=200, mimetype=mime)
	safe = "".join(c for c in filename if c.isalnum() or c in "._- ") or "file"
	response.headers["Content-Disposition"] = f'inline; filename="{safe}"'
	response.headers["Cache-Control"] = "private, max-age=3600"
	response.headers["X-Content-Type-Options"] = "nosniff"
	return response


@frappe.whitelist(methods=["POST"])
def send_draft(draft: str, final_text: str) -> dict[str, Any]:
	"""Send a draft, as written or edited, and record how it was reviewed.

	Returns ``{message, draft, planted, caught, next_draft}``. ``message`` is
	null when a planted draft was blocked; ``next_draft`` is then the real one.
	"""
	_gate()
	row = _draft_or_throw(draft)
	lock = f"jarz_chat_draft:{row.name}"
	if not _claim(lock):
		frappe.throw(_("Someone else is already acting on this draft."))
	try:
		return _send_draft(row, final_text)
	finally:
		_release(lock)


def _send_draft(row: Any, final_text: Any) -> dict[str, Any]:
	from jarz_pos.services.chat_drafts import (
		complaint_requires_edit,
		decide_sent_status,
		planted_caught,
		planted_wrong_value,
	)
	from jarz_pos.services.chat_send import send_text

	status = frappe.db.get_value(cc.DRAFT, row.name, "status")
	if status != "Pending":
		frappe.throw(_("This draft is no longer pending ({0}).").format(status or "?"))
	final = str(final_text or "").strip()
	if not final:
		frappe.throw(_("The message is empty."))
	if complaint_requires_edit(row.is_complaint, row.draft_text, final):
		frappe.throw(_("Complaints need a personal reply: edit the draft before sending."))

	user = frappe.session.user
	as_is = str(row.draft_text or "").strip() == final

	if int(row.is_planted or 0) and as_is:
		# The planted wrong price went out unread: block it, never send it.
		frappe.db.set_value(
			cc.DRAFT,
			row.name,
			{"status": "Blocked", "planted_caught": 0, "final_text": final, **_review_fields(user)},
			update_modified=True,
		)
		next_draft = _promote_real_draft(row.real_draft)
		cc.publish_chat_update(row.conversation, "draft", draft=next_draft)
		return {
			"message": None,
			"draft": cc.load_draft(row.name),
			"planted": True,
			"caught": False,
			"planted_error": row.planted_error,
			"next_draft": next_draft,
		}

	message = send_text(row.conversation, final, user, draft=row.name)
	sent_status, distance = decide_sent_status(row.draft_text, final)
	values: dict[str, Any] = {
		"status": sent_status,
		"final_text": final,
		"edit_distance": distance,
		**_review_fields(user),
	}
	caught = False
	planted = bool(int(row.is_planted or 0))
	if planted:
		caught = planted_caught(final, planted_wrong_value(row.planted_error))
		values["planted_caught"] = 1 if caught else 0
		if row.real_draft:
			frappe.db.set_value(cc.DRAFT, row.real_draft, "status", "Superseded", update_modified=True)
	frappe.db.set_value(cc.DRAFT, row.name, values, update_modified=True)
	return {
		"message": message,
		"draft": cc.load_draft(row.name),
		"planted": planted,
		"caught": caught,
		# Revealed only after the review is done, so the moderator learns what was planted.
		"planted_error": row.planted_error if planted else None,
		"next_draft": None,
	}


@frappe.whitelist(methods=["POST"])
def reject_draft(draft: str, reason: str | None = None) -> dict[str, Any]:
	"""Reject a draft. Rejecting a planted draft counts as catching it."""
	_gate()
	row = _draft_or_throw(draft)
	lock = f"jarz_chat_draft:{row.name}"
	if not _claim(lock):
		frappe.throw(_("Someone else is already acting on this draft."))
	try:
		status = frappe.db.get_value(cc.DRAFT, row.name, "status")
		if status != "Pending":
			frappe.throw(_("This draft is no longer pending ({0}).").format(status or "?"))
		values: dict[str, Any] = {
			"status": "Rejected",
			"reject_reason": str(reason or "").strip()[:1000] or None,
			**_review_fields(frappe.session.user),
		}
		next_draft = None
		if int(row.is_planted or 0):
			values["planted_caught"] = 1
		frappe.db.set_value(cc.DRAFT, row.name, values, update_modified=True)
		if int(row.is_planted or 0):
			next_draft = _promote_real_draft(row.real_draft)
		cc.publish_chat_update(row.conversation, "draft", draft=next_draft)
		planted = bool(int(row.is_planted or 0))
		return {
			"draft": cc.load_draft(row.name),
			"next_draft": next_draft,
			"planted": planted,
			"planted_error": row.planted_error if planted else None,
		}
	finally:
		_release(lock)


@frappe.whitelist(methods=["POST"])
def regenerate_draft(conversation: str, hint: str | None = None) -> dict[str, Any]:
	"""Ask the AI for a fresh draft now (synchronous). ``hint`` steers it."""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services.chat_drafts import generate_draft

	name = generate_draft(conv.name, hint=str(hint or "").strip() or None)
	return {"draft": cc.load_draft(name)}


@frappe.whitelist(methods=["GET", "POST"])
def get_chat_notes(conversation: str) -> dict[str, Any]:
	"""The staff notes pinned to one chat, newest first."""
	_gate()
	conv = _conversation_or_throw(conversation)
	return {"notes": chat_notes.list_notes(conv.name)}


@frappe.whitelist(methods=["POST"])
def add_chat_note(conversation: str, note: str) -> dict[str, Any]:
	"""Pin a staff note to a chat (never sent to the customer). Pushed live to every chat user;
	the AI draft reads it as an instruction."""
	_gate()
	conv = _conversation_or_throw(conversation)
	row = chat_notes.add_note(conv.name, note)
	return {"note": row, "notes": chat_notes.list_notes(conv.name)}


@frappe.whitelist(methods=["POST"])
def set_chat_note_handled(note: str, handled: int | str | bool = 1) -> dict[str, Any]:
	"""Mark a note handled (or open again). Any chat user may: it is the moderator's ack."""
	_gate()
	value = str(handled).strip().lower() not in ("0", "false", "no", "")
	_guard_row_conversation(chat_notes.NOTE, note)
	row = chat_notes.set_resolved(note, value)
	return {"note": row, "notes": chat_notes.list_notes(row["conversation"])}


@frappe.whitelist(methods=["POST"])
def delete_chat_note(note: str) -> dict[str, Any]:
	"""Delete a note: its author or a manager."""
	_gate()
	_guard_row_conversation(chat_notes.NOTE, note)
	res = chat_notes.remove_note(note)
	return {"ok": True, "notes": chat_notes.list_notes(res["conversation"])}


@frappe.whitelist(methods=["POST"])
def approve_fact_conflict(
	draft: str,
	index: int | str,
	topic: str,
	fact_en: str | None = None,
	fact_ar: str | None = None,
	category: str | None = None,
) -> dict[str, Any]:
	"""Turn one ``fact_conflicts`` line of a draft into an Approved Brand Fact (managers only).

	Returns ``{fact, draft, approved_conflicts}``. Approving the same line twice
	returns the fact made the first time.
	"""
	_gate()
	from jarz_pos.services import chat_fact_approval as fa

	_guard_row_conversation(cc.DRAFT, draft)
	result = fa.approve(str(draft or "").strip(), index, topic, fact_en, fact_ar, category)
	conv = frappe.db.get_value(cc.DRAFT, result["draft"], "conversation")
	if conv:
		cc.publish_chat_update(conv, "draft")
	return result


@frappe.whitelist(methods=["GET", "POST"])
def get_flavour_availability() -> dict[str, Any]:
	"""Every priced flavour on the AI menu with its stock and availability.

	Returns ``{items: [{item_code, name, name_ar, size, size_ar, stock, auto,
	override, effective}], min_stock}``. ``auto`` is the stock verdict,
	``override`` is ``auto|available|paused``, ``effective`` what the AI uses.
	"""
	_gate()
	from jarz_pos.services import chat_availability as ca

	return ca.list_availability()


@frappe.whitelist(methods=["POST"])
def set_flavour_availability(item_code: str, availability: str) -> dict[str, Any]:
	"""A moderator forces one flavour ``available`` (stock lags: on the route, or in a
	branch but not moved yet) or ``paused``, or sets ``auto`` to follow the stock again.
	Returns the flavour's fresh row (see ``get_flavour_availability``)."""
	_gate()
	from jarz_pos.services import chat_availability as ca

	return {"item": ca.set_availability(item_code, availability)}


@frappe.whitelist(methods=["GET", "POST"])
def get_fact_overrides(
	from_date: str | None = None,
	to_date: str | None = None,
	limit: int | str | None = 100,
	start: int | str | None = 0,
) -> dict[str, Any]:
	"""Moments a moderator told the AI something that is not in our facts, newest first.

	Drafts whose ``fact_conflicts`` is set, in ``[from_date, to_date]`` (default:
	the last 30 days), each with who asked, what they typed, the conflicts and
	what finally went out. Planted check drafts are left out (their real twin shows).
	"""
	_gate()
	limit_n = _int(limit, 100, _MAX_LIST)
	try:
		offset = max(0, int(start or 0))
	except (TypeError, ValueError):
		offset = 0
	today = frappe.utils.getdate(cc.now())
	first = frappe.utils.getdate(from_date) if from_date else frappe.utils.add_days(today, -30)
	last = frappe.utils.getdate(to_date) if to_date else today
	filters: list[list[Any]] = [
		[cc.DRAFT, "fact_conflicts", "is", "set"],
		[cc.DRAFT, "is_planted", "=", 0],
		[cc.DRAFT, "creation", ">=", f"{first} 00:00:00"],
		[cc.DRAFT, "creation", "<", f"{frappe.utils.add_days(last, 1)} 00:00:00"],
	]
	if cc.has_business_columns():
		from jarz_pos.services import chat_wa_accounts

		hidden_chats = chat_wa_accounts.hidden_conversation_names()
		if hidden_chats:
			filters.append([cc.DRAFT, "conversation", "not in", hidden_chats])
	rows = frappe.get_all(
		cc.DRAFT,
		filters=filters,
		fields=[
			"name",
			"conversation",
			"creation",
			"owner",
			"moderator_hint",
			"fact_conflicts",
			"status",
			"final_text",
			"draft_text",
		],
		order_by="creation desc",
		start=offset,
		limit_page_length=limit_n + 1,
		ignore_permissions=True,
	)
	total = frappe.db.count(cc.DRAFT, filters=filters)
	has_more = len(rows) > limit_n
	rows = rows[:limit_n]
	convs: dict[str, Any] = {}
	if rows:
		convs = {
			c.name: c
			for c in frappe.get_all(
				cc.CONVERSATION,
				filters={"name": ["in", list({r.conversation for r in rows if r.conversation})]},
				fields=["name", "contact_name", "channel"],
				ignore_permissions=True,
			)
		}
	from jarz_pos.services import chat_fact_approval as fa

	approved = fa.approved_indexes(r.name for r in rows)
	return {
		"can_approve_facts": fa.can_approve(),
		"rows": [
			{
				"draft": r.name,
				"conversation": r.conversation,
				"contact_name": (convs.get(r.conversation) or {}).get("contact_name") or None,
				"channel": (convs.get(r.conversation) or {}).get("channel") or None,
				"created_at": cc.dt_str(r.creation),
				"requested_by": r.owner,
				"requested_by_name": cc.full_name(r.owner),
				"moderator_hint": r.moderator_hint or None,
				"conflicts": cc.split_warnings(r.fact_conflicts),
				"approved_conflicts": approved.get(r.name, []),
				"status": r.status,
				"final_text": r.final_text or None,
				"draft_text": r.draft_text or None,
			}
			for r in rows
		],
		"has_more": has_more,
		"total": int(total or 0),
	}


# ── conversation state ──────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def assign_conversation(conversation: str, user: str | None = None) -> dict[str, Any]:
	"""Assign to *user* (empty = the caller). The assignee must be able to use the inbox."""
	_gate()
	conv = _conversation_or_throw(conversation)
	target = str(user or "").strip() or frappe.session.user
	if target != frappe.session.user:
		if not frappe.db.get_value("User", target, "enabled"):
			frappe.throw(_("User {0} is not an enabled user.").format(target))
		if target != ROLES.ADMINISTRATOR and not set(frappe.get_roles(target)) & set(CHAT_ROLES):
			frappe.throw(_("{0} does not have access to the chat inbox.").format(target))
	frappe.db.set_value(cc.CONVERSATION, conv.name, "assigned_to", target, update_modified=True)
	summary = cc.load_summary(conv.name)
	cc.publish_chat_update(conv.name, "assigned", summary=summary)
	return {"conversation": summary}


@frappe.whitelist(methods=["POST"])
def set_conversation_status(conversation: str, status: str) -> dict[str, Any]:
	"""Close a conversation, or reopen it."""
	_gate()
	conv = _conversation_or_throw(conversation)
	status = str(status or "").strip()
	if status not in ("Open", "Closed"):
		frappe.throw(_("Status must be Open or Closed."))
	if status == "Closed":
		values: dict[str, Any] = {
			"status": "Closed",
			"waiting_since": None,
			"alert_sent_at": None,
			"alert_count": 0,
			"unread_count": 0,
		}
	else:
		waiting = conv.last_inbound_at if conv.last_direction == "Inbound" else None
		values = {"status": "Open", "waiting_since": waiting, "alert_sent_at": None, "alert_count": 0}
	frappe.db.set_value(cc.CONVERSATION, conv.name, values, update_modified=True)
	if status == "Closed":
		cc.supersede_live_drafts(conv.name)
	summary = cc.load_summary(conv.name)
	cc.publish_chat_update(conv.name, "status", summary=summary)
	return {"conversation": summary}


def _link(conv_name: str, customer: str) -> dict[str, Any]:
	"""Point the conversation at *customer* (and its last order); returns the new summary."""
	from jarz_pos.services.chat_ingest import _last_order

	frappe.db.set_value(
		cc.CONVERSATION,
		conv_name,
		{"customer": customer, "last_order": _last_order(customer)},
		update_modified=True,
	)
	summary = cc.load_summary(conv_name)
	cc.publish_chat_update(conv_name, "status", summary=summary)
	return summary


@frappe.whitelist(methods=["POST"])
def link_customer(conversation: str, customer: str) -> dict[str, Any]:
	"""Link the conversation to an existing Customer record."""
	_gate()
	conv = _conversation_or_throw(conversation)
	customer = str(customer or "").strip()
	if not customer or not frappe.db.exists("Customer", customer):
		frappe.throw(_("Customer {0} not found.").format(customer or "?"), frappe.DoesNotExistError)
	summary = _link(conv.name, customer)
	return {"conversation": summary, "customer": cc.customer_card(customer)}


@frappe.whitelist(methods=["POST"])
def unlink_customer(conversation: str) -> dict[str, Any]:
	"""Remove the chat's customer link (and its last order); the customer record is untouched."""
	_gate()
	conv = _conversation_or_throw(conversation)
	frappe.db.set_value(
		cc.CONVERSATION, conv.name, {"customer": None, "last_order": None}, update_modified=True
	)
	summary = cc.load_summary(conv.name)
	cc.publish_chat_update(conv.name, "status", summary=summary)
	return {"conversation": summary}


@frappe.whitelist(methods=["GET", "POST"])
def suggest_customers(conversation: str) -> dict[str, Any]:
	"""Candidate customers for the chat (phone, typed phone, same contact, name) and a prefill.

	``{"candidates": [...], "prefill": {...}}``; no AI. Never raises: on any
	problem the lists are empty.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services import chat_customer_match as match

	return match.suggest(conv.name)


@frappe.whitelist(methods=["GET", "POST"])
def get_new_customer_prefill(conversation: str) -> dict[str, Any]:
	"""The "new customer" form filled from the chat by the AI (name, phone, address, area, pin).

	One call, 20 s at most. When the AI fails the form without AI comes back with
	``"ai": false`` and an ``"ai_error"`` line, never an error.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services import chat_customer_match as match

	return match.ai_prefill(conv.name)


@frappe.whitelist(methods=["POST"])
def create_customer_from_chat(
	conversation: str,
	customer_name: str,
	mobile_no: str,
	address: str,
	territory: str,
	location_link: str | None = None,
	latitude: float | str | None = None,
	longitude: float | str | None = None,
) -> dict[str, Any]:
	"""Make a Customer from the chat and link the chat to it.

	A mobile that already belongs to a customer (any spelling, Customer or a
	linked Contact) creates nothing: ``{"existing": candidate, "conversation": ...}``
	so the app can offer "Link to this one". Otherwise the POS's own
	``create_customer`` runs (same validation and duplicate guards) and the chat
	is linked: ``{"conversation", "customer", "created": true}``.
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services import chat_customer_match as match
	from jarz_pos.utils.phone import normalize_phone

	name = " ".join(str(customer_name or "").split())
	address = str(address or "").strip()
	territory = str(territory or "").strip()
	mobile = normalize_phone(mobile_no)
	if not name or not mobile or not address or not territory:
		frappe.throw(_("Name, mobile, address and area are required."))

	found = match.customers_by_phone([mobile])
	if found:
		existing = match.candidates_for(found[:1])
		if existing:
			return {"existing": existing[0], "conversation": cc.load_summary(conv.name)}

	from jarz_pos.api.customer import create_customer

	created = create_customer(
		customer_name=name,
		mobile_no=mobile,
		customer_primary_address=address,
		territory_id=territory,
		location_link=str(location_link or "").strip() or None,
		latitude=latitude if latitude not in ("", None) else None,
		longitude=longitude if longitude not in ("", None) else None,
	)
	summary = _link(conv.name, created["name"])
	return {"conversation": summary, "customer": cc.customer_card(created["name"]), "created": True}


@frappe.whitelist(methods=["POST"])
def set_contact_category(conversation: str, category: str | None = "") -> dict[str, Any]:
	"""Set who is writing by hand (``Customer``, ``Supplier``, ``Content Creator``, ``Other``).

	A hand-set category is never overwritten by the AI. An empty *category*
	clears it and hands the chat back to the AI (the next draft classifies it).
	"""
	_gate()
	conv = _conversation_or_throw(conversation)
	category = str(category or "").strip()
	if category and category not in cc.CONTACT_CATEGORIES:
		frappe.throw(_("Category must be one of: {0}.").format(", ".join(cc.CONTACT_CATEGORIES)))
	if category:
		values = {
			"contact_category": category,
			"contact_category_source": "Manual",
			"contact_category_reason": None,
		}
	else:
		values = {"contact_category": None, "contact_category_source": None, "contact_category_reason": None}
	frappe.db.set_value(cc.CONVERSATION, conv.name, values, update_modified=True)
	summary = cc.load_summary(conv.name)
	cc.publish_chat_update(conv.name, "status", summary=summary)
	return {"conversation": summary}


@frappe.whitelist(methods=["POST"])
def import_chat_history(source: str = "status", business_number: str | None = None) -> dict[str, Any]:
	"""Bring past chats into the inbox (System Manager only).

	``whatsapp``: ask Meta for the business app's contacts and up to 6 months of
	chats (coexistence numbers, once, within 24 h of onboarding; the owner must
	tap "Share chats" on the phone). ``messenger`` / ``instagram``: queue a job
	that imports the last 20 messages of every Page thread. ``status``: the
	latest progress of each. Imported messages never push, draft or reopen a chat.

	``business_number`` (whatsapp only): a ``Jarz WhatsApp Number`` to sync; empty or ``main`` = the main number.
	"""
	_gate((ROLES.SYSTEM_MANAGER,))
	from jarz_pos.services import chat_history

	source = str(source or "status").strip().lower()
	if source == "whatsapp":
		number = str(business_number or "").strip()
		if number and number != "main":
			if not frappe.db.exists("Jarz WhatsApp Number", number):
				frappe.throw(_("WhatsApp number {0} not found.").format(number), frappe.DoesNotExistError)
			requested = chat_history.request_whatsapp_history(number)
		else:
			requested = chat_history.request_whatsapp_history()
		return {"requested": requested, "status": chat_history.history_status()}
	channel = {"messenger": cc.MESSENGER, "instagram": cc.INSTAGRAM}.get(source)
	if channel:
		frappe.enqueue(
			"jarz_pos.services.chat_history.backfill_page_history",
			queue="long",
			timeout=3600,
			job_id=f"jarz_chat_history_{source}",
			deduplicate=True,
			channel=channel,
		)
		return {"queued": source, "status": chat_history.history_status()}
	if source != "status":
		frappe.throw(_("Source must be whatsapp, messenger, instagram or status."))
	return {"status": chat_history.history_status()}


# ── order numbers and payment receipts from the chat ───────────────────


@frappe.whitelist(methods=["GET", "POST"])
def resolve_order_ref(ref: str, conversation: str | None = None) -> dict[str, Any]:
	"""Resolve an order number written in chat ("24129", "#24129", "طلب 24129", an invoice name).

	``{"found", "sales_invoice", "order_number", "customer", "customer_name",
	"posting_date", "state", "pos_profile", "docstatus", "belongs_to_chat_customer"}``;
	every field but ``found`` is ``None`` when nothing matches.
	"""
	_gate()
	chat_customer = None
	if conversation:
		chat_customer = _conversation_or_throw(conversation).customer or None
	from jarz_pos.services import chat_order_ref

	return chat_order_ref.resolve(ref, chat_customer)


@frappe.whitelist(methods=["POST"])
def attach_receipt_from_chat(
	message: str, sales_invoice: str, payment_method: str | None = None, amount: float | None = None
) -> dict[str, Any]:
	"""File the photo of chat *message* as the transfer proof of *sales_invoice*.

	Same receipt rules and branch scope as uploading from the order card.
	"""
	_gate()
	_guard_message(message)
	from jarz_pos.services import chat_receipt

	return chat_receipt.attach(str(message or "").strip(), str(sales_invoice or "").strip(), payment_method, amount)


@frappe.whitelist(methods=["GET", "POST"])
def get_receipt_targets(conversation: str) -> list[dict[str, Any]]:
	"""The linked customer's last 10 orders, for picking the one a receipt belongs to."""
	_gate()
	conv = _conversation_or_throw(conversation)
	from jarz_pos.services import chat_receipt

	return chat_receipt.receipt_targets(conv.customer or None)
