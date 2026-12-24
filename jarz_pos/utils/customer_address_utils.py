from __future__ import annotations

from typing import Any, Optional

import frappe

ADDRESS_PHONE_FIELDS = ("mobile_no", "phone", "phone_no", "phone_number")


def _as_bool(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return value != 0
	normalized = str(value or "").strip().lower()
	return normalized in {"1", "true", "yes", "y", "on"}


def _address_fields() -> list[str]:
	fields = [
		"name",
		"address_title",
		"address_type",
		"address_line1",
		"address_line2",
		"city",
		"state",
		"country",
		"pincode",
		"is_primary_address",
		"is_shipping_address",
		"modified",
	]
	for fieldname in ADDRESS_PHONE_FIELDS:
		if frappe.db.has_column("Address", fieldname):
			fields.append(fieldname)
	return fields


def _address_phone(address_row: dict[str, Any], fallback: str = "") -> str:
	for fieldname in ADDRESS_PHONE_FIELDS:
		value = str(address_row.get(fieldname) or "").strip()
		if value:
			return value
	return fallback


def _normalize_address_text(value: Any) -> str:
	return " ".join(str(value or "").replace(",", " ").split()).strip().lower()


def _normalize_address_row(address_row: dict[str, Any]) -> dict[str, Any]:
	record = dict(address_row)
	record["branch_name"] = str(record.get("address_title") or "").strip()
	record["is_primary_address"] = _as_bool(record.get("is_primary_address"))
	record["is_shipping_address"] = _as_bool(record.get("is_shipping_address"))
	record["full_address"] = format_address_text(record)
	record["phone"] = _address_phone(record)
	return record


def _address_signature(address_row: dict[str, Any]) -> str:
	parts = tuple(
		_normalize_address_text(address_row.get(fieldname))
		for fieldname in ("address_line1", "address_line2", "city")
	)
	if any(parts):
		return "|".join(parts)
	return f"name:{_normalize_address_text(address_row.get('name'))}"


def _is_shipping_candidate(address_row: dict[str, Any]) -> bool:
	return (
		_as_bool(address_row.get("is_shipping_address"))
		or str(address_row.get("address_type") or "").strip().lower() == "shipping"
	)


def _address_sort_key(address_row: dict[str, Any]) -> tuple[int, int, str, str]:
	return (
		1 if _is_shipping_candidate(address_row) else 0,
		1 if _as_bool(address_row.get("is_primary_address")) else 0,
		str(address_row.get("modified") or ""),
		str(address_row.get("name") or ""),
	)


def _dedupe_address_rows(
	rows: list[dict[str, Any]],
	keep_address_name: str | None = None,
) -> list[dict[str, Any]]:
	# ``keep_address_name`` wins its duplicate group, in the group's usual position.
	keep_name = str(keep_address_name or "").strip()
	deduped: list[dict[str, Any]] = []
	seen: dict[str, dict[str, Any]] = {}

	for row in sorted((_normalize_address_row(row) for row in rows), key=_address_sort_key, reverse=True):
		signature = _address_signature(row)
		existing = seen.get(signature)
		if existing is not None:
			if not str(existing.get("phone") or "").strip() and str(row.get("phone") or "").strip():
				existing["phone"] = row["phone"]
			if not existing.get("is_primary_address") and row.get("is_primary_address"):
				existing["is_primary_address"] = True
			if not existing.get("is_shipping_address") and row.get("is_shipping_address"):
				existing["is_shipping_address"] = True
			if keep_name and str(row.get("name") or "").strip() == keep_name:
				kept = dict(row)
				kept["phone"] = str(row.get("phone") or "").strip() or existing.get("phone")
				kept["is_primary_address"] = existing.get("is_primary_address")
				kept["is_shipping_address"] = existing.get("is_shipping_address")
				# In place: ``deduped`` and ``seen`` share this dict.
				existing.clear()
				existing.update(kept)
			continue

		deduped.append(row)
		seen[signature] = row

	return deduped


def format_address_text(address_row: dict[str, Any]) -> str:
	parts = []
	for fieldname in ("address_line1", "address_line2", "city"):
		value = str(address_row.get(fieldname) or "").strip()
		if value:
			parts.append(value)
	return ", ".join(parts)


def get_linked_customer_address_names(customer: str) -> list[str]:
	rows = (
		frappe.get_all(
			"Dynamic Link",
			filters={
				"link_doctype": "Customer",
				"link_name": customer,
				"parenttype": "Address",
			},
			fields=["parent"],
			limit_page_length=500,
		)
		or []
	)

	names: list[str] = []
	seen = set()
	for row in rows:
		parent_name = str(row.get("parent") or "").strip()
		if parent_name and parent_name not in seen:
			seen.add(parent_name)
			names.append(parent_name)
	return names


def get_linked_customer_addresses(customer: str) -> list[dict[str, Any]]:
	address_names = get_linked_customer_address_names(customer)
	if not address_names:
		return []

	rows = (
		frappe.get_all(
			"Address",
			filters={"name": ["in", address_names]},
			fields=_address_fields(),
			order_by="is_primary_address desc, modified desc",
			limit_page_length=max(len(address_names), 50),
		)
		or []
	)

	return [_normalize_address_row(row) for row in rows]


def get_customer_shipping_addresses(
	customer: str,
	keep_address_name: str | None = None,
) -> list[dict[str, Any]]:
	# Return a stable, deduped address book for the customer.
	# Shipping addresses stay first, but legacy linked addresses are still visible
	# so previously saved customer addresses do not disappear from the picker.
	# ``keep_address_name`` names the record that must survive its duplicate group.
	return _dedupe_address_rows(get_linked_customer_addresses(customer), keep_address_name=keep_address_name)


def _resolve_candidate_by_name_or_signature(
	customer: str,
	address_name: str | None,
	candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
	normalized_name = str(address_name or "").strip()
	if not normalized_name:
		return None

	for candidate in candidates:
		if str(candidate.get("name") or "").strip() == normalized_name:
			return candidate

	raw_row = next(
		(
			row
			for row in get_linked_customer_addresses(customer)
			if str(row.get("name") or "").strip() == normalized_name
		),
		None,
	)
	if raw_row is None:
		return None

	raw_signature = _address_signature(raw_row)
	for candidate in candidates:
		if _address_signature(candidate) == raw_signature:
			return candidate
	return None


def resolve_customer_shipping_address(
	customer: str,
	preferred_address_name: str | None = None,
) -> dict[str, Any] | None:
	candidates = get_customer_shipping_addresses(customer)
	if not candidates:
		return None

	preferred = str(preferred_address_name or "").strip()
	if preferred:
		candidate = _resolve_candidate_by_name_or_signature(customer, preferred, candidates)
		if candidate:
			return candidate

	primary_address = str(frappe.db.get_value("Customer", customer, "customer_primary_address") or "").strip()
	if primary_address:
		candidate = _resolve_candidate_by_name_or_signature(customer, primary_address, candidates)
		if candidate:
			return candidate

	return candidates[0]


def preferred_address_was_honoured(
	customer: str,
	address_name: str | None,
	resolved: dict[str, Any] | None,
) -> bool:
	"""Did ``resolve_customer_shipping_address`` honour ``address_name``?

	Callers used to check this with raw name equality
	(``resolved["name"] == address_name``) and refuse the order when it failed. But
	the resolver is DESIGNED to answer with a different name: ``_dedupe_address_rows``
	collapses every address sharing the ``address_line1|address_line2|city``
	signature onto one survivor, and ``_resolve_candidate_by_name_or_signature``
	deliberately maps a collapsed duplicate onto that survivor. Name equality
	therefore rejected the resolver's own correct answer — which is what produced
	"Selected shipping address is no longer available for this customer" on real
	checkouts, and made every amendment of such an order impossible (the amendment
	replays the stored ``shipping_address_name`` verbatim).

	So the question is equivalence, not identity:

	* blank preference          -> True (nothing was asked for, nothing to honour)
	* resolver returned nothing -> False
	* same name                 -> True
	* requested row exists for THIS customer and shares the resolved row's
	  signature -> True (the deliberate dedupe substitution)
	* anything else             -> False

	The last branch is what keeps the guard worth having: an address belonging to a
	different customer, or one that does not exist at all, has no raw row among this
	customer's linked addresses, so it can never be "honoured" by the resolver
	silently falling back to ``candidates[0]``.
	"""
	requested = str(address_name or "").strip()
	if not requested:
		return True

	if not resolved:
		return False

	resolved_name = str(resolved.get("name") or "").strip()
	if resolved_name and resolved_name == requested:
		return True

	raw_row = next(
		(
			row
			for row in get_linked_customer_addresses(customer)
			if str(row.get("name") or "").strip() == requested
		),
		None,
	)
	if raw_row is None:
		# Not one of this customer's addresses at all.
		return False

	return _address_signature(raw_row) == _address_signature(resolved)


def find_matching_customer_address(customer: str, address_text: str) -> dict[str, Any] | None:
	normalized_address = _normalize_address_text(address_text)
	if not customer or not normalized_address:
		return None

	for candidate in get_customer_shipping_addresses(customer):
		if normalized_address in {
			_normalize_address_text(candidate.get("address_line1")),
			_normalize_address_text(candidate.get("full_address")),
		}:
			return candidate
	return None


def ensure_shipping_address(address_name: str) -> Any | None:
	address_name = str(address_name or "").strip()
	if not address_name or not frappe.db.exists("Address", address_name):
		return None

	address_doc = frappe.get_doc("Address", address_name)
	changed = False
	if str(getattr(address_doc, "address_type", "") or "").strip().lower() != "shipping":
		address_doc.address_type = "Shipping"
		changed = True
	if not _as_bool(getattr(address_doc, "is_shipping_address", 0)):
		address_doc.is_shipping_address = 1
		changed = True

	if changed:
		address_doc.save(ignore_permissions=True)
	return address_doc


def set_customer_primary_shipping_address(customer: str, address_name: str) -> None:
	address_name = str(address_name or "").strip()
	if not customer or not address_name:
		return

	ensure_shipping_address(address_name)
	for linked_address in get_linked_customer_address_names(customer):
		frappe.db.set_value(
			"Address",
			linked_address,
			"is_primary_address",
			1 if linked_address == address_name else 0,
			update_modified=False,
		)

	frappe.db.set_value(
		"Customer",
		customer,
		"customer_primary_address",
		address_name,
		update_modified=False,
	)


def _supersede_old_delivery_pin(invoice_doc, address_name: str) -> None:
	"""Note the pins *invoice_doc* leaves behind as it moves to *address_name*.

	Without this the order card keeps showing the old address's pin as this
	order's location. Best-effort: a pin is never worth refusing the change.
	"""
	from jarz_pos.utils import address_pins

	old_address = str(
		getattr(invoice_doc, "shipping_address_name", None)
		or getattr(invoice_doc, "customer_address", None)
		or ""
	).strip()
	if not old_address or old_address == address_name:
		return
	try:
		if not frappe.get_meta("Sales Invoice").has_field(address_pins.SUPERSEDED_COLUMN):
			return

		def _address_pin(name: str):
			return frappe.db.get_value("Address", name, ["custom_latitude", "custom_longitude"])

		value = address_pins.superseded_pins_after_move(
			invoice_doc.get(address_pins.SUPERSEDED_COLUMN),
			[
				(
					invoice_doc.get("custom_delivery_pin_latitude"),
					invoice_doc.get("custom_delivery_pin_longitude"),
				),
				_address_pin(old_address),
			],
			_address_pin(address_name),
		)
		invoice_doc.set(address_pins.SUPERSEDED_COLUMN, value)
	except Exception:
		frappe.log_error(
			frappe.get_traceback(), f"old delivery pin not superseded for {invoice_doc.get('name')}"
		)


def link_shipping_address_to_invoice(invoice_name: str, address_name: str) -> None:
	invoice_name = str(invoice_name or "").strip()
	address_name = str(address_name or "").strip()
	if not invoice_name or not address_name or not frappe.db.exists("Sales Invoice", invoice_name):
		return

	invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)
	changed = False
	_supersede_old_delivery_pin(invoice_doc, address_name)
	if getattr(invoice_doc, "shipping_address_name", None) != address_name:
		invoice_doc.shipping_address_name = address_name
		changed = True
	if getattr(invoice_doc, "customer_address", None) != address_name:
		invoice_doc.customer_address = address_name
		changed = True

	if changed:
		invoice_doc.flags.ignore_validate_update_after_submit = True
		invoice_doc.save(ignore_permissions=True)
