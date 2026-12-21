"""Mobile release floor: what build the app must be on, and the gate that enforces it.

The POS app ships as an APK from ``/pos/download/`` and Firebase App
Distribution, never Play Store, so there is no store-managed "update required"
flow to lean on. This module is that flow: :func:`get_app_requirement` tells a
client whether its build is still allowed to run, and :func:`before_request`
refuses API traffic from builds that are not, so a client that skips the check
still cannot write.

The floor lives in Jarz POS Settings as ``mobile_minimum_android_build``. It is
an Int on a Single, so an unset value reads back as 0 - which is exactly the
disabled state. A site that has never touched the setting is ungated, and no
patch or migration can accidentally lock a device out.

Build numbers are the revision count CI stamps into every APK
(``tool/release_metadata.dart``), so they increase monotonically and compare as
plain integers.

**Raising the floor is unforgiving.** Only ever raise it to a build that already
contains the update gate; devices older than that have no code to render the
blocking screen, so they would see nothing but failing requests.

**The floor follows the published APK.** Every ``full_apk`` release ends with
``publish_apk.ps1`` calling :func:`publish_android_release` (over ``bench
execute``, never HTTP), which raises the floor to the build it just put on
``/pos/download/``. So installing the newest APK is the only way to keep using
the app, while a Shorebird patch - which never publishes an APK - leaves the
floor alone, because the patch itself is the update.
"""

from __future__ import annotations

from typing import Any, Optional

import frappe

# Only Android is distributed as a file the user installs by hand. Web is
# whatever the server just served, and iOS goes through the courier web build,
# so neither can be - or needs to be - gated on a build number.
GATED_PLATFORM = "android"

# iOS is gated by its OWN fields (minimum_ios_build / latest_ios_build /
# ios_download_url, and mobile_*_ios_* on Jarz POS Settings) and only once the
# iOS minimum is > 0. Empty / 0 = never block iOS, so this is inert until
# someone fills the values in. Nothing in the Android CI publish path
# (publish_android_release) ever reads or writes them.
IOS_PLATFORM = "ios"

DEFAULT_DOWNLOAD_PATH = "/pos/download/"

# Headers the app stamps on every request.
BUILD_HEADER = "X-Jarz-Build"
PLATFORM_HEADER = "X-Jarz-Platform"
# Staff, Studio and Courier identify themselves with these instead of
# X-Jarz-Build, which is the POS floor and would 426 them on an old backend.
APP_HEADER = "X-Jarz-App"
APP_BUILD_HEADER = "X-Jarz-App-Build"

# The POS app's floor lives on Jarz POS Settings; every other app has a row in
# this DocType, named by the app. No row = that app is ungated.
POS_APP = "pos"
APP_RELEASE_DOCTYPE = "Jarz Mobile App Release"
KNOWN_APPS = ("staff", "studio", "courier")

# Refused requests answer 426 Upgrade Required: distinct from 401 (which would
# make the app log the user out) and from 403 (which reads as a permission bug).
UPGRADE_REQUIRED_STATUS = 426


class AppUpgradeRequired(Exception):
	"""Raised to refuse a request from a build below the floor.

	Carries its own ``http_status_code`` because that attribute - not
	``frappe.local.response["http_status_code"]`` - is what decides the status
	Frappe actually sends: ``frappe.app.handle_exception`` reads
	``getattr(e, "http_status_code", 500)``. Raising a plain
	``frappe.ValidationError`` here would answer 417, which the client has no
	reason to read as "upgrade".

	The response dict is still populated alongside it, because
	``frappe.utils.response.report_error`` serialises ``frappe.local.response``
	into the body - that is how the download URL reaches the client.
	"""

	http_status_code = UPGRADE_REQUIRED_STATUS


# The first build that shipped the update gate. A floor below this is never
# meaningful, and a floor above it applied to a device below it is a lockout
# with no screen to explain itself, so :func:`publish_android_release` refuses
# to set anything lower.
FIRST_GATED_BUILD = 431

# Endpoints a blocked client must still reach, or it cannot show the user what
# is wrong or get them to the fix.
_GATE_EXEMPT_METHODS = {
	"jarz_pos.api.app_release.get_app_requirement",
	"jarz_pos.api.health.ping",
	"logout",
	"frappe.auth.get_logged_user",
}


def _as_build_number(value: Any) -> int | None:
	"""Coerce a build number to a positive int, or None if it is not one.

	Everything arriving here is untrusted: a header, a form field, or a Single
	value that may be None. ``int("12.0")`` and ``int(None)`` both raise, so
	both are funnelled into None rather than allowed to surface as a 500.
	"""
	if value is None:
		return None
	try:
		number = int(str(value).strip())
	except (TypeError, ValueError):
		return None
	return number if number > 0 else None


def _settings_int(fieldname: str) -> int:
	"""Read an Int off the settings Single, treating anything unusable as 0.

	0 is the disabled sentinel for both build fields, so failing to 0 fails
	open. That is deliberate: a settings read that breaks must never brick
	every device in the field.
	"""
	try:
		raw = frappe.db.get_single_value("Jarz POS Settings", fieldname)
	except Exception:
		return 0
	return _as_build_number(raw) or 0


def _settings_str(fieldname: str) -> str:
	try:
		return (frappe.db.get_single_value("Jarz POS Settings", fieldname) or "").strip()
	except Exception:
		return ""


def _download_url() -> str:
	"""Where the update button sends the user.

	Falls back to ``<site>/pos/download/`` - the page publish_apk.ps1 keeps
	pointed at the newest APK - so the gate works on a site that never filled
	the setting in.
	"""
	configured = _settings_str("mobile_apk_download_url")
	if configured:
		return configured
	try:
		base = (frappe.utils.get_url() or "").rstrip("/")
	except Exception:
		base = ""
	return base + DEFAULT_DOWNLOAD_PATH


def _pos_ios_values() -> dict[str, Any]:
	"""iOS floor for the POS app, from Jarz POS Settings. Fails open to 0 / ''."""
	return {
		"minimum": _settings_int("mobile_minimum_ios_build"),
		"latest": _settings_int("mobile_latest_ios_build"),
		"url": _settings_str("mobile_ios_download_url"),
	}


def _app_ios_values(app: str) -> dict[str, Any]:
	"""iOS floor for Staff / Studio / Courier, from their release row.

	Read in its own query, apart from :func:`_app_row`, so a site that has not
	migrated the new columns yet still gates Android exactly as before: the
	failed read here only costs the (empty) iOS values.
	"""
	empty = {"minimum": 0, "latest": 0, "url": ""}
	if app not in KNOWN_APPS:
		return empty
	try:
		row = frappe.db.get_value(
			APP_RELEASE_DOCTYPE,
			app,
			["minimum_ios_build", "latest_ios_build", "ios_download_url"],
			as_dict=True,
		)
	except Exception:
		return empty
	row = row or {}
	return {
		"minimum": _as_build_number(row.get("minimum_ios_build")) or 0,
		"latest": _as_build_number(row.get("latest_ios_build")) or 0,
		"url": str(row.get("ios_download_url") or "").strip(),
	}


def _normalize_platform(platform: Any) -> str:
	return str(platform or "").strip().lower()


def _normalize_app(app: Any) -> str:
	return str(app or "").strip().lower()


def _app_row(app: str) -> dict[str, Any] | None:
	"""The release row for a non-POS app, or None when absent or unreadable.

	None means ungated: a missing row, a DocType that is not migrated yet and a
	failed read all fail open.
	"""
	if app not in KNOWN_APPS:
		return None
	try:
		row = frappe.db.get_value(
			APP_RELEASE_DOCTYPE,
			app,
			[
				"minimum_android_build",
				"latest_android_build",
				"first_gated_build",
				"apk_download_url",
				"force_update_message",
			],
			as_dict=True,
		)
	except Exception:
		return None
	return row or None


def _app_download_url(app: str, row: dict[str, Any] | None) -> str:
	configured = str((row or {}).get("apk_download_url") or "").strip()
	if configured:
		return configured
	try:
		base = (frappe.utils.get_url() or "").rstrip("/")
	except Exception:
		base = ""
	return f"{base}/{app}/download/"


def _ios_requirement(
	app: str, current_build: int | None, ios: dict[str, Any], message: str
) -> dict[str, Any]:
	"""Same response shape as Android, driven by the iOS values.

	``gated`` is only true once an iOS floor or latest build has been set; until
	then an iOS client sees the ungated answer. ``download_url`` carries the App
	Store / TestFlight link (empty when none is configured - there is no
	sensible iOS default page, and the Android APK page would be wrong).
	"""
	minimum_build = ios["minimum"]
	latest_build = ios["latest"]
	gated = bool(minimum_build or latest_build)
	update_required = bool(minimum_build and current_build and current_build < minimum_build)
	update_available = bool(latest_build and current_build and current_build < latest_build)
	return {
		"ok": True,
		"app": app,
		"platform": IOS_PLATFORM,
		"gated": gated,
		"current_build": current_build,
		"minimum_build": minimum_build,
		"latest_build": latest_build,
		"update_required": update_required,
		"update_available": update_available,
		"download_url": ios["url"],
		"message": message,
	}


def _resolve_app_requirement(app: str, platform: Any, build_number: Any) -> dict[str, Any]:
	normalized_platform = _normalize_platform(platform)
	current_build = _as_build_number(build_number)
	row = _app_row(app)

	if normalized_platform == IOS_PLATFORM and app in KNOWN_APPS:
		ios = _app_ios_values(app)
		return _ios_requirement(
			app, current_build, ios, str((row or {}).get("force_update_message") or "").strip()
		)

	minimum_build = _as_build_number((row or {}).get("minimum_android_build")) or 0
	latest_build = _as_build_number((row or {}).get("latest_android_build")) or 0
	gated = normalized_platform == GATED_PLATFORM and app in KNOWN_APPS

	update_required = bool(gated and minimum_build and current_build and current_build < minimum_build)
	update_available = bool(gated and latest_build and current_build and current_build < latest_build)

	return {
		"ok": True,
		"app": app,
		"platform": normalized_platform,
		"gated": gated,
		"current_build": current_build,
		"minimum_build": minimum_build,
		"latest_build": latest_build,
		"update_required": update_required,
		"update_available": update_available,
		"download_url": _app_download_url(app, row),
		"message": str((row or {}).get("force_update_message") or "").strip(),
	}


def resolve_requirement(platform: Any, build_number: Any, app: Any = None) -> dict[str, Any]:
	"""Pure decision function: given a client's platform and build, what now?

	Split out from the endpoint so both the whitelisted method and the request
	gate answer from one place, and so the decision is testable without a
	request context.
	"""
	normalized_app = _normalize_app(app)
	if normalized_app and normalized_app != POS_APP:
		return _resolve_app_requirement(normalized_app, platform, build_number)

	normalized_platform = _normalize_platform(platform)
	current_build = _as_build_number(build_number)

	if normalized_platform == IOS_PLATFORM:
		return _ios_requirement(
			POS_APP, current_build, _pos_ios_values(), _settings_str("mobile_force_update_message")
		)

	minimum_build = _settings_int("mobile_minimum_android_build")
	latest_build = _settings_int("mobile_latest_android_build")

	gated = normalized_platform == GATED_PLATFORM

	# A client that does not report its build cannot be judged. Left as
	# update_required=False on purpose: builds predating this feature send no
	# build number, and blocking them would strand the very devices that have
	# no code to render the prompt.
	update_required = bool(gated and minimum_build and current_build and current_build < minimum_build)
	update_available = bool(gated and latest_build and current_build and current_build < latest_build)

	return {
		"ok": True,
		"app": POS_APP,
		"platform": normalized_platform,
		"gated": gated,
		"current_build": current_build,
		"minimum_build": minimum_build,
		"latest_build": latest_build,
		"update_required": update_required,
		"update_available": update_available,
		"download_url": _download_url(),
		"message": _settings_str("mobile_force_update_message"),
	}


# nosemgrep: guest-whitelisted-method -- public by design: pre-login version-floor check, read-only, no caller-specific data
@frappe.whitelist(allow_guest=True)
def get_app_requirement(
	platform: str | None = None,
	build_number: str | None = None,
	app: str | None = None,
) -> dict[str, Any]:
	"""Tell the caller whether its build may still run.

	``app`` is empty or ``pos`` for the POS app (floor on Jarz POS Settings);
	``staff`` / ``studio`` / ``courier`` read their Jarz Mobile App Release row.
	An unknown app or a missing row answers ungated.

	``allow_guest`` because the check runs before login: a stale build must be
	stopped at the splash screen, not after it has authenticated and started
	writing. Nothing returned is site-specific enough to be worth protecting -
	it is a version floor and a public download URL.
	"""
	try:
		return resolve_requirement(platform, build_number, app)
	except Exception:
		# Fail open, loudly. A broken version check must never be the reason
		# the POS will not open.
		frappe.log_error(frappe.get_traceback(), "get_app_requirement failed")
		return {
			"ok": False,
			"app": _normalize_app(app) or POS_APP,
			"platform": _normalize_platform(platform),
			"gated": False,
			"current_build": _as_build_number(build_number),
			"minimum_build": 0,
			"latest_build": 0,
			"update_required": False,
			"update_available": False,
			"download_url": "",
			"message": "",
		}


def _requested_method() -> str:
	"""The dotted method path of the current request, or '' if there is none."""
	try:
		form_dict = getattr(frappe.local, "form_dict", None) or {}
		method = form_dict.get("cmd") or ""
		if method:
			return str(method)
		path = str(getattr(frappe.local.request, "path", "") or "")
		marker = "/api/method/"
		if marker in path:
			return path.split(marker, 1)[1].strip("/")
		return ""
	except Exception:
		return ""


def _refuse_stale_build(
	build_number: int,
	minimum_build: int,
	app: str | None = None,
	row: dict[str, Any] | None = None,
	download_url_override: str | None = None,
) -> None:
	"""Answer 426 with everything the client needs to self-heal.

	Called outside the guarding try/except in :func:`before_request` so the
	refusal itself is never mistaken for a bug and swallowed.
	"""
	if app:
		message = (
			str((row or {}).get("force_update_message") or "").strip()
			or f"This app version ({build_number}) is out of date. Install build {minimum_build} or newer to continue."
		)
		download_url = _app_download_url(app, row)
		frappe.local.response["app"] = app
	else:
		message = (
			_settings_str("mobile_force_update_message")
			or f"This app version ({build_number}) is out of date. Install build {minimum_build} or newer to continue."
		)
		download_url = _download_url()
	if download_url_override is not None:
		# iOS: the App Store / TestFlight link (may be empty), never the APK page.
		download_url = download_url_override
	frappe.local.response["http_status_code"] = UPGRADE_REQUIRED_STATUS
	frappe.local.response["update_required"] = True
	frappe.local.response["minimum_build"] = minimum_build
	frappe.local.response["current_build"] = build_number
	frappe.local.response["download_url"] = download_url
	frappe.local.response["message"] = message
	raise AppUpgradeRequired(message)


def before_request() -> None:
	"""Refuse API traffic from a build below the floor.

	The in-app screen is the primary gate; this is the backstop for a client
	that never ran the check - killed mid-launch, resumed from a stale isolate,
	or offline when it started. Without it, "force update" is only a request.

	The decision is wrapped whole in a try/except that swallows everything:
	this runs ahead of *every* request on the site, including Desk, Woo
	webhooks and the deploy verifier, and a bug here would take the site down
	rather than merely fail to block an old phone.
	"""
	app = None
	app_row = None
	url_override: str | None = None
	try:
		request = getattr(frappe.local, "request", None)
		if request is None:
			return

		headers = getattr(request, "headers", None)
		if headers is None:
			return

		declared_app = _normalize_app(headers.get(APP_HEADER))
		request_platform = _normalize_platform(headers.get(PLATFORM_HEADER))
		if declared_app and declared_app != POS_APP:
			# Staff / Studio / Courier: judged against their own row only, never
			# against the POS floor.
			if declared_app not in KNOWN_APPS:
				return
			build_number = _as_build_number(headers.get(APP_BUILD_HEADER))
			if build_number is None:
				return
			if request_platform == IOS_PLATFORM:
				ios = _app_ios_values(declared_app)
				minimum_build = ios["minimum"]
				if not minimum_build or build_number >= minimum_build:
					return
				app_row = _app_row(declared_app)
				url_override = ios["url"]
			elif request_platform != GATED_PLATFORM:
				return
			else:
				app_row = _app_row(declared_app)
				minimum_build = _as_build_number((app_row or {}).get("minimum_android_build")) or 0
				if not minimum_build or build_number >= minimum_build:
					return
			if _requested_method() in _GATE_EXEMPT_METHODS:
				return
			app = declared_app
		else:
			build_number = _as_build_number(headers.get(BUILD_HEADER))
			if build_number is None:
				# No header: not our app, or a build old enough to predate it.
				# Either way there is nothing to compare and nobody to tell.
				return

			if request_platform == IOS_PLATFORM:
				ios = _pos_ios_values()
				minimum_build = ios["minimum"]
				if not minimum_build or build_number >= minimum_build:
					return
				url_override = ios["url"]
			elif request_platform != GATED_PLATFORM:
				return
			else:
				minimum_build = _settings_int("mobile_minimum_android_build")
				if not minimum_build or build_number >= minimum_build:
					return

			if _requested_method() in _GATE_EXEMPT_METHODS:
				return
	except Exception:
		# Any failure deciding => let the request through.
		return

	_refuse_stale_build(build_number, minimum_build, app, app_row, url_override)


class ReleasePublishRefused(Exception):
	"""A floor change that must not happen. Never raised from a request path."""


def _as_flag(value: Any) -> bool:
	"""``bench execute --kwargs`` hands over Python literals, but a caller may
	still spell a flag as ``"1"`` / ``"true"``; accept the obvious forms."""
	if isinstance(value, str):
		return value.strip().lower() in {"1", "true", "yes", "y"}
	return bool(value)


def _publish_app_release(
	app: str,
	build_number: Any,
	download_url: str | None,
	allow_lower: Any,
	commit: Any,
) -> dict[str, Any]:
	"""``publish_android_release`` for Staff / Studio / Courier.

	Upserts the app's Jarz Mobile App Release row. The first publish records
	``first_gated_build`` (the first build that carries the update gate); a
	floor below it is always refused, even with ``allow_lower``, because older
	builds have no screen to explain a 426. Lowering otherwise needs
	``allow_lower``. Writes bypass permissions and never touch Jarz POS Settings.
	"""
	if app not in KNOWN_APPS:
		raise ReleasePublishRefused(f"Unknown app {app!r}; expected one of {', '.join(KNOWN_APPS)}")

	target = _as_build_number(build_number)
	if target is None:
		raise ReleasePublishRefused(f"build_number must be a positive integer, got {build_number!r}")

	row = _app_row(app)
	exists = row is not None
	previous_minimum = _as_build_number((row or {}).get("minimum_android_build")) or 0
	previous_latest = _as_build_number((row or {}).get("latest_android_build")) or 0
	first_gated = _as_build_number((row or {}).get("first_gated_build")) or 0

	if first_gated and target < first_gated:
		raise ReleasePublishRefused(
			f"Refusing floor {target} for {app}: builds before {first_gated} have no update "
			"gate, so a floor there would lock devices out with no screen to explain it."
		)
	if target < previous_minimum and not _as_flag(allow_lower):
		raise ReleasePublishRefused(
			f"Refusing to lower the {app} floor from {previous_minimum} to {target}. "
			"Pass allow_lower=True if this rollback is deliberate."
		)

	if not first_gated:
		first_gated = target

	url = (download_url or "").strip()
	values: dict[str, Any] = {
		"minimum_android_build": target,
		"latest_android_build": target,
		"first_gated_build": first_gated,
	}
	if url:
		values["apk_download_url"] = url

	if exists:
		frappe.db.set_value(APP_RELEASE_DOCTYPE, app, values)
	else:
		frappe.get_doc({"doctype": APP_RELEASE_DOCTYPE, "app": app, **values}).insert(
			ignore_permissions=True
		)

	if _as_flag(commit):
		frappe.db.commit()

	return {
		"ok": True,
		"app": app,
		"minimum_build": target,
		"latest_build": target,
		"previous_minimum_build": previous_minimum,
		"previous_latest_build": previous_latest,
		"first_gated_build": first_gated,
		"download_url": url or str((row or {}).get("apk_download_url") or "").strip() or _app_download_url(app, None),
		"changed": target != previous_minimum or target != previous_latest,
	}


def publish_android_release(
	build_number: Any,
	download_url: str | None = None,
	allow_lower: Any = False,
	commit: Any = True,
	app: Any = POS_APP,
) -> dict[str, Any]:
	"""Make ``build_number`` the build every Android device must be on.

	``app`` selects whose floor moves: ``pos`` (default, Jarz POS Settings) or
	``staff`` / ``studio`` / ``courier`` (their Jarz Mobile App Release row, see
	:func:`_publish_app_release`).

	Called by ``publish_apk.ps1`` after the APK is verified live on
	``/pos/download/`` - never before, because the moment the floor moves every
	older device is sent to that page. Sets both ``mobile_minimum_android_build``
	(the hard gate) and ``mobile_latest_android_build`` (the nudge) to the same
	number: once the floor follows the release, "available" and "required" are
	the same thing.

	Deliberately **not** whitelisted. It is reached through
	``bench execute jarz_pos.api.app_release.publish_android_release``, i.e.
	only by something that already holds a shell on the server. Exposing a
	floor-raising verb over HTTP would turn one leaked token into a way to lock
	every till out at once.

	Refuses, rather than clamps, anything that would strand devices:

	* a build below :data:`FIRST_GATED_BUILD`, which no device could act on;
	* lowering the floor, unless ``allow_lower`` is passed on purpose (the
	  escape hatch for a floor raised by mistake - the app re-checks and
	  unblocks itself, no reinstall needed).

	Re-publishing the current build is a no-op that still reports success, so
	a page re-render does not need a special case.

	Writes with ``frappe.db.set_single_value`` on purpose: a full ``save()`` of
	Jarz POS Settings validates every Link on the Single, and one stale Link
	elsewhere on it would turn a routine release into a failed one.
	"""
	normalized_app = _normalize_app(app) or POS_APP
	if normalized_app != POS_APP:
		return _publish_app_release(normalized_app, build_number, download_url, allow_lower, commit)

	target = _as_build_number(build_number)
	if target is None:
		raise ReleasePublishRefused(f"build_number must be a positive integer, got {build_number!r}")
	if target < FIRST_GATED_BUILD:
		raise ReleasePublishRefused(
			f"Refusing floor {target}: builds before {FIRST_GATED_BUILD} have no update "
			"gate, so a floor there would lock devices out with no screen to explain it."
		)

	previous_minimum = _settings_int("mobile_minimum_android_build")
	previous_latest = _settings_int("mobile_latest_android_build")

	if target < previous_minimum and not _as_flag(allow_lower):
		raise ReleasePublishRefused(
			f"Refusing to lower the floor from {previous_minimum} to {target}. "
			"Pass allow_lower=True if this rollback is deliberate."
		)

	frappe.db.set_single_value("Jarz POS Settings", "mobile_minimum_android_build", target)
	frappe.db.set_single_value("Jarz POS Settings", "mobile_latest_android_build", target)

	url = (download_url or "").strip()
	if url:
		frappe.db.set_single_value("Jarz POS Settings", "mobile_apk_download_url", url)

	if _as_flag(commit):
		frappe.db.commit()

	return {
		"ok": True,
		"app": POS_APP,
		"minimum_build": target,
		"latest_build": target,
		"previous_minimum_build": previous_minimum,
		"previous_latest_build": previous_latest,
		"download_url": url or _download_url(),
		"changed": target != previous_minimum or target != previous_latest,
	}


# ---------------------------------------------------------------------------
# Shorebird update channel
#
# Managers get every OTA patch at once ("fast" = Shorebird track "beta");
# everyone else gets patches when they are promoted to staff ("normal" =
# track "stable"). Purely advisory and additive: every failure answers the
# normal channel, which is exactly what every device did before this existed.
# ---------------------------------------------------------------------------

TRACK_FAST = "beta"
TRACK_NORMAL = "stable"

CHANNEL_FAST = "fast"
CHANNEL_NORMAL = "normal"

_DEVICE_CHANNEL_OVERRIDES = {"Fast": CHANNEL_FAST, "Normal": CHANNEL_NORMAL}


def _normal_channel() -> dict[str, Any]:
	return {
		"channel": CHANNEL_NORMAL,
		"track": TRACK_NORMAL,
		"force_restart": False,
		"source": "default",
	}


def parse_fast_roles(raw: Any) -> set[str]:
	"""Split the Small Text setting into role names: one per line, blanks dropped."""
	if not raw or not isinstance(raw, str):
		return set()
	return {line.strip() for line in raw.splitlines() if line.strip()}


def resolve_update_channel(
	device_override: Any,
	user_roles: Any,
	fast_roles: Any,
	force_restart_flag: Any,
) -> dict[str, Any]:
	"""Pure decision: which Shorebird track should this device follow?

	``device_override`` is the device row's ``update_channel`` ("Fast" /
	"Normal" decide; anything else - "Auto", None, junk - defers to roles).
	``fast_roles`` is either the raw settings text or an iterable of role
	names; matching against ``user_roles`` is exact and case-sensitive.
	"""
	try:
		channel = None
		source = "default"

		override = _DEVICE_CHANNEL_OVERRIDES.get(str(device_override or "").strip())
		if override:
			channel, source = override, "device"
		else:
			wanted = parse_fast_roles(fast_roles) if isinstance(fast_roles, str) else {
				str(role).strip() for role in (fast_roles or []) if str(role or "").strip()
			}
			held = {str(role) for role in (user_roles or []) if role}
			if wanted and held & wanted:
				channel, source = CHANNEL_FAST, "role"

		if channel is None:
			return _normal_channel()

		fast = channel == CHANNEL_FAST
		return {
			"channel": channel,
			"track": TRACK_FAST if fast else TRACK_NORMAL,
			"force_restart": bool(fast and _as_flag(force_restart_flag)),
			"source": source,
		}
	except Exception:
		return _normal_channel()


def _device_override_for_token(token: Any, user: str) -> str | None:
	"""The update_channel of this user's device row for ``token``, if any.

	A row registered to a different user is ignored: the token is re-registered
	to whoever signs in next, so its override is not yet theirs to inherit.
	"""
	token = str(token or "").strip()
	if not token:
		return None
	rows = frappe.get_all(
		"Jarz Mobile Device",
		filters={"token": token},
		fields=["name", "user", "update_channel"],
		order_by="enabled desc, modified desc",
	)
	for row in rows or []:
		if row.get("user") != user:
			continue
		value = row.get("update_channel")
		if value in _DEVICE_CHANNEL_OVERRIDES:
			return value
	return None


def _safe_log_error(title: str) -> None:
	try:
		frappe.log_error(frappe.get_traceback(), title)
	except Exception:
		pass


@frappe.whitelist()
def get_update_channel(token: str | None = None) -> dict[str, Any]:
	"""Tell the signed-in app which Shorebird track to check for patches.

	Returns ``{"channel": "fast"|"normal", "track": "beta"|"stable",
	"force_restart": bool, "source": "device"|"role"|"default"}``.
	Never raises: any failure answers normal/stable/default.
	"""
	try:
		user = getattr(getattr(frappe, "session", None), "user", None) or "Guest"
		if user == "Guest":
			return _normal_channel()

		override = None
		try:
			override = _device_override_for_token(token, user)
		except Exception:
			# e.g. the column is not migrated yet - fall through to roles.
			_safe_log_error("get_update_channel: device lookup failed")
			override = None

		try:
			raw_roles = frappe.db.get_single_value("Jarz POS Settings", "mobile_fast_update_roles")
		except Exception:
			raw_roles = None
		try:
			force_flag = frappe.db.get_single_value("Jarz POS Settings", "mobile_fast_force_restart")
		except Exception:
			force_flag = 0

		user_roles: list[str] = []
		if override is None and parse_fast_roles(raw_roles):
			user_roles = list(frappe.get_roles(user) or [])

		return resolve_update_channel(override, user_roles, raw_roles or "", force_flag)
	except Exception:
		_safe_log_error("get_update_channel failed")
		return _normal_channel()
