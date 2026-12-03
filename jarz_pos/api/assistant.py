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
def search_items(query: str = "", kind: str = "", limit: int = 20) -> dict[str, Any]:
	"""Items a card's picker may offer for ``kind``, matched on code or name."""
	return svc.search_items(frappe.session.user, query=query, kind=kind, limit=limit)


@frappe.whitelist(methods=["GET", "POST"])
def search_refs(kind: str = "", query: str = "", limit: int = 20) -> dict[str, Any]:
	"""Pickers for the Release 2 cards: ``{"results": [{"value", "label", "sub"}]}``.

	``kind``: recurring, employee, party, user, invoice, label or shift_type.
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
) -> dict[str, Any]:
	"""Turn a voice note / photo / text into drafts (base64 media, JSON body).

	The first action fills the v1 fields; further actions of the same note are in ``more``.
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
	)


@frappe.whitelist(methods=["POST"])
def confirm(request: str, draft: Any) -> dict[str, Any]:
	"""Post the (edited) draft through the existing endpoint; never twice."""
	return svc.confirm(frappe.session.user, request, draft)


@frappe.whitelist(methods=["POST"])
def discard(request: str) -> dict[str, Any]:
	"""Drop a draft the user does not want."""
	return svc.discard(frappe.session.user, request)
