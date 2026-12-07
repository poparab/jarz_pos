"""Live Google Maps photos for a B2B lead (Places API, New).

The POS app shows a couple of real photos of a prospect's venue next to its
logo. The photos come straight from Google on demand and are **never stored**:
Google's Maps Platform terms forbid caching photos (or their URIs) beyond a
short-lived performance cache, while a Place ID may be kept indefinitely. So
the only thing in the database is ``Lead.custom_place_id``; the photo URIs live
for 30 minutes in Redis and nowhere else.

Two calls per uncached lead:

1. ``GET /v1/places/{place_id}`` with ``X-Goog-FieldMask: photos``. A field mask
   of just ``photos`` falls in the free "IDs Only" Place Details SKU.
2. ``GET /v1/{photo.name}/media?maxWidthPx=800&skipHttpRedirect=true`` for each
   of the first ``limit`` photos. ``skipHttpRedirect`` makes Google answer with
   JSON ``{"photoUri": ...}`` instead of a redirect; that URI carries no key, so
   it is safe to hand to the client. These calls are the billed ones, which is
   what the 30-minute cache is for.

The API key lives in ``Jarz POS Settings.google_places_api_key`` (Password) and
must never leave the server: it is not returned, and every logged string has it
redacted, because ``requests`` puts the full URL (query string and all) into its
exception messages.

Everything here is best-effort. A lead whose photos cannot be fetched still
opens; the caller just gets an empty list and a ``reason``.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import frappe
import requests

PLACES_BASE_URL = "https://places.googleapis.com/v1"

#: Seconds per Google call. The photos load after the lead screen is already up,
#: so a slow Google only delays the gallery, never the lead itself.
TIMEOUT_SEC = 10

#: Width Google scales each photo to. Enough for a phone gallery, and the
#: smaller the image the faster the card fills in on a mobile connection.
MAX_WIDTH_PX = 800

DEFAULT_LIMIT = 2
MIN_LIMIT = 1
MAX_LIMIT = 4

#: 30 minutes: long enough that reopening a lead does not re-bill, short enough
#: to stay a "temporary performance cache" in Google's terms.
CACHE_TTL_SEC = 30 * 60
CACHE_PREFIX = "jarz_pos:lead_photos:"

#: At most one Error Log row per this many seconds, so a revoked key does not
#: write one row per lead a rep opens.
ERROR_LOG_THROTTLE_SEC = 300
ERROR_LOG_THROTTLE_KEY = "jarz_pos:lead_photos:error_logged"

REASON_NO_PLACE_ID = "no_place_id"
REASON_NO_API_KEY = "no_api_key"
REASON_GOOGLE_ERROR = "google_error"

SETTINGS_DOCTYPE = "Jarz POS Settings"
API_KEY_FIELD = "google_places_api_key"


class GooglePlacesError(Exception):
	"""A Google call failed. The message is already redacted."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def clamp_limit(limit: Any) -> int:
	"""``limit`` as an int in [1, 4]; anything unparsable is the default (2)."""
	try:
		value = int(limit)
	except (TypeError, ValueError):
		return DEFAULT_LIMIT
	return max(MIN_LIMIT, min(MAX_LIMIT, value))


def _result(photos: list[dict[str, Any]] | None = None, reason: str | None = None) -> dict[str, Any]:
	return {"photos": list(photos or []), "reason": reason}


def get_api_key() -> str:
	"""The configured Places key, or "" when none is set. Never raises."""
	try:
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		return str(doc.get_password(API_KEY_FIELD, raise_exception=False) or "").strip()
	except Exception:
		return ""


def _redact(text: Any, api_key: str) -> str:
	"""``text`` as a string with every occurrence of the key masked."""
	text = str(text or "")
	if api_key:
		text = text.replace(api_key, "***")
		# requests percent-encodes the query string; cover that spelling too.
		encoded = quote(api_key, safe="")
		if encoded != api_key:
			text = text.replace(encoded, "***")
	return text


def _log_error(message: str) -> None:
	"""Write one throttled Error Log row. Can never raise.

	``frappe.log_error`` itself can raise (a broken DB connection, a failing
	insert), and a logging failure must never turn "no photos" into a 500.
	"""
	try:
		cache = frappe.cache()
		if cache.get_value(ERROR_LOG_THROTTLE_KEY):
			return
		cache.set_value(ERROR_LOG_THROTTLE_KEY, "1", expires_in_sec=ERROR_LOG_THROTTLE_SEC)
	except Exception:
		pass
	try:
		frappe.log_error(
			title="leads.get_lead_photos: Google Places request failed",
			message=str(message or "")[:2000],
		)
	except Exception:
		pass


# ---------------------------------------------------------------------------
# Cache (Redis only -- photo URIs must never reach the database)
# ---------------------------------------------------------------------------
def _cache_key(place_id: str) -> str:
	return CACHE_PREFIX + place_id


def _cache_get(place_id: str) -> dict[str, Any] | None:
	try:
		raw = frappe.cache().get_value(_cache_key(place_id), use_local_cache=False)
		if isinstance(raw, bytes):
			raw = raw.decode("utf-8")
		value = json.loads(raw) if isinstance(raw, str) else raw
	except Exception:
		return None
	if not isinstance(value, dict) or not isinstance(value.get("photos"), list):
		return None
	return value


def _cache_set(place_id: str, fetched_limit: int, available: int, photos: list[dict[str, Any]]) -> None:
	try:
		frappe.cache().set_value(
			_cache_key(place_id),
			json.dumps({"limit": fetched_limit, "available": available, "photos": photos}),
			expires_in_sec=CACHE_TTL_SEC,
		)
	except Exception:
		pass


def _serve_from_cache(cached: dict[str, Any] | None, limit: int) -> list[dict[str, Any]] | None:
	"""The cached photos when they answer a request for ``limit``, else None.

	One cache entry per place: a later request for fewer photos is a slice of
	it, and a request for more is only a miss when Google actually had more
	photos than the earlier fetch took.
	"""
	if not cached:
		return None
	try:
		fetched = int(cached.get("limit") or 0)
		available = int(cached.get("available") or 0)
	except (TypeError, ValueError):
		return None
	if fetched >= limit or available <= fetched:
		return list(cached["photos"])[:limit]
	return None


# ---------------------------------------------------------------------------
# Google calls
# ---------------------------------------------------------------------------
def _get_json(
	url: str,
	*,
	api_key: str,
	headers: dict[str, str] | None = None,
	params: dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""GET ``url`` and return its JSON object, or raise :class:`GooglePlacesError`."""
	try:
		response = requests.get(url, headers=headers or {}, params=params or {}, timeout=TIMEOUT_SEC)
	except Exception as exc:
		raise GooglePlacesError(_redact(f"{type(exc).__name__}: {exc}", api_key)) from None
	status = getattr(response, "status_code", None)
	if status != 200:
		body = ""
		try:
			body = (response.text or "")[:500]
		except Exception:
			body = ""
		raise GooglePlacesError(_redact(f"HTTP {status}: {body}", api_key))
	try:
		data = response.json()
	except Exception:
		raise GooglePlacesError("Google answered with a body that is not JSON.") from None
	if not isinstance(data, dict):
		raise GooglePlacesError("Google answered with JSON that is not an object.")
	return data


def _fetch_place_photos(place_id: str, api_key: str) -> list[dict[str, Any]]:
	"""The place's ``photos`` array (free field mask). Raises on failure."""
	data = _get_json(
		f"{PLACES_BASE_URL}/places/{quote(place_id, safe='')}",
		api_key=api_key,
		headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": "photos"},
	)
	photos = data.get("photos") or []
	return [p for p in photos if isinstance(p, dict) and str(p.get("name") or "").strip()]


def _fetch_photo_uri(photo_name: str, api_key: str) -> str:
	"""A short-lived, key-free URI for one photo. Raises on failure."""
	# The key goes in a header, never the query string: Sentry's HTTP breadcrumbs
	# record outgoing URLs (query included), which would carry a ?key= along.
	data = _get_json(
		f"{PLACES_BASE_URL}/{quote(photo_name.strip(), safe='/')}/media",
		api_key=api_key,
		headers={"X-Goog-Api-Key": api_key},
		params={"maxWidthPx": MAX_WIDTH_PX, "skipHttpRedirect": "true"},
	)
	uri = str(data.get("photoUri") or "").strip()
	if not uri.startswith("https://"):
		raise GooglePlacesError("Google answered without a usable photoUri.")
	return uri


def _int_or_none(value: Any) -> int | None:
	try:
		number = int(value)
	except (TypeError, ValueError):
		return None
	return number if number > 0 else None


def _served_size(photo: dict[str, Any]) -> tuple[int | None, int | None]:
	"""Width/height of the image Google serves at ``maxWidthPx``.

	``widthPx``/``heightPx`` describe the original upload; Google scales it down
	to ``MAX_WIDTH_PX`` keeping the aspect ratio, so report that size.
	"""
	width = _int_or_none(photo.get("widthPx"))
	height = _int_or_none(photo.get("heightPx"))
	if width and height and width > MAX_WIDTH_PX:
		height = max(1, round(height * MAX_WIDTH_PX / width))
		width = MAX_WIDTH_PX
	return width, height


def _credit(photo: dict[str, Any]) -> str:
	"""Google's required attribution: the authors' display names."""
	names = []
	for author in photo.get("authorAttributions") or []:
		if isinstance(author, dict):
			name = str(author.get("displayName") or "").strip()
			if name:
				names.append(name)
	return ", ".join(names)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def photos_for_place(place_id: Any, limit: Any = DEFAULT_LIMIT) -> dict[str, Any]:
	"""``{"photos": [{url, width, height, credit}], "reason": ...}`` for a place.

	``reason`` is None on success (including a place Google has no photos of),
	else ``no_place_id`` / ``no_api_key`` / ``google_error``. Never raises.
	"""
	place_id = str(place_id or "").strip()
	if not place_id:
		return _result(reason=REASON_NO_PLACE_ID)

	api_key = get_api_key()
	if not api_key:
		return _result(reason=REASON_NO_API_KEY)

	limit = clamp_limit(limit)

	cached = _serve_from_cache(_cache_get(place_id), limit)
	if cached is not None:
		return _result(cached)

	try:
		place_photos = _fetch_place_photos(place_id, api_key)
		photos = []
		failures = []
		for photo in place_photos[:limit]:
			try:
				url = _fetch_photo_uri(str(photo.get("name")), api_key)
			except GooglePlacesError as exc:
				failures.append(str(exc))
				continue
			width, height = _served_size(photo)
			photos.append({"url": url, "width": width, "height": height, "credit": _credit(photo)})
		if failures and not photos:
			raise GooglePlacesError(failures[0])
	except GooglePlacesError as exc:
		_log_error(f"place_id={place_id}: {exc}")
		return _result(reason=REASON_GOOGLE_ERROR)
	except Exception as exc:
		_log_error(_redact(f"place_id={place_id}: {type(exc).__name__}: {exc}", api_key))
		return _result(reason=REASON_GOOGLE_ERROR)

	# A partial answer (one of two media calls failed) is still served, but not
	# cached, so the next open retries the photo that failed.
	if not failures:
		_cache_set(place_id, limit, len(place_photos), photos)
	return _result(photos)
