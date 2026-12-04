"""Jarz Staff Assistant endpoints: thin wrappers over ``services.assistant``.

``confirm`` calls the existing purchase / expense / production / count endpoints
in-process, so their own permission gates run; nothing here posts on its own.
"""

from __future__ import annotations

from typing import Any

import frappe

from jarz_pos.services import assistant as svc


@frappe.whitelist(methods=["GET", "POST"])
def bootstrap() -> dict[str, Any]:
	"""Which assistant functions this user may use, their POS profiles, today's date."""
	return svc.bootstrap(frappe.session.user)


@frappe.whitelist(methods=["GET", "POST"])
def search_items(query: str = "", kind: str = "", limit: int = 20, pos_profile: str = "") -> dict[str, Any]:
	"""Items a card's picker may offer for ``kind``, matched on code or name.

	``sales_order`` items carry their ``rate`` on the selling price list of ``pos_profile``.
	"""
	return svc.search_items(
		frappe.session.user, query=query, kind=kind, limit=limit, pos_profile=pos_profile
	)


@frappe.whitelist(methods=["GET", "POST"])
def search_refs(kind: str = "", query: str = "", limit: int = 20) -> dict[str, Any]:
	"""Pickers for the Release 2 cards: ``{"results": [{"value", "label", "sub"}]}``.

	``kind``: recurring, employee, party, user, invoice, label, shift_type, customer or task.
	``task`` (Version 7) lists the caller's visible open tasks as ``{"value": name, "label": title, "sub" /
	"description": "assignee . status"}``; ``query`` is searched by the board itself (``get_board(search=)``: title,
	description, name), so a task outside the assistant catalog's top 40 can still be picked.
	"""
	return svc.search_refs(frappe.session.user, kind=kind, query=query, limit=limit)


@frappe.whitelist(methods=["POST"])
def interpret(
	text: str | None = None,
	audio_data: str | None = None,
	audio_mime: str | None = None,
	image_data: str | None = None,
	image_mime: str | None = None,
	kind: str | None = None,
	pos_profile: str | None = None,
	follow_up_of: str | None = None,
	thread: str | None = None,
	images: Any = None,
	lang: str | None = None,
) -> dict[str, Any]:
	"""Turn a voice note / photo / text into drafts (base64 media, JSON body).

	``thread`` continues one of your conversations (none = a new one); ``images`` is a list of
	``{"data": base64, "mime"}`` (up to 4 photos with ``image_data``): text, voice and photos are ONE message.

	The first action fills the v1 fields; further actions of the same note are in ``more``.
	``follow_up_of`` (an open draft of yours) revises THAT request: the answer to its ``ask_back`` or a voice edit.

	Version 9: the reply is in the language of the person's words (English or Egyptian Arabic); ``lang``
	(``en`` / ``ar``, the app's locale) decides only when there are none (a photo alone). The response carries ``lang``.
	"""
	return svc.interpret(
		frappe.session.user,
		text=text,
		audio_data=audio_data,
		audio_mime=audio_mime,
		image_data=image_data,
		image_mime=image_mime,
		kind=kind,
		pos_profile=pos_profile,
		follow_up_of=follow_up_of,
		thread=thread,
		images=images,
		lang=lang,
	)


@frappe.whitelist(methods=["GET", "POST"])
def get_request(request: str, lang: str | None = None) -> dict[str, Any]:
	"""One of your requests in the shape ``interpret`` returns (the WhatsApp deep link opens it).

	The reply carries the ``lang`` it was written in; ``lang`` here is only the fallback for an older request.
	"""
	return svc.get_request(frappe.session.user, request, lang=lang)


@frappe.whitelist(methods=["GET", "POST"])
def threads(limit: int = 30, start: int = 0, search: str = "") -> dict[str, Any]:
	"""Your conversations with the assistant, last activity first (own requests only)."""
	from jarz_pos.services import assistant_threads

	return assistant_threads.list_threads(frappe.session.user, limit=limit, start=start, search=search)


@frappe.whitelist(methods=["GET", "POST"])
def get_thread(thread: str) -> dict[str, Any]:
	"""The last 40 requests of one of your conversations, oldest first, each as ``get_request`` shows it."""
	from jarz_pos.services import assistant_threads

	return assistant_threads.get_thread(frappe.session.user, thread)


@frappe.whitelist(methods=["GET", "POST"])
def briefing(lang: str | None = None) -> dict[str, Any]:
	"""The morning briefing: ``assistant_ask.briefing`` for the logged-in user.

	Version 9: in ``lang`` (``en`` / ``ar``, the app's locale), else the user's profile language, else Arabic;
	the response carries ``lang``.
	"""
	return svc.run_briefing(frappe.session.user, lang=lang)


@frappe.whitelist(methods=["POST"])
def confirm(request: str, draft: Any) -> dict[str, Any]:
	"""Post the (edited) draft through the existing endpoint; never twice."""
	return svc.confirm(frappe.session.user, request, draft)


@frappe.whitelist(methods=["POST"])
def discard(request: str) -> dict[str, Any]:
	"""Drop a draft the user does not want."""
	return svc.discard(frappe.session.user, request)
