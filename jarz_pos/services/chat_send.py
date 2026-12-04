"""Send a moderator's reply to the customer, on whichever channel the thread lives.

Only ever called from a human action (``api/chat.send_message`` /
``send_draft``): nothing in the inbox sends on its own.

The routing rule is pure (:func:`decide_send_route`) so the window logic is
tested without Meta or a database:

* **WhatsApp**: free text only inside the 24-hour window. After it a template
  message is needed, which this inbox does not send.
* **Messenger / Instagram DM**: inside 24 hours a normal reply. From 24 hours to
  7 days a reply tagged ``HUMAN_AGENT``, but only while
  :data:`HUMAN_AGENT_APPROVED` is set. Meta refused that permission in App Review
  (Nov 2026), so for now nothing goes out after 24 hours.
* **Comments**: the first reply is a private (DM) reply, which Meta allows once
  per comment within 7 days; later replies, or any reply once the private window
  has closed, go public under the comment.

The outbound row is written ``queued`` and committed *before* the Graph call,
so an echo webhook arriving mid-call finds it, and a failure is kept as a
``failed`` row with Meta's error instead of vanishing.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

import frappe
from frappe import _

from jarz_pos.services import chat_common as cc

MAX_TEXT = 4096
CHANNEL_MAX_TEXT = {cc.MESSENGER: 2000, cc.INSTAGRAM: 1000}
HUMAN_AGENT_DAYS = 7
DM_HOURS = 24
#: Meta's Human Agent permission. It was refused in App Review, so any DM sent after
#: 24 hours fails at Meta. The inbox refuses it first, with a reason staff can act
#: on. Set to True once Meta approves it.
HUMAN_AGENT_APPROVED = False

ROUTE_WA = "wa_text"
ROUTE_DM = "dm"
ROUTE_PRIVATE = "private_reply"
ROUTE_PUBLIC = "public_reply"


def decide_send_route(
	channel: str,
	now: _dt.datetime,
	window_expires_at: Any,
	last_inbound_at: Any,
	private_reply_sent: Any,
	human_agent: bool | None = None,
) -> dict[str, Any]:
	"""``{ok, route, tag, error}``. ``error`` is a code, see :func:`_route_error`.

	``human_agent`` defaults to :data:`HUMAN_AGENT_APPROVED`.
	"""
	if human_agent is None:
		human_agent = HUMAN_AGENT_APPROVED
	expires = cc.to_dt(window_expires_at)
	last_in = cc.to_dt(last_inbound_at)
	if channel == cc.WHATSAPP:
		if expires is not None and now < expires:
			return {"ok": True, "route": ROUTE_WA, "tag": None, "error": None}
		return {"ok": False, "route": None, "tag": None, "error": "wa_window_closed"}
	if channel in (cc.MESSENGER, cc.INSTAGRAM):
		if last_in is None:
			return {"ok": False, "route": None, "tag": None, "error": "no_inbound"}
		age = now - last_in
		if age < _dt.timedelta(hours=DM_HOURS):
			return {"ok": True, "route": ROUTE_DM, "tag": None, "error": None}
		if not human_agent:
			return {"ok": False, "route": None, "tag": None, "error": "dm_24h_closed"}
		if age < _dt.timedelta(days=HUMAN_AGENT_DAYS):
			return {"ok": True, "route": ROUTE_DM, "tag": "HUMAN_AGENT", "error": None}
		return {"ok": False, "route": None, "tag": None, "error": "dm_window_closed"}
	if channel in cc.COMMENT_CHANNELS:
		if not int(private_reply_sent or 0) and expires is not None and now < expires:
			return {"ok": True, "route": ROUTE_PRIVATE, "tag": None, "error": None}
		return {"ok": True, "route": ROUTE_PUBLIC, "tag": None, "error": None}
	return {"ok": False, "route": None, "tag": None, "error": "unknown_channel"}


def _route_error(code: str | None) -> str:
	if code == "wa_window_closed":
		return _("The 24-hour WhatsApp window has closed. A template message is needed.")
	if code == "dm_24h_closed":
		return _(
			"More than 24 hours have passed since the customer's last message, so Meta does not "
			"allow a reply from Jarz. Reply from Meta Business Suite (Messenger) or the Instagram "
			"app, or wait for the customer to write again."
		)
	if code == "dm_window_closed":
		return _("The 7-day reply window has closed. The customer has to message first.")
	if code == "no_inbound":
		return _("The customer has not messaged this page yet, so a reply cannot be sent.")
	return _("This conversation's channel cannot be replied to from the inbox.")


def text_limit(channel: str) -> int:
	return min(MAX_TEXT, CHANNEL_MAX_TEXT.get(channel, MAX_TEXT))


def validate_text(channel: str, text: Any) -> str:
	clean = str(text or "").strip()
	if not clean:
		frappe.throw(_("The message is empty."))
	limit = text_limit(channel)
	if len(clean) > limit:
		frappe.throw(
			_("The message is too long: {0} characters, the limit here is {1}.").format(len(clean), limit)
		)
	return clean


#: Meta's refusals of a private reply that will not change on a retry: 10900 the comment
#: already has its one private reply, 10901 the comment is past its 7-day window.
PRIVATE_REPLY_CLOSED_CODES = ("10900", "10901")
PRIVATE_REPLY_PAGE_MARK = "private replies to facebook pages are not allowed"


def private_reply_closed(exc: BaseException) -> bool:
	"""Whether Meta refused a private reply for good (so the next Send should be public)."""
	code = str(getattr(exc, "code", "") or "").split("/", 1)[0].strip()
	if code in PRIVATE_REPLY_CLOSED_CODES:
		return True
	return PRIVATE_REPLY_PAGE_MARK in str(exc).lower()


def friendly_send_error(exc: BaseException, route: str | None) -> str:
	"""What staff read under a failed bubble: plain words in Arabic and English, not Meta's text."""
	raw = str(exc)[:300] or type(exc).__name__
	code = str(getattr(exc, "code", "") or "").split("/", 1)[0].strip()
	if route == ROUTE_PRIVATE and private_reply_closed(exc):
		if code == "10900":
			why_ar, why_en = (
				"التعليق ده اتبعتله رسالة خاصة قبل كده",
				"This comment already got its private message",
			)
		elif code == "10901":
			why_ar, why_en = "فات أكتر من 7 أيام على التعليق", "The comment is more than 7 days old"
		else:
			why_ar, why_en = "صاحب التعليق صفحة مش شخص", "The comment was written by a Page, not a person"
		return (
			f"{why_ar}، فميتا مش بتسمح برسالة خاصة. اضغط ابعت تاني والرد هيتنشر تحت التعليق.\n"
			f"{why_en}, so Meta allows no private message. Press Send again to post the reply "
			f"publicly under the comment. ({raw})"
		)
	if code == "200" and "permission" in raw.lower():
		return (
			"ميتا رفضت الرد لأن صلاحية الرد على التعليقات مش مفعلة. رد من Meta Business Suite.\n"
			f"Meta refused: the app lacks the comment-reply permission. Reply from Meta Business Suite. ({raw})"
		)
	return raw


def private_reply_target(conv: Any) -> str:
	"""The comment a private reply answers: the newest comment the person wrote in this thread.

	A comment chat is keyed by its thread's first comment, which may be someone else's
	(the person replied inside another comment) and may be past its 7-day window. Meta
	sends a private reply to the author of the comment it names, so it must be theirs.
	Falls back to the thread's first comment when no inbound comment id is stored.
	"""
	try:
		rows = frappe.get_all(
			cc.MESSAGE,
			filters={
				"conversation": conv.name,
				"direction": "Inbound",
				"message_type": "comment",
				"external_message_id": ["is", "set"],
			},
			pluck="external_message_id",
			order_by="timestamp desc, creation desc",
			limit_page_length=1,
			ignore_permissions=True,
		)
	except Exception:
		rows = []
	return str(rows[0]) if rows and rows[0] else conv.external_id


def _call_meta(conv: Any, route: str, tag: str | None, text: str) -> str:
	from jarz_pos.services import chat_meta_client as meta

	if route == ROUTE_WA:
		from jarz_pos.services import chat_wa_accounts

		phone_id, token = chat_wa_accounts.wa_account_for_conversation(conv)
		if phone_id:
			return meta.wa_send_text(conv.external_id, text, phone_id=phone_id, token=token)
		return meta.wa_send_text(conv.external_id, text)
	if route == ROUTE_DM:
		if conv.channel == cc.INSTAGRAM:
			return meta.ig_send(conv.external_id, text, tag=tag)
		return meta.messenger_send(conv.external_id, text, tag=tag)
	instagram = conv.channel == cc.INSTAGRAM_COMMENT
	if route == ROUTE_PRIVATE:
		return meta.comment_private_reply(private_reply_target(conv), text, instagram=instagram)
	return meta.comment_public_reply(conv.external_id, text, instagram=instagram)


def record_system_message(
	external_id: str,
	body: str,
	external_message_id: str,
	*,
	customer: str | None = None,
	source: dict[str, Any] | None = None,
	when: Any = None,
) -> str | None:
	"""Show a WhatsApp message Jarz sent automatically (a follow-up template) in its chat.

	The row is Outbound / ``System`` with the template's text, so staff see it
	and the AI draft reads it. Only into a chat that already exists: most
	templates are never answered, and a chat each would bury the inbox. When a
	customer first writes back, ``customer_followups.show_templates_in_new_chat``
	adds their recent templates to the new chat. An Open chat keeps its status
	and summary, so a customer who is waiting still looks waiting. Returns the
	message name, or ``None`` when there is no chat or it was already stored.
	"""
	import json

	from jarz_pos.services import chat_ingest as ingest

	if not external_id or not external_message_id:
		return None
	if frappe.db.exists(cc.MESSAGE, {"external_message_id": external_message_id}):
		return None
	at = cc.to_dt(when) or cc.now()
	conv = ingest._find_conversation(cc.WHATSAPP, external_id)
	if conv is None:
		return None
	msg = frappe.get_doc(
		{
			"doctype": cc.MESSAGE,
			"conversation": conv.name,
			"direction": "Outbound",
			"message_type": "template",
			"body": body,
			"sent_via": "System",
			"status": "sent",
			"external_message_id": external_message_id,
			"timestamp": at,
			"raw_json": json.dumps(source, ensure_ascii=False) if source else None,
		}
	)
	msg.insert(ignore_permissions=True)
	updates: dict[str, Any] = {}
	if customer and not conv.get("customer"):
		updates["customer"] = customer
	last = cc.to_dt(conv.get("last_message_at"))
	if conv.get("status") != "Open" and (last is None or at >= last):
		updates.update(
			{
				"last_message_at": at,
				"last_outbound_at": at,
				"last_message_preview": cc.preview(body),
				"last_direction": "Outbound",
			}
		)
	if updates:
		frappe.db.set_value(cc.CONVERSATION, conv.name, updates, update_modified=True)
	cc.publish_chat_update(conv.name, "message", message=cc.load_message(msg.name))
	return msg.name


def send_text(conversation: str, text: str, user: str, draft: str | None = None) -> dict[str, Any]:
	"""Send *text* on *conversation* as *user*. Returns the Message shape.

	Throws (after recording a ``failed`` row) when Meta refuses; the caller's
	draft is untouched in that case, so the moderator can retry.
	"""
	conv = frappe.db.get_value(
		cc.CONVERSATION,
		conversation,
		[
			"name",
			"channel",
			"external_id",
			"status",
			"assigned_to",
			"window_expires_at",
			"last_inbound_at",
			"private_reply_sent",
			*(["business_number"] if cc.has_business_columns() else []),
		],
		as_dict=True,
	)
	if not conv:
		frappe.throw(_("Conversation {0} not found.").format(conversation), frappe.DoesNotExistError)
	if conv.channel == cc.WHATSAPP:
		from jarz_pos.services import chat_wa_accounts

		chat_wa_accounts.assert_conversation_sendable(conv)

	clean = validate_text(conv.channel, text)
	at = cc.now()
	route = decide_send_route(
		conv.channel, at, conv.window_expires_at, conv.last_inbound_at, conv.private_reply_sent
	)
	if not route["ok"]:
		frappe.throw(_route_error(route["error"]))

	msg = frappe.get_doc(
		{
			"doctype": cc.MESSAGE,
			"conversation": conv.name,
			"direction": "Outbound",
			"message_type": "comment" if conv.channel in cc.COMMENT_CHANNELS else "text",
			"body": clean,
			"sent_via": "App",
			"sent_by": user,
			"draft": draft,
			"status": "queued",
			"timestamp": at,
		}
	)
	msg.insert(ignore_permissions=True)
	frappe.db.commit()

	try:
		external_id = _call_meta(conv, route["route"], route["tag"], clean)
	except Exception as exc:
		error = friendly_send_error(exc, route["route"])[:500]
		frappe.db.set_value(cc.MESSAGE, msg.name, {"status": "failed", "error": error}, update_modified=True)
		if route["route"] == ROUTE_PRIVATE and private_reply_closed(exc):
			# Retrying the private reply can only fail the same way; the next Send posts publicly.
			frappe.db.set_value(cc.CONVERSATION, conv.name, "private_reply_sent", 1, update_modified=False)
		frappe.db.commit()
		cc.publish_chat_update(conv.name, "message", message=cc.load_message(msg.name))
		frappe.db.commit()
		frappe.throw(_("Sending failed: {0}").format(error))

	frappe.db.set_value(
		cc.MESSAGE, msg.name, {"status": "sent", "external_message_id": external_id}, update_modified=True
	)
	updates: dict[str, Any] = {
		"status": "Answered",
		"waiting_since": None,
		"alert_sent_at": None,
		"alert_count": 0,
		"unread_count": 0,
		"last_outbound_at": at,
		"last_message_at": at,
		"last_message_preview": cc.preview(clean),
		"last_direction": "Outbound",
	}
	if not conv.assigned_to:
		updates["assigned_to"] = user
	if route["route"] == ROUTE_PRIVATE:
		updates["private_reply_sent"] = 1
	frappe.db.set_value(cc.CONVERSATION, conv.name, updates, update_modified=True)
	cc.supersede_live_drafts(conv.name, keep=(draft,))

	message = cc.load_message(msg.name)
	cc.publish_chat_update(conv.name, "message", message=message)
	return message
