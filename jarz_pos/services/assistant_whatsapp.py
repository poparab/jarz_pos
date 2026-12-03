"""Staff AI assistant over WhatsApp: a voice note or text from a staff phone becomes a draft.

``chat_ingest.process_webhook`` calls :func:`handle_inbound` for every inbound WhatsApp
message BEFORE the customer flow. It returns True only when the message came from the
phone of exactly one Active Employee whose User may use the assistant; the message is
then answered here (queued job: transcribe -> ``assistant.interpret_for_user`` ->
``wa_send_text``) and never becomes a customer conversation. Everything else returns
False and does nothing, so the customer inbox is untouched (the setting is off by default).

Nothing is confirmed from WhatsApp: a draft gets a link that opens the app's assistant
page, where the staff member confirms.
"""

from __future__ import annotations

import inspect
import re
from typing import Any

import frappe

SETTINGS_DOCTYPE = "Jarz Chat Settings"
SETTING_FIELD = "assistant_whatsapp_enabled"
DEDUPE_PREFIX = "jarz_assistant_wa:"
DEDUPE_TTL_SECONDS = 24 * 60 * 60
JOB_TIMEOUT = 300
MAX_REPLY_CHARS = 3500
RATE_LIMIT_PER_HOUR = 30
ASK_TTL_SECONDS = 30 * 60
ASK_PREFIX = "jarz_assistant_wa_ask:"
RATE_PREFIX = "jarz_assistant_wa_rate:"
MAX_ROW_LINES = 8
SLOW_DOWN = "استنى شوية وابعت تاني بعد شوية"
IMAGE_NOTICE = "ابعت الصور من التطبيق:"
#: Message types a staff phone may send that the assistant cannot read: answered with a pointer to the app.
APP_ONLY_TYPES = ("image", "sticker", "location", "document", "video", "contacts")
APOLOGY = "معرفتش أفهم، جرب تاني من التطبيق"
LINK_HINT = "افتح الرابط وأكد من التطبيق"

# Match results of :func:`match_staff`.
MATCHED = "matched"
AMBIGUOUS = "ambiguous"
NO_EMPLOYEE = "no_employee"
NO_USER = "no_user"
NO_KINDS = "no_kinds"


def normalise_phone(value: Any) -> str:
	"""Egyptian mobile as ``01xxxxxxxxx`` (01x..., 201x..., +201x..., 00201x..., spaces/dashes); else ``""``."""
	digits = re.sub(r"\D", "", str(value or ""))
	if digits.startswith("00"):
		digits = digits[2:]
	if digits.startswith("20") and len(digits) == 12:
		digits = "0" + digits[2:]
	elif len(digits) == 10 and digits.startswith("1"):
		digits = "0" + digits
	if len(digits) == 11 and digits.startswith("01"):
		return digits
	return ""


def mask_phone(number: str) -> str:
	"""``0100****567`` for logs and the probe."""
	number = str(number or "")
	return f"{number[:4]}****{number[-3:]}" if len(number) >= 8 else "****"


def _setting_on() -> bool:
	from jarz_pos.utils.settings_utils import single_flag

	return bool(single_flag(SETTINGS_DOCTYPE, SETTING_FIELD, False))


def _employee_rows() -> list[dict[str, Any]]:
	return frappe.get_all(
		"Employee",
		filters={"status": "Active", "cell_number": ["is", "set"]},
		fields=["name", "cell_number", "user_id"],
		limit_page_length=0,
	)


def _user_enabled(user: str) -> bool:
	return bool(user) and bool(frappe.db.get_value("User", user, "enabled"))


def _user_has_kinds(user: str) -> bool:
	"""True when the assistant would offer this user at least one kind (the bootstrap gates)."""
	from jarz_pos.services import assistant

	previous = frappe.session.user
	try:
		if previous != user:
			frappe.set_user(user)
		kinds = (assistant.bootstrap(user) or {}).get("kinds") or {}
		return any(bool(v) for v in kinds.values())
	finally:
		if frappe.session.user != previous:
			frappe.set_user(previous)


def match_staff(number: Any, rows: list[dict[str, Any]] | None = None) -> tuple[str, str | None]:
	"""``(status, user)`` for a phone number. ``user`` is set only when ``status == MATCHED``."""
	wanted = normalise_phone(number)
	if not wanted:
		return NO_EMPLOYEE, None
	rows = _employee_rows() if rows is None else rows
	found = [r for r in rows if normalise_phone(r.get("cell_number")) == wanted]
	if not found:
		return NO_EMPLOYEE, None
	if len(found) > 1:
		return AMBIGUOUS, None
	user = str(found[0].get("user_id") or "").strip()
	if not user or not _user_enabled(user):
		return NO_USER, None
	if not _user_has_kinds(user):
		return NO_KINDS, None
	return MATCHED, user


def _site_link(request: str | None = None) -> str:
	host = str(frappe.utils.get_url() or "").strip().rstrip("/")
	host = re.sub(r"^https?://", "", host)
	base = f"https://{host}/pos/#/assistant"
	return f"{base}?request={request}" if request else base


def _row_lines(rows: Any) -> list[str]:
	"""Short lines for the rows of an ask / business answer (at most ``MAX_ROW_LINES``)."""
	out: list[str] = []
	for row in (rows or [])[:MAX_ROW_LINES] if isinstance(rows, list) else []:
		if isinstance(row, dict):
			text = " - ".join(str(v) for v in row.values() if v not in (None, "") and not isinstance(v, (dict, list)))
		else:
			text = str(row)
		if text.strip():
			out.append("- " + text.strip()[:160])
	return out


def build_reply(result: dict[str, Any], transcript: str | None = None) -> str:
	"""The WhatsApp text for one interpret response (and its ``more`` actions). Pure but for the host."""
	heard = f"سمعت: {transcript.strip()[:300]}" if transcript and transcript.strip() else ""
	parts: list[str] = []
	links: list[str] = []
	for item in [result, *(result.get("more") or [])]:
		if not isinstance(item, dict):
			continue
		answer = str(item.get("answer") or "").strip()
		line = answer or str(item.get("say") or "").strip()
		if line:
			parts.append(line)
		for row_line in _row_lines(item.get("rows")):
			parts.append(row_line)
		ask = str(item.get("ask_back") or "").strip()
		if ask and ask != line:
			parts.append(ask)
		for warning in (item.get("warnings") or [])[:2]:
			if isinstance(warning, str) and warning.strip():
				parts.append(f"تنبيه: {warning.strip()}")
		request = str(item.get("request") or "").strip()
		if item.get("draft") and request:
			links.append(_site_link(request))
	if links:
		parts.append(LINK_HINT)
		parts.extend(links)
	if not parts:
		return APOLOGY
	text = "\n".join([heard, *parts] if heard else parts).strip()
	return text[:MAX_REPLY_CHARS]


def handle_inbound(event: dict[str, Any]) -> bool:
	"""True when this WhatsApp message belongs to the staff assistant (the customer flow skips it)."""
	if not isinstance(event, dict):
		return False
	if event.get("kind") != "message" or event.get("channel") != "WhatsApp":
		return False
	if event.get("direction") != "Inbound" or event.get("history"):
		return False
	mtype = event.get("message_type")
	if mtype == "text":
		if not str(event.get("body") or "").strip():
			return False
	elif mtype == "audio":
		if not event.get("media_id"):
			return False
	elif mtype not in APP_ONLY_TYPES:
		return False
	if not _setting_on():
		return False
	# The sender's number only: a hidden-number (BSUID) sender is never matched to an Employee.
	number = normalise_phone(event.get("phone"))
	status, user = match_staff(number)
	if status != MATCHED or not user:
		return False
	wamid = str(event.get("external_message_id") or "")
	cache = frappe.cache()
	key = cache.make_key(DEDUPE_PREFIX + wamid) if wamid else None
	if key and not _set_if_absent(cache, key):
		return True  # Meta redelivered it: already answered, still not a customer message
	try:
		count = _hit_rate(cache, user)
		if count > RATE_LIMIT_PER_HOUR + 1:
			return True  # already told once this hour
		to = number.replace("0", "20", 1)  # 01xxxxxxxxx -> 201xxxxxxxxx, the form wa_send_text takes
		if count == RATE_LIMIT_PER_HOUR + 1:
			job, extra = "send_notice", {"text": SLOW_DOWN}
		elif mtype in APP_ONLY_TYPES:
			job, extra = "send_notice", {"text": f"{IMAGE_NOTICE} {_site_link()}"}
		else:
			job, extra = "process_message", {
				"user": user,
				"message_type": mtype,
				"text": str(event.get("body") or ""),
				"media_id": event.get("media_id"),
				"media_mime": event.get("media_mime"),
				"wamid": wamid,
			}
		frappe.enqueue(
			f"jarz_pos.services.assistant_whatsapp.{job}",
			queue="short",
			timeout=JOB_TIMEOUT,
			enqueue_after_commit=True,
			to=to,
			**extra,
		)
	except Exception:
		if key:
			cache.delete(key)
		raise
	return True


def _set_if_absent(cache: Any, key: str) -> bool:
	"""Atomic claim of ``key`` for a day: True for the first caller only."""
	try:
		return bool(cache.set(key, 1, nx=True, ex=DEDUPE_TTL_SECONDS))
	except TypeError:  # a cache wrapper without nx
		if cache.get(key):
			return False
		cache.set(key, 1, ex=DEDUPE_TTL_SECONDS)
		return True


def _hit_rate(cache: Any, user: str) -> int:
	"""Messages handled for this user in the current hour (counts this one)."""
	key = cache.make_key(f"{RATE_PREFIX}{user}:{frappe.utils.now_datetime():%Y%m%d%H}")
	count = int(cache.incr(key))
	if count == 1:
		cache.expire(key, 3600)
	return count


def _download_audio(media_id: str) -> tuple[bytes, str | None]:
	"""The voice note's bytes, the way ``chat_ingest.download_media`` fetches a WhatsApp file."""
	from jarz_pos.services import chat_meta_client as meta
	from jarz_pos.services.chat_settings import get_chat_settings

	info = meta.wa_media_info(media_id)
	size = info.get("file_size")
	if size and str(size).isdigit() and int(size) > meta.MAX_MEDIA_BYTES:
		raise meta.MetaApiError("Media is larger than 16 MB", "too_large")
	content, ctype = meta.download(info.get("url"), get_chat_settings().get("whatsapp_access_token"))
	return content, info.get("mime_type") or ctype


def _send(to: str, text: str) -> None:
	"""Send and remember the wamid, so its status webhook never becomes a "sent from Business Suite" reply."""
	from jarz_pos.services import chat_common as cc
	from jarz_pos.services import chat_meta_client as meta

	cc.remember_not_a_reply(meta.wa_send_text(to, text))


def send_notice(to: str, text: str) -> None:
	"""Queued job: one short fixed reply (image pointer, slow-down). Never raises."""
	try:
		_send(to, text)
	except Exception:
		_log_error(f"notice failed to={mask_phone(normalise_phone(to))}")


def _ask_key(to: str) -> str:
	return frappe.cache().make_key(ASK_PREFIX + normalise_phone(to))


def _take_pending_ask(to: str) -> str | None:
	"""The request the last reply asked back on (30 min), cleared once read."""
	cache = frappe.cache()
	key = _ask_key(to)
	value = cache.get(key)
	if value:
		cache.delete(key)
	return value.decode() if isinstance(value, bytes) else (str(value) if value else None)


def process_message(
	user: str,
	to: str,
	message_type: str = "text",
	text: str = "",
	media_id: str | None = None,
	media_mime: str | None = None,
	wamid: str | None = None,
) -> str:
	"""Queued job: transcribe if audio, interpret as ``user``, reply on WhatsApp. Never raises."""
	reply = APOLOGY
	previous = None
	try:
		previous = frappe.session.user
		frappe.set_user(user)
		transcript = None
		if message_type == "audio":
			from jarz_pos.services import chat_transcribe

			content, mime = _download_audio(str(media_id))
			transcript, _model = chat_transcribe.transcribe_bytes(content, media_mime or mime)
			text = transcript
		from jarz_pos.services import assistant

		kwargs: dict[str, Any] = {"text": text, "source": "whatsapp"}
		pending = _take_pending_ask(to)
		# TODO: B1's interpret_for_user has no follow_up_of yet; it is passed once the signature has it.
		if pending and "follow_up_of" in inspect.signature(assistant.interpret_for_user).parameters:
			kwargs["follow_up_of"] = pending
		result = assistant.interpret_for_user(user, **kwargs)
		reply = build_reply(result or {}, transcript)
		if (result or {}).get("ask_back") and (result or {}).get("request"):
			frappe.cache().set(_ask_key(to), str(result["request"]), ex=ASK_TTL_SECONDS)
	except Exception:
		try:
			frappe.db.rollback()
		except Exception:
			pass
		_log_error(f"to={mask_phone(normalise_phone(to))} wamid={str(wamid or '')[-8:]}")
		reply = APOLOGY
	finally:
		if previous is not None:
			try:
				frappe.set_user(previous)
			except Exception:
				pass
	try:
		_send(to, reply)
	except Exception:
		_log_error(f"send failed to={mask_phone(normalise_phone(to))}")
	return reply


def _log_error(note: str) -> None:
	try:
		frappe.log_error(title="assistant whatsapp: failed", message=f"{note}\n{frappe.get_traceback()}")
	except Exception:
		pass
