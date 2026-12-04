"""WhatsApp Business numbers behind the Jarz Inbox.

One **main** number lives in Jarz Chat Settings (``whatsapp_phone_number_id`` +
``whatsapp_access_token``). Any number of **extra** numbers (one per branch, Meta
coexistence) are ``Jarz WhatsApp Number`` rows. A conversation on an extra number has
``business_number`` set and a ``channel_key`` of ``WhatsApp@<phone_number_id>:<wa_id>``;
a conversation on the main number has ``business_number`` empty and keeps
``WhatsApp:<wa_id>`` exactly as before.

Everything that talks to Meta for a conversation gets its ``(phone_id, token)`` from
:func:`wa_account_for_conversation`; the follow-up templates and the staff assistant
never pass an account and so stay on the main number.
"""

from __future__ import annotations

from typing import Any

import frappe
from frappe import _

from jarz_pos.services.chat_settings import get_chat_settings

NUMBER_DOCTYPE = "Jarz WhatsApp Number"
MAIN = "main"
_CACHE_ATTR = "jarz_wa_number_cache"

DISABLED_MESSAGE = (
	"رقم الواتساب ده متوقف. فعّله من إعدادات أرقام الواتساب.\n"
	"This WhatsApp number is switched off. Enable it in Jarz WhatsApp Number to send from it."
)


def clear_cache() -> None:
	try:
		if hasattr(frappe.local, _CACHE_ATTR):
			delattr(frappe.local, _CACHE_ATTR)
	except Exception:
		pass


def _cache() -> dict[str, Any]:
	cache = getattr(frappe.local, _CACHE_ATTR, None)
	if cache is None:
		cache = {}
		try:
			setattr(frappe.local, _CACHE_ATTR, cache)
		except Exception:
			pass
	return cache


def main_phone_id() -> str:
	return str(get_chat_settings().get("whatsapp_phone_number_id") or "").strip()


def is_main(phone_id: Any) -> bool:
	"""True for an empty id or the settings' main number id."""
	pid = str(phone_id or "").strip()
	return not pid or pid == main_phone_id()


def get_number(name: str | None) -> dict[str, Any] | None:
	"""``{name, label, phone_number_id, display_phone_number, pos_profile, enabled}`` or ``None``."""
	if not name:
		return None
	cache = _cache()
	key = f"n:{name}"
	if key not in cache:
		cache[key] = frappe.db.get_value(
			NUMBER_DOCTYPE,
			name,
			["name", "label", "phone_number_id", "display_phone_number", "pos_profile", "enabled"],
			as_dict=True,
		)
	return cache[key] or None


def _create_number(phone_id: str, display: str | None) -> str | None:
	label = (display or phone_id)[:140]
	doc = frappe.get_doc(
		{
			"doctype": NUMBER_DOCTYPE,
			"label": label,
			"phone_number_id": phone_id,
			"display_phone_number": (display or "")[:140] or None,
			"enabled": 1,
			"auto_created": 1,
		}
	)
	try:
		doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		# A parallel worker made it first; our snapshot may predate it, so read for update.
		return frappe.db.get_value(NUMBER_DOCTYPE, {"phone_number_id": phone_id}, "name", for_update=True)
	return doc.name


def resolve_number(phone_id: Any, display: str | None = None, create: bool = True) -> str | None:
	"""The ``Jarz WhatsApp Number`` name for a webhook's ``phone_number_id``; ``None`` = main number.

	An id nobody has seen yet gets a row (``auto_created``, enabled, no branch) so a newly
	onboarded number starts flowing at once. Cached for the request.
	"""
	pid = str(phone_id or "").strip()
	if is_main(pid):
		return None
	cache = _cache()
	key = f"p:{pid}"
	if key in cache:
		return cache[key]
	name = frappe.db.get_value(NUMBER_DOCTYPE, {"phone_number_id": pid}, "name")
	if not name and create:
		name = _create_number(pid, str(display or "").strip() or None)
		cache = _cache()  # the new row's on_update cleared the cache; write to the live one
	elif name and display:
		# Learn the readable number the first time we see it.
		shown = frappe.db.get_value(NUMBER_DOCTYPE, name, "display_phone_number")
		if not shown:
			frappe.db.set_value(NUMBER_DOCTYPE, name, "display_phone_number", str(display)[:140], update_modified=False)
	cache[key] = name
	return name


def number_token(name: str) -> str:
	"""The number's own access token, or the settings' one when it has none."""
	token = ""
	try:
		doc = frappe.get_doc(NUMBER_DOCTYPE, name)
		token = str(doc.get_password("access_token", raise_exception=False) or "").strip()
	except Exception:
		token = ""
	return token or str(get_chat_settings().get("whatsapp_access_token") or "")


def wa_account_for_number(name: str | None, *, require_enabled: bool = True) -> tuple[str | None, str | None]:
	"""``(phone_id, token)`` for a business number; ``(None, None)`` means the main number.

	Raises ``MetaApiError`` (code ``number_disabled``) for a disabled number when
	*require_enabled*, so no send path can slip past the switch.
	"""
	if not name or name == MAIN:
		return None, None
	row = get_number(name)
	if not row:
		from jarz_pos.services.chat_meta_client import MetaApiError

		raise MetaApiError(f"WhatsApp number {name} not found", "config")
	if require_enabled and not int(row.get("enabled") or 0):
		from jarz_pos.services.chat_meta_client import MetaApiError

		raise MetaApiError(DISABLED_MESSAGE, "number_disabled")
	return str(row["phone_number_id"]), number_token(name)


def wa_account_for_conversation(conv: Any, *, require_enabled: bool = True) -> tuple[str | None, str | None]:
	"""``(phone_id, token)`` a conversation sends through; ``(None, None)`` = the main number."""
	get = conv.get if hasattr(conv, "get") else (lambda k, d=None: getattr(conv, k, d))
	return wa_account_for_number(get("business_number"), require_enabled=require_enabled)


def assert_conversation_sendable(conv: Any) -> None:
	"""Throw a user-facing error before anything is queued when the chat's number is switched off."""
	get = conv.get if hasattr(conv, "get") else (lambda k, d=None: getattr(conv, k, d))
	name = get("business_number")
	if not name:
		return
	row = get_number(name)
	if row and not int(row.get("enabled") or 0):
		frappe.throw(_(DISABLED_MESSAGE))


def conversation_pos_profile(conv: Any, settings: dict[str, Any] | None = None) -> str:
	"""The branch (POS Profile) a conversation's drafts, order prefill and availability use."""
	get = conv.get if hasattr(conv, "get") else (lambda k, d=None: getattr(conv, k, d))
	profile = str(get("business_pos_profile") or "").strip()
	if profile:
		return profile
	# Not stamped on the chat (or the number's branch was set later): the number's current branch.
	number = get("business_number")
	if number:
		current = str((get_number(number) or {}).get("pos_profile") or "").strip()
		if current:
			return current
	settings = settings if settings is not None else get_chat_settings()
	return str(settings.get("default_pos_profile") or "")


def list_numbers() -> list[dict[str, Any]]:
	"""Main first, then every extra number. The shape ``api.chat.get_business_numbers`` returns."""
	settings = get_chat_settings()
	out: list[dict[str, Any]] = [
		{
			"name": MAIN,
			"label": "Main number",
			"display_phone_number": str(settings.get("whatsapp_display_phone_number") or "") or None,
			"pos_profile": settings.get("default_pos_profile") or None,
			"is_main": True,
			"enabled": True,
		}
	]
	rows = frappe.get_all(
		NUMBER_DOCTYPE,
		fields=["name", "label", "display_phone_number", "pos_profile", "enabled"],
		order_by="label asc",
		ignore_permissions=True,
	)
	for r in rows:
		out.append(
			{
				"name": r.name,
				"label": r.label,
				"display_phone_number": r.display_phone_number or None,
				"pos_profile": r.pos_profile or None,
				"is_main": False,
				"enabled": bool(int(r.enabled or 0)),
			}
		)
	return out


def label_map() -> dict[str, dict[str, Any]]:
	"""``{number name: {label, pos_profile}}`` for list serialisation. Never raises."""
	try:
		rows = frappe.get_all(
			NUMBER_DOCTYPE, fields=["name", "label", "pos_profile"], ignore_permissions=True
		)
	except Exception:
		return {}
	return {r.name: {"label": r.label, "pos_profile": r.pos_profile} for r in rows}


def activate_number(name: str) -> dict[str, Any]:
	"""Connect a business number: subscribe its WABA, read its phone info, request the history sync.

	Every Meta call goes through ``chat_meta_client`` (kill switch + error mapping). A partial
	failure is collected in ``errors``; this never raises for a Meta problem.
	"""
	from jarz_pos.services import chat_history
	from jarz_pos.services import chat_meta_client as meta

	out: dict[str, Any] = {"subscribed": False, "phone": None, "history_requested": False, "errors": []}
	row = frappe.db.get_value(
		NUMBER_DOCTYPE, name, ["name", "phone_number_id", "waba_id", "display_phone_number"], as_dict=True
	)
	if not row:
		out["errors"].append(f"Number {name} not found")
		return out
	try:
		token = number_token(name)
	except Exception as exc:  # pragma: no cover - defensive
		out["errors"].append(f"token: {exc}")
		return out
	if row.waba_id:
		try:
			meta.wa_subscribe_app(row.waba_id, token)
			out["subscribed"] = True
		except meta.MetaApiError as exc:
			if "already" in str(exc.message).lower():
				out["subscribed"] = True
			else:
				out["errors"].append(f"subscribe: {exc}")
	else:
		out["errors"].append("subscribe: WABA id is empty, so the app was not subscribed")
	try:
		info = meta.wa_phone_info(row.phone_number_id, token) or {}
		out["phone"] = {
			k: info.get(k)
			for k in ("display_phone_number", "verified_name", "is_on_biz_app", "platform_type")
		}
		shown = str(info.get("display_phone_number") or "").strip()
		if shown and not row.display_phone_number:
			frappe.db.set_value(NUMBER_DOCTYPE, name, "display_phone_number", shown[:140], update_modified=False)
	except meta.MetaApiError as exc:
		out["errors"].append(f"phone info: {exc}")
	sync = chat_history.request_whatsapp_history(name)
	out["history"] = sync
	if sync.get("error"):
		out["errors"].append(f"history: {sync['error']}")
	else:
		out["history_requested"] = all(v.get("ok") for v in sync.values() if isinstance(v, dict))
		for k, v in sync.items():
			if isinstance(v, dict) and not v.get("ok"):
				out["errors"].append(f"{k}: {v.get('error')}")
	return out


# ── who may see a branch number's chats ─────────────────────────────────
#
# Chats on an extra (branch) number are monitoring logs: only managers and line managers see
# them. Administrator / System Manager / JARZ Manager see every number; a line manager sees
# the numbers whose ``pos_profile`` is one of their own branches; moderators and everyone else
# in CHAT_ROLES see main-number chats only. Everything is expressed as the list of HIDDEN
# numbers, because ``business_number not in (...)`` is null-safe, so main chats always pass.

_ALL_SEE_ROLES_LOWER = {"administrator", "system manager", "jarz manager"}
_LINE_ROLES_LOWER = {"jarz line manager", "jarz line manager alt"}


def _user_roles(user: str) -> set[str]:
	return {str(r).strip().lower() for r in (frappe.get_roles(user) or [])}


def user_branch_scope(user: str | None = None) -> list[str] | None:
	"""``None`` = sees every number; otherwise the POS Profiles whose numbers the user may see (maybe none)."""
	from jarz_pos.constants import ROLES

	user = user or frappe.session.user
	if user == "Administrator":
		return None
	roles = _user_roles(user)
	if roles & _ALL_SEE_ROLES_LOWER:
		return None
	if roles & (ROLES.LINE_MANAGER_TIER_LOWER | _LINE_ROLES_LOWER):
		from jarz_pos.utils.access_control import get_user_pos_profiles

		return sorted(set(get_user_pos_profiles(user) or []))
	return []


def can_see_number(business_number: str | None, user: str | None = None) -> bool:
	if not business_number:
		return True
	scope = user_branch_scope(user)
	if scope is None:
		return True
	row = get_number(business_number) or {}
	return bool(row.get("pos_profile")) and row.get("pos_profile") in scope


def hidden_numbers(user: str | None = None) -> list[str]:
	"""Names of the business numbers *user* may NOT see. Empty for managers (and before migrate)."""
	scope = user_branch_scope(user)
	if scope is None:
		return []
	# Fail closed: a failure here propagates (the request errors, nothing leaks). The only
	# "no numbers" answer is a site where the table does not exist yet (before migrate).
	exists = getattr(frappe.db, "table_exists", None)
	if exists is not None and not exists(NUMBER_DOCTYPE):
		return []
	rows = frappe.get_all(NUMBER_DOCTYPE, fields=["name", "pos_profile"], ignore_permissions=True)
	return sorted(r.name for r in rows if not (r.pos_profile and r.pos_profile in scope))


def assert_can_access(conversation: Any, user: str | None = None) -> None:
	"""Throw ``PermissionError`` unless *user* may see this conversation (a name, or a row with ``business_number``)."""
	if isinstance(conversation, str):
		number = frappe.db.get_value("Jarz Chat Conversation", conversation, "business_number") if conversation else None
	else:
		get = conversation.get if hasattr(conversation, "get") else (lambda k, d=None: getattr(conversation, k, d))
		number = get("business_number")
	if number and not can_see_number(number, user):
		frappe.throw(_("You are not permitted to access this conversation."), frappe.PermissionError)


def filter_recipients(users: list[str], business_number: str | None) -> list[str]:
	"""Realtime audience for a conversation: everyone on the main number, only the tier users on a branch's."""
	if not business_number:
		return list(users)
	return [u for u in users if can_see_number(business_number, u)]


def hidden_conversation_names(user: str | None = None) -> list[str]:
	"""Names of the conversations on numbers *user* may not see (for filters that cannot subquery)."""
	hidden = hidden_numbers(user)
	if not hidden:
		return []
	return frappe.get_all(
		"Jarz Chat Conversation",
		filters={"business_number": ["in", hidden]},
		pluck="name",
		limit_page_length=0,
		ignore_permissions=True,
	)
