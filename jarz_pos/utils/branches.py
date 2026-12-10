"""Which POS Profiles are retail branches, and which one is the Factory Desk.

Until the Factory Desk (feature factory-desk, owner 2026-12-10) there was no
"is this a branch?" question to ask: about twenty places read "every enabled
POS Profile" as "every branch". The desk is a POS Profile too -- so it reuses the
kanban, dispatch, courier settlement, amendments and returns unchanged -- but it
sells the FACTORY's stock and holds no shift, so it must stay out of everything
meant for a retail branch: the stock-handover sides, the weekly count, the jar
stock offered to chat customers, "move order to another branch", the roster's
profile <-> shift-location matching, the territory checks and the "first enabled
profile" fallbacks.

The marker is ``POS Profile.custom_profile_type`` (``Branch`` / ``Factory Desk``).

Two rules every helper here keeps, so a site with NO desk behaves exactly as
before:

* **Post-filter, never re-query.** Callers keep their own ``frappe.get_all``
  call byte-for-byte and pass the result through :func:`exclude_desks`. With no
  desk it returns its input unchanged (the same object), so neither the query
  nor the answer of any existing path moves.
* **Never raise.** A site that has not migrated the field yet, a mocked
  database, or a failed read all answer "no desk", which is today's behaviour.

The desk rows are read once per request (``frappe.local``), the same
per-request cache rule ``utils.access_control`` follows: a module-level cache
would outlive the request and answer for the wrong site.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import frappe

PROFILE_DOCTYPE = "POS Profile"
PROFILE_TYPE_FIELD = "custom_profile_type"
TYPE_BRANCH = "Branch"
TYPE_FACTORY_DESK = "Factory Desk"
PROFILE_TYPES = (TYPE_BRANCH, TYPE_FACTORY_DESK)

_CACHE_ATTR = "jarz_factory_desk_rows"


def _clean(value: Any) -> str:
	return value.strip() if isinstance(value, str) else ""


def _flag(value: Any) -> bool:
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return int(value) != 0
	if isinstance(value, str):
		return value.strip() not in {"", "0"}
	return False


def _field_exists() -> bool:
	"""True once ``custom_profile_type`` is on the POS Profile meta.

	A scan of ``meta.fields`` rather than ``meta.has_field``: half this app's
	suite replaces ``frappe`` with a MagicMock, whose ``has_field`` is truthy,
	and the lookup that followed would feed an ordered ``side_effect`` the wrong
	call (see ``delivery_handling._je_tag_field_exists``). Iterating a MagicMock
	yields nothing, so this answers False where there is no real schema.
	"""
	try:
		fields = frappe.get_meta(PROFILE_DOCTYPE).fields
		return any(getattr(df, "fieldname", None) == PROFILE_TYPE_FIELD for df in fields)
	except Exception:
		return False


def _read_desk_rows() -> dict[str, dict[str, Any]]:
	"""``{name: {"disabled": bool, "warehouse": str | None}}`` for every desk profile.

	Strictly typed: only a row whose name is a real string AND whose type reads
	exactly ``Factory Desk`` counts, so a mocked or half-migrated database can
	never turn a branch into a desk. Never raises.
	"""
	if not _field_exists():
		return {}
	try:
		rows = frappe.db.get_values(
			PROFILE_DOCTYPE,
			{PROFILE_TYPE_FIELD: TYPE_FACTORY_DESK},
			["name", "disabled", "warehouse", PROFILE_TYPE_FIELD],
			as_dict=True,
		)
	except Exception:
		return {}
	out: dict[str, dict[str, Any]] = {}
	try:
		for row in rows or []:
			getter = getattr(row, "get", None)
			if not callable(getter):
				continue
			name = _clean(getter("name"))
			if not name or getter(PROFILE_TYPE_FIELD) != TYPE_FACTORY_DESK:
				continue
			out[name] = {"disabled": _flag(getter("disabled")), "warehouse": _clean(getter("warehouse")) or None}
	except Exception:
		return {}
	return out


def _desk_rows() -> dict[str, dict[str, Any]]:
	try:
		cached = getattr(frappe.local, _CACHE_ATTR, None)
	except Exception:
		cached = None
	if isinstance(cached, dict):
		return cached
	rows = _read_desk_rows()
	try:
		setattr(frappe.local, _CACHE_ATTR, rows)
	except Exception:
		pass
	return rows


def clear_cache() -> None:
	"""Forget this request's desk rows (after creating, enabling or disabling a desk)."""
	try:
		if getattr(frappe.local, _CACHE_ATTR, None) is not None:
			setattr(frappe.local, _CACHE_ATTR, None)
	except Exception:
		pass


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


def desk_profiles(enabled_only: bool = False) -> list[str]:
	"""Names of the Factory Desk profiles, by name (normally zero or one)."""
	rows = _desk_rows()
	return sorted(n for n, r in rows.items() if not (enabled_only and r.get("disabled")))


def is_factory_desk(profile: Any) -> bool:
	"""True when ``profile`` is a Factory Desk POS Profile (enabled or not)."""
	name = _clean(profile)
	return bool(name) and name in _desk_rows()


def profile_type(profile: Any) -> str:
	"""``Factory Desk`` or ``Branch`` (anything that is not a desk is a branch)."""
	return TYPE_FACTORY_DESK if is_factory_desk(profile) else TYPE_BRANCH


def factory_desk_profile() -> str | None:
	"""The enabled Factory Desk, or None."""
	enabled = desk_profiles(enabled_only=True)
	return enabled[0] if enabled else None


def any_desk_profile() -> str | None:
	"""The Factory Desk whether or not it is enabled (setup and the on/off switch)."""
	every = desk_profiles()
	return every[0] if every else None


def desk_warehouses() -> set[str]:
	"""Warehouses the desk profiles point at (the factory store)."""
	return {r["warehouse"] for r in _desk_rows().values() if r.get("warehouse")}


def _row_name(value: Any) -> str:
	if isinstance(value, str):
		return value.strip()
	getter = getattr(value, "get", None)
	if callable(getter):
		try:
			return _clean(getter("name"))
		except Exception:
			return ""
	return _clean(getattr(value, "name", None))


def exclude_desks(values: Any) -> Any:
	"""``values`` (names, or rows carrying ``name``) without the desk profiles.

	With no desk on the site the input is returned unchanged -- the same object
	-- so every branch path keeps its exact behaviour. A dict is filtered on its
	keys (the ``{profile: warehouse}`` maps). A set stays a set; everything else
	comes back as a list.
	"""
	desks = _desk_rows()
	if not desks or values is None:
		return values
	if isinstance(values, dict):
		return {k: v for k, v in values.items() if _row_name(k) not in desks}
	kept = [v for v in values if _row_name(v) not in desks]
	if isinstance(values, (set, frozenset)):
		return type(values)(kept)
	return kept


def branch_profiles(enabled_only: bool = True) -> list[str]:
	"""Retail branch POS Profiles (every profile that is not a desk), by name."""
	filters = {"disabled": 0} if enabled_only else {}
	try:
		names = frappe.get_all(PROFILE_DOCTYPE, filters=filters, pluck="name", order_by="name asc") or []
	except Exception:
		return []
	return [n for n in exclude_desks(list(names)) if isinstance(n, str) and n]


def prefer_branch(profile: Any) -> Any:
	"""``profile`` unless it is a desk; then the first enabled branch (or None).

	For the "first enabled profile" fallbacks: they keep their own
	``frappe.db.get_value("POS Profile", {"disabled": 0}, "name")`` call, and only
	an answer that happens to be the desk is replaced. So the fallback can never
	book cash or stock against the factory desk, and without a desk nothing moves.
	"""
	if not profile or not is_factory_desk(profile):
		return profile
	branches = branch_profiles(enabled_only=True)
	return branches[0] if branches else None


def names_of(values: Iterable[Any]) -> list[str]:
	"""Profile names out of names-or-rows (test and report helper)."""
	return [n for n in (_row_name(v) for v in values or []) if n]
