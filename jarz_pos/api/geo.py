"""Whitelisted endpoints for the Address door-pin database.

Thin transport only: every rule — the confidence ladder, the manual-override
gate, the never-write-``address_line2`` guard — lives in
``jarz_pos.services.geo_resolution`` so the staging harness can exercise it
directly without going through HTTP.

Follows the ``api/returns.py`` shape exactly, including the feature trio:

* **preview** — parse a link and report what it yields. Read-only, no address
  needed, so the POS "paste a Maps link" field can validate as the user types.
* **execute** — write the pin, subject to the ladder.
* **dry-run** — resolve the link *and* run the ladder decision against a real
  address, writing nothing. This is what lets a staging harness sweep a
  production clone and prove the parser copes with the real link corpus before
  a single row is touched.

``frappe.has_permission("Address", ...)`` rather than a role list: an Address is
already permission-controlled and the geo fields are just more columns on it.
Escalating to a role check for the one privileged case (``manual_override``)
happens in the service, where the rule belongs.
"""

from __future__ import annotations

from typing import Any, Optional

import frappe
from frappe import _

from jarz_pos.services import geo_resolution as _geo_service
from jarz_pos.utils import geo as _geo


def _ensure_geo_read_permission() -> None:
	"""Read gate. First statement of every read endpoint."""
	frappe.has_permission("Address", ptype="read", throw=True)


def _ensure_geo_write_permission() -> None:
	"""Write gate. First statement of every write endpoint."""
	frappe.has_permission("Address", ptype="write", throw=True)


@frappe.whitelist(allow_guest=False)
def preview_maps_link(
	link: str | None = None,
	url: str | None = None,
	request_id: str | None = None,
) -> dict[str, Any]:
	"""Parse *link* and report the coordinates it yields. Reads no document.

	The parameter is ``link`` — frozen in COURIER_CONTRACTS §10a and the name the
	Flutter client sends. ``url`` is kept as an accepted alias so an older or
	server-side caller does not break, but ``link`` is the contract.

	This signature is load-bearing in a way that is easy to miss: Frappe binds
	form keys to parameter *names* and silently discards anything the signature
	does not declare. A mismatch here is not a soft failure — the argument
	vanishes and the endpoint raises ``TypeError`` on a missing positional, so
	the feature simply never works.

	Still does no network I/O **in the request**. A short link (which is what the
	Android share sheet produces, so it is the common case rather than the edge
	one) comes back ``pending`` with a ``request_id``: the redirect chain is
	followed in a background job and the client polls this same endpoint with
	``request_id`` until the ticket carries a result. Blocking on the chain here
	would let any caller pin a gunicorn worker for the length of the timeout.
	"""
	_ensure_geo_read_permission()
	try:
		return _geo_service.preview_link(
			link or url,
			request_id=request_id,
			user=frappe.session.user,
		)
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "preview_maps_link failed")
		return {"success": False, "error": str(exc)}


@frappe.whitelist(allow_guest=False)
def get_address_pin(address: str) -> dict[str, Any]:
	"""Everything the pin editor needs about one Address. Read-only."""
	_ensure_geo_read_permission()
	try:
		name = str(address or "").strip()
		if not name:
			return {"success": False, "error": _("address is required")}
		frappe.has_permission("Address", ptype="read", doc=name, throw=True)

		current = _geo_service.get_address_geo(name)
		if not current:
			return {"success": False, "error": _("Address {0} not found").format(name)}

		line2 = frappe.db.get_value("Address", name, "address_line2") or ""
		pasted = ""
		if frappe.get_meta("Address").has_field("custom_location_link"):
			pasted = frappe.db.get_value("Address", name, "custom_location_link") or ""
		return {
			"success": True,
			"address": name,
			"latitude": current.get("custom_latitude"),
			"longitude": current.get("custom_longitude"),
			"source": current.get("custom_geo_source") or "",
			"confidence": current.get("custom_geo_confidence") or 0,
			"accuracy_m": current.get("custom_geo_accuracy_m"),
			"verified_on": current.get("custom_geo_verified_on"),
			# Read-only echo: the raw link POS staff pasted, else the legacy
			# "Location: <url>" in address_line2 (nothing here rewrites that).
			"stored_link": _geo.stored_location_link(pasted, line2),
			"ladder": _geo.CONFIDENCE_RANK,
		}
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "get_address_pin failed")
		return {"success": False, "error": str(exc)}


@frappe.whitelist(allow_guest=False)
def set_address_pin(
	address: str,
	link: str | None = None,
	url: str | None = None,
	latitude: Any | None = None,
	longitude: Any | None = None,
	source: str = _geo.SOURCE_POS_LINK,
	accuracy_m: Any | None = None,
	note: str | None = None,
) -> dict[str, Any]:
	"""Execute: write a pin onto *address*.

	Accepts either a Maps *link* to parse, or an explicit *latitude*/*longitude*
	pair. ``url`` is an accepted alias for ``link`` (§10a freezes ``link``).

	A write whose confidence sits below what the address already carries is
	reported as ``accepted=False`` and changes nothing — that is not an error,
	and the client should say "kept the better existing pin".

	One exception, and it is why this endpoint passes ``staff_correction=True``:
	this is the call the POS app makes when staff explicitly edit an address pin,
	and a ``pos_link`` pin written that way replaces a ``customer_pin`` (never a
	courier or manual-override pin) when the coordinates actually change. The
	stored source stays ``pos_link`` and the use is logged on the Address.
	"""
	_ensure_geo_write_permission()
	try:
		name = str(address or "").strip()
		if not name:
			return {"success": False, "error": _("address is required")}
		frappe.has_permission("Address", ptype="write", doc=name, throw=True)

		link = str(link or url or "").strip()
		if link:
			return _geo_service.resolve_address_from_link(
				name, link, source=source, accuracy_m=accuracy_m, staff_correction=True
			)

		if latitude in (None, "") or longitude in (None, ""):
			return {
				"success": False,
				"error": _("Supply either a maps link or a latitude/longitude pair"),
			}

		return _geo_service.set_address_pin(
			name,
			latitude=latitude,
			longitude=longitude,
			source=source,
			accuracy_m=accuracy_m,
			note=note,
			staff_correction=True,
		)
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "set_address_pin failed")
		return {"success": False, "error": str(exc)}


@frappe.whitelist(allow_guest=False)
def dry_run_address_pin(
	address: str,
	link: str | None = None,
	url: str | None = None,
	latitude: Any | None = None,
	longitude: Any | None = None,
	source: str = _geo.SOURCE_POS_LINK,
	accuracy_m: Any | None = None,
) -> dict[str, Any]:
	"""Resolve the link and run the full ladder decision. Writes nothing.

	Exposed so a staging harness can sweep every production-cloned Address, prove
	the parser handles the real link corpus and show exactly which pins the
	ladder would accept — before anything is written anywhere.
	"""
	_ensure_geo_read_permission()
	try:
		name = str(address or "").strip()
		if not name:
			return {"success": False, "error": _("address is required")}
		frappe.has_permission("Address", ptype="read", doc=name, throw=True)

		precision = None
		swap_info: dict[str, Any] | None = None
		link = str(link or url or "").strip()
		if link:
			parsed = _geo.parse_delivery_link(link)
			if not parsed:
				return {
					"success": True,
					"accepted": False,
					"reason": (
						"short_link_needs_expansion"
						if _geo.is_short_maps_link(link)
						else "no_coordinates_in_link"
					),
					"address": name,
					"url": link,
				}
			latitude, longitude, precision = parsed
			# Mirror resolve_address_from_link exactly (swap first, then the area gate).
			swap_info = _geo_service.apply_bare_pair_swap(link, latitude, longitude)
			latitude, longitude = swap_info["latitude"], swap_info["longitude"]
			if not _geo.in_service_area(latitude, longitude):
				return {
					"success": True,
					"accepted": False,
					"reason": _geo_service.OUTSIDE_SERVICE_AREA,
					"address": name,
					"url": link,
				}
			if accuracy_m in (None, ""):
				accuracy_m = _geo.accuracy_for_precision(precision)

		if latitude in (None, "") or longitude in (None, ""):
			return {
				"success": False,
				"error": _("Supply either a maps link or a latitude/longitude pair"),
			}

		decision = _geo_service.evaluate_pin_write(
			name,
			latitude=latitude,
			longitude=longitude,
			source=source,
			accuracy_m=accuracy_m,
			staff_correction=True,
		)
		decision["precision"] = precision
		decision["dry_run"] = True
		if swap_info and swap_info.get("swapped"):
			decision.update({k: v for k, v in swap_info.items() if k not in ("latitude", "longitude")})
		return {"success": True, **decision}
	except frappe.PermissionError:
		raise
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "dry_run_address_pin failed")
		return {"success": False, "error": str(exc)}
