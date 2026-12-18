"""Courier route optimisation and per-order arrival times -- the Frappe-facing half.

The thinking (matrix ladder, exact and heuristic solver, lock, hysteresis,
insertion) lives in :mod:`jarz_pos.services.delivery_route_solver`, which imports
no Frappe. This module does the I/O around it:

* reads the orders a courier holds (submitted invoices, ``Out for Delivery``,
  assigned to the party), their door pins and delivery slots;
* reads the courier's live fix from the same Redis key the customer tracking page
  uses (:func:`tracking.courier_last_known_position`) and rejects a fix older
  than :data:`tracking.ETA_MAX_FIX_AGE_SEC`;
* caches the whole route per courier for :data:`ROUTE_CACHE_TTL_SEC` and
  remembers the last recommended order for the hysteresis;
* shapes the one ``route`` block every consumer reads (frozen by
  ``.scratch/courier-route/CONTRACT.md``).

How the numbers are resolved
----------------------------
* **Dwell**: :func:`tracking.eta_dwell_minutes` per stop (``Jarz POS Settings``,
  default 4 minutes).
* **Traffic**: ``tracking.py`` carries no traffic factor, so
  :data:`delivery_route_solver.TRAFFIC_FACTOR` (1.35) scales OSRM durations. The
  haversine fallback is already a door-to-door speed and is not scaled.
* **Slot end**: ``custom_delivery_date + custom_delivery_time_from +
  custom_delivery_duration`` through :func:`tracking._slot_window` -- the same
  reading the customer page uses; a blank duration means one hour.
* **Origin**: the live fix when it is no older than the ETA fix-age cap; else the
  branch pin (Shift Location of the POS Profile) -- for the courier's own route
  always, for ``suggest_courier`` only when the courier holds nothing; else none,
  and then ETAs are null while the order is still optimised from the first stop
  as a free start. A branch-origin route's ETAs read "leaving the branch now"; the
  customer page never uses them (:func:`eta_for_invoice` needs a live fix).

Nothing here writes anything but two Redis keys, and nothing here may break its
callers: the run sheet, the live map and the customer page all treat a failed
plan as "no route" and carry on with their old behaviour. See
:func:`plan_courier_route_safe`.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
from typing import Any

import frappe
from frappe.utils import get_datetime, now_datetime

from jarz_pos.services import delivery_leg, osrm_client, tracking
from jarz_pos.services import delivery_route_solver as solver
from jarz_pos.services.route_planner import RoutePoint

#: Whole-route cache, per courier and stop set.
ROUTE_CACHE_TTL_SEC = 60
_ROUTE_KEY_PREFIX = "jarz_pos:courier_route:plan:"

#: Last recommended order per courier -- the hysteresis memory.
ORDER_MEMORY_TTL_SEC = 6 * 3600
_ORDER_KEY_PREFIX = "jarz_pos:courier_route:order:"

#: One failure is logged per this window, not one per 15 s poll.
_ERROR_LOG_WINDOW_SEC = 300
_ERROR_KEY = "jarz_pos:courier_route:error_logged"

#: Rows read for one courier's hand. A normal run is a handful of orders.
MAX_HAND_ROWS = 60

#: ``suggest_courier`` considers at most this many candidates.
MAX_CANDIDATES = 25

_STATE_OUT_FOR_DELIVERY = "Out for Delivery"
_STATE_SEQUENCE_FIELD = "custom_delivery_sequence"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _iso(value: _dt.datetime | None) -> str | None:
	"""Site-local ISO, whole seconds, no timezone (the contract's shape)."""
	if value is None:
		return None
	return value.replace(microsecond=0, tzinfo=None).isoformat()


def _log_once(title: str) -> None:
	"""``frappe.log_error`` at most once per window. Never raises."""
	try:
		cache = frappe.cache()
		if cache.get_value(_ERROR_KEY):
			return
		cache.set_value(_ERROR_KEY, "1", expires_in_sec=_ERROR_LOG_WINDOW_SEC)
	except Exception:
		pass
	try:
		frappe.log_error(frappe.get_traceback(), title)
	except Exception:
		pass


def _cache_get(key: str) -> Any:
	try:
		return frappe.cache().get_value(key)
	except Exception:
		return None


def _cache_set(key: str, value: Any, ttl: int) -> None:
	try:
		frappe.cache().set_value(key, value, expires_in_sec=ttl)
	except Exception:
		pass


def _cache_delete(key: str) -> None:
	try:
		frappe.cache().delete_value(key)
	except Exception:
		pass


def _slot_minute(slot_end_s: float | None) -> int | None:
	"""A slot end on a coarse grid for the cache key: a changed slot is a new route."""
	return None if slot_end_s is None else int(slot_end_s // 600)


def _manual_sequence(row: dict[str, Any]) -> int:
	"""The manager's stop number for this order, or 0 when the route decides."""
	try:
		return max(0, int(row.get(_STATE_SEQUENCE_FIELD) or 0))
	except (TypeError, ValueError):
		return 0


def _invoice_columns() -> set[str]:
	try:
		meta = frappe.get_meta("Sales Invoice")
		return {
			name
			for name in (_STATE_SEQUENCE_FIELD, *tracking.SLOT_FIELDS, *delivery_leg.LEG_FIELDS)
			if meta.get_field(name)
		}
	except Exception:
		return set()


# ---------------------------------------------------------------------------
# Gathering what the courier holds
# ---------------------------------------------------------------------------


def _hand_rows(party_type: str | None, party: str, branches: list[str] | None) -> list[dict[str, Any]]:
	"""The courier's open orders in today's list order (run-sheet order).

	``branches`` is a scope, never a widening: ``[]`` returns nothing, ``None``
	means "not scoped" (the customer page, which already holds the invoice).
	"""
	if not party:
		return []
	if branches is not None and not branches:
		return []

	present = _invoice_columns()
	fields = [
		"name",
		"shipping_address_name",
		"customer_address",
		"custom_kanban_profile",
		"pos_profile",
		*[name for name in (*tracking.SLOT_FIELDS, *delivery_leg.LEG_FIELDS) if name in present],
	]
	if _STATE_SEQUENCE_FIELD in present:
		fields.append(_STATE_SEQUENCE_FIELD)

	filters: dict[str, Any] = {
		"docstatus": 1,
		"custom_courier_party": party,
		tracking._state_fields_present()[0]: _STATE_OUT_FOR_DELIVERY,
	}
	if party_type:
		filters["custom_courier_party_type"] = party_type
	if branches is not None:
		filters["custom_kanban_profile"] = ["in", list(branches)]

	rows = (
		frappe.get_all(
			"Sales Invoice",
			filters=filters,
			fields=fields,
			order_by="posting_date asc, creation asc",
			limit_page_length=MAX_HAND_ROWS,
		)
		or []
	)

	if _STATE_SEQUENCE_FIELD in present:

		def _sequence_key(row: dict[str, Any]) -> tuple[int, int]:
			try:
				seq = int(row.get(_STATE_SEQUENCE_FIELD) or 0)
			except (TypeError, ValueError):
				seq = 0
			return (1, 0) if seq <= 0 else (0, seq)

		rows = sorted(rows, key=_sequence_key)
	return rows


def _fix_age_sec(updated_at: Any, epoch: Any = None) -> int | None:
	age = tracking.fix_age_seconds(updated_at, epoch)
	return None if age is None else int(age)


def _branch_pin(branch: str) -> tuple[float, float] | None:
	"""The branch's door: POS Profile -> Shift Location pin. ``None`` when unknown."""
	from jarz_pos.utils.geo import is_valid_coordinate

	if not branch:
		return None
	try:
		location = frappe.db.get_value("POS Profile", branch, "custom_shift_location")
		if not location:
			return None
		values = frappe.db.get_value("Shift Location", location, ["latitude", "longitude"], as_dict=True)
	except Exception:
		return None
	if not values or not is_valid_coordinate(values.get("latitude"), values.get("longitude")):
		return None
	return (float(values["latitude"]), float(values["longitude"]))


def _origin(party: str, branches: list[str], *, allow_branch_origin: bool) -> dict[str, Any]:
	"""``{"source", "latitude", "longitude", "fix_age_sec"}`` -- live fix, branch or none."""
	for branch in branches:
		fix = tracking.courier_last_known_position(branch, party)
		if not fix or fix.get("latitude") is None:
			continue
		if not tracking._fix_is_fresh(fix.get("updated_at"), fix.get("epoch")):
			continue
		return {
			"source": "live_fix",
			"latitude": float(fix["latitude"]),
			"longitude": float(fix["longitude"]),
			"fix_age_sec": _fix_age_sec(fix.get("updated_at"), fix.get("epoch")),
		}
	if allow_branch_origin:
		for branch in branches:
			pin = _branch_pin(branch)
			if pin:
				return {"source": "branch", "latitude": pin[0], "longitude": pin[1], "fix_age_sec": None}
	return {"source": "none", "latitude": None, "longitude": None, "fix_age_sec": None}


class _Hand:
	"""Everything gathered about one courier's open orders, before any solving."""

	def __init__(self, party_type: str | None, party: str) -> None:
		self.party_type = party_type
		self.party = party
		self.rows: list[dict[str, Any]] = []
		self.specs: list[tuple[RoutePoint, float | None, bool]] = []
		self.slot_end: dict[str, _dt.datetime | None] = {}
		self.unroutable: list[str] = []
		#: Orders a manager placed by hand (``custom_delivery_sequence > 0``).
		self.manual: set[str] = set()
		self.origin: dict[str, Any] = {
			"source": "none",
			"latitude": None,
			"longitude": None,
			"fix_age_sec": None,
		}
		self.now: _dt.datetime = now_datetime()

	@property
	def origin_point(self) -> RoutePoint | None:
		if self.origin["source"] == "none":
			return None
		return RoutePoint(key="courier", lat=self.origin["latitude"], lng=self.origin["longitude"])

	@property
	def stops_in_hand(self) -> int:
		return len(self.specs) + len(self.unroutable)

	def signature(self) -> str:
		"""Stable hash of the stop set, list order, locks and origin (~100 m grid)."""
		origin = None
		if self.origin["source"] != "none":
			origin = [round(self.origin["latitude"], 3), round(self.origin["longitude"], 3)]
		body = {
			"p": f"{self.party_type or ''}:{self.party}",
			"s": [
				[p.key, round(p.lat, 4), round(p.lng, 4), bool(locked), p.key in self.manual, _slot_minute(slot)]
				for p, slot, locked in self.specs
			],
			"u": self.unroutable,
			"o": origin,
		}
		return hashlib.md5(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def _gather(
	party_type: str | None,
	party: str,
	branches: list[str] | None,
	*,
	exclude_invoice: str | None = None,
	origin_branches: list[str] | None = None,
	allow_branch_origin: bool = False,
	branch_origin_when_no_fix: bool = False,
) -> _Hand:
	"""Read the hand. Origin: live fix, then the branch pin when allowed, else none.

	``allow_branch_origin`` (suggest_courier) starts an EMPTY-handed courier at the
	branch. ``branch_origin_when_no_fix`` (the courier's own route) does so whatever
	they hold: with no GPS the route used to have no start at all, so the first stop
	was arbitrary and slot lateness could not be weighed -- on staging 2026-12-18 an
	8 PM order was put ahead of three 6:30 PM ones.
	"""
	hand = _Hand(party_type, party)
	rows = _hand_rows(party_type, party, branches)
	if exclude_invoice:
		rows = [row for row in rows if str(row.get("name")) != exclude_invoice]
	hand.rows = rows

	ranked: list[tuple[tuple[int, int], tuple[RoutePoint, float | None, bool]]] = []
	for position, row in enumerate(rows):
		name = str(row["name"])
		sequence = _manual_sequence(row)
		if sequence:
			hand.manual.add(name)
		lat, lng = tracking._destination_pin(row)
		if lat is None or lng is None:
			hand.unroutable.append(name)
			continue
		window = tracking._slot_window(row)
		slot_end = window[1] if window else None
		hand.slot_end[name] = slot_end
		slot_end_s = (slot_end - hand.now).total_seconds() if slot_end else None
		leg_open = delivery_leg.is_leg_open(row)
		# Front of the route: the stop being driven to, then the manager's order
		# (locked, in their sequence), then everything the solver may move.
		rank = (0, position) if leg_open else (1, sequence) if sequence else (2, position)
		locked = leg_open or bool(sequence)
		ranked.append((rank, (RoutePoint(key=name, lat=lat, lng=lng), slot_end_s, locked)))
	hand.specs = [spec for _rank, spec in sorted(ranked, key=lambda item: item[0])]

	scan = list(origin_branches or [])
	if not scan:
		for row in rows:
			branch = str(row.get("custom_kanban_profile") or row.get("pos_profile") or "").strip()
			if branch and branch not in scan:
				scan.append(branch)
	hand.origin = _origin(
		party,
		scan,
		allow_branch_origin=(allow_branch_origin and not rows) or branch_origin_when_no_fix,
	)
	return hand


# ---------------------------------------------------------------------------
# The route block
# ---------------------------------------------------------------------------


def _order_memory_key(hand: _Hand) -> str:
	return f"{_ORDER_KEY_PREFIX}{hand.party_type or ''}:{hand.party}"


def _build_route(hand: _Hand, plan: solver.PlanResult, dwell_s: int) -> dict[str, Any]:
	has_origin = hand.origin["source"] != "none"
	computed = hand.now
	best = plan.best

	stops: list[dict[str, Any]] = []
	for position, key in enumerate(plan.keys):
		arrival = best.arrivals_s[position]
		slot_end = hand.slot_end.get(key)
		eta = computed + _dt.timedelta(seconds=arrival) if has_origin else None
		stops.append(
			{
				"invoice": key,
				"position": position + 1,
				"leg_distance_m": round(best.leg_distance_m[position], 1),
				"leg_duration_s": round(best.leg_duration_s[position], 1),
				"eta": _iso(eta),
				"eta_minutes": max(1, int(round(arrival / 60.0))) if has_origin else None,
				"slot_end": _iso(slot_end),
				"late_by_s": int(round(best.late_by_s[position])) if has_origin else 0,
				"manual": key in hand.manual,
			}
		)

	finish = computed + _dt.timedelta(seconds=best.total_s) if has_origin else None
	return {
		"engine": plan.engine,
		"origin": dict(hand.origin),
		"computed_at": _iso(computed),
		"dwell_s": int(dwell_s),
		"total_distance_m": round(best.distance_m, 1),
		"total_duration_s": round(best.total_s, 1),
		"finish_at": _iso(finish),
		"current_order_duration_s": round(plan.current.total_s, 1),
		"saving_s": round(plan.saving_s, 1),
		"stops": stops,
		"unroutable": list(hand.unroutable),
		"manual_order": bool(hand.manual),
	}


def _plan_hand(hand: _Hand, *, remember: bool = True) -> tuple[dict[str, Any], list[str]]:
	"""``(route block, recommended invoice order)`` for a gathered hand. Cached 60 s."""
	cache_key = f"{_ROUTE_KEY_PREFIX}{hand.signature()}"
	cached = _cache_get(cache_key)
	if isinstance(cached, dict) and isinstance(cached.get("stops"), list):
		return cached, [s["invoice"] for s in cached["stops"]]

	dwell_s = tracking.eta_dwell_minutes() * 60
	previous = _cache_get(_order_memory_key(hand))
	previous_keys = [str(k) for k in previous] if isinstance(previous, list | tuple) else None

	plan = solver.compute_plan(
		hand.origin_point,
		hand.specs,
		dwell_s=dwell_s,
		osrm_provider=osrm_client.table,
		previous_keys=previous_keys,
	)
	route = _build_route(hand, plan, dwell_s)
	_cache_set(cache_key, route, ROUTE_CACHE_TTL_SEC)
	if remember and plan.keys:
		_cache_set(_order_memory_key(hand), list(plan.keys), ORDER_MEMORY_TTL_SEC)
	return route, list(plan.keys)


def plan_courier_route(
	party_type: str | None, party: str, branches: list[str] | None = None
) -> dict[str, Any]:
	"""The ``route`` block for the orders this courier holds. Raises on failure.

	Use :func:`plan_courier_route_safe` from anything that must not break.
	"""
	hand = _gather(party_type, party, branches, branch_origin_when_no_fix=True)
	route, _ = _plan_hand(hand)
	return route


def plan_courier_route_safe(
	party_type: str | None, party: str, branches: list[str] | None = None
) -> dict[str, Any] | None:
	"""Like :func:`plan_courier_route` but returns ``None`` instead of raising.

	One short ``frappe.log_error`` per five minutes, so a broken planner costs a
	log line, not a log flood, and the caller keeps its old behaviour.
	"""
	try:
		return plan_courier_route(party_type, party, branches)
	except Exception:
		_log_once("courier route planning failed")
		return None


# ---------------------------------------------------------------------------
# A manager's own stop order
# ---------------------------------------------------------------------------


def forget_courier_route(party_type: str | None, party: str) -> None:
	"""Drop the remembered order so the next plan starts from the new rules.

	The whole-route cache needs no clearing: its key hashes the stop order and the
	locks, which a manager's change alters.
	"""
	_cache_delete(_order_memory_key(_Hand(party_type, party)))


def set_manual_stop_order(
	party_type: str, party: str, invoices: list[str], branches: list[str] | None
) -> dict[str, Any]:
	"""Write a manager's stop order and return the courier's new route block.

	``invoices`` is the full desired order of the courier's Out-for-Delivery orders
	in ``branches``; it must name each of them exactly once. Orders the courier
	still holds but the list leaves out (none, when the caller sent the full list)
	go back to the automatic order. An empty list resets everything to automatic.
	"""
	held = [str(row["name"]) for row in _hand_rows(party_type, party, branches)]
	wanted = [str(name or "").strip() for name in invoices or []]
	if len(set(wanted)) != len(wanted):
		frappe.throw("Each order may appear only once in the new order.")
	unknown = [name for name in wanted if name not in held]
	if unknown:
		frappe.throw(
			"These orders are not out for delivery with this courier: {0}".format(", ".join(unknown))
		)
	sequence = {name: position for position, name in enumerate(wanted, start=1)}
	for name in held:
		frappe.db.set_value(
			"Sales Invoice", name, _STATE_SEQUENCE_FIELD, sequence.get(name, 0), update_modified=False
		)
	forget_courier_route(party_type, party)
	return plan_courier_route(party_type, party, branches)


def eta_for_invoice(row: dict[str, Any]) -> dict[str, Any] | None:
	"""The customer-page ETA from the courier's route, or ``None`` to fall back.

	Only answers when the route is anchored on a live fix (without one the
	numbers are not arrival times), OSRM produced it, and this order is on it. ``eta_minutes`` is
	measured from now, not from when the cached route was computed.
	"""
	party = str(row.get("custom_courier_party") or "").strip()
	name = str(row.get("name") or "").strip()
	if not party or not name:
		return None
	branch = str(row.get("custom_kanban_profile") or row.get("pos_profile") or "").strip()
	route = plan_courier_route_safe(
		str(row.get("custom_courier_party_type") or "").strip() or None,
		party,
		[branch] if branch else None,
	)
	if not route or (route.get("origin") or {}).get("source") != "live_fix":
		return None
	if route.get("engine") != "osrm":
		# The page promised minutes only when OSRM answered; a straight-line
		# estimate keeps showing the slot instead, exactly as before.
		return None
	for stop in route.get("stops") or []:
		if stop.get("invoice") == name and stop.get("eta"):
			arrival = get_datetime(stop["eta"])
			minutes = max(1, int(round((arrival - now_datetime()).total_seconds() / 60.0)))
			return {
				"eta_minutes": minutes,
				"eta_at": stop["eta"],
				"eta_window": None,
				"eta_basis": "live",
			}
	return None


# ---------------------------------------------------------------------------
# Which courier should take a new order
# ---------------------------------------------------------------------------


def _candidate_couriers(branch: str, exclude_invoice: str) -> list[tuple[str, str]]:
	"""Couriers on an open duty in the branch, or holding orders there."""
	found: list[tuple[str, str]] = []

	def add(party_type: Any, party: Any) -> None:
		key = (str(party_type or "").strip() or "Employee", str(party or "").strip())
		if key[1] and key not in found:
			found.append(key)

	try:
		held = frappe.get_all(
			"Sales Invoice",
			filters={
				"docstatus": 1,
				"custom_kanban_profile": branch,
				tracking._state_fields_present()[0]: _STATE_OUT_FOR_DELIVERY,
				"custom_courier_party": ["is", "set"],
				"name": ["!=", exclude_invoice],
			},
			fields=["custom_courier_party_type", "custom_courier_party"],
			limit_page_length=500,
		)
		for row in held or []:
			add(row.get("custom_courier_party_type"), row.get("custom_courier_party"))
	except Exception:
		_log_once("courier route: candidate lookup failed")

	# Open duty is jarz_courier's doctype; read by name only (never imported), and a
	# site without it simply contributes nobody.
	try:
		duties = frappe.get_all(
			"Courier Duty",
			filters={"status": "Open", "branch": branch},
			fields=["party_type", "party"],
			limit_page_length=200,
		)
		for row in duties or []:
			add(row.get("party_type"), row.get("party"))
	except Exception:
		pass
	return found[:MAX_CANDIDATES]


def _display_names(couriers: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
	names: dict[tuple[str, str], str] = {}
	for party_type, doctype, field in (
		("Employee", "Employee", "employee_name"),
		("Supplier", "Supplier", "supplier_name"),
	):
		ids = sorted({party for ptype, party in couriers if ptype == party_type})
		if not ids:
			continue
		try:
			for row in frappe.get_all(
				doctype, filters={"name": ["in", ids]}, fields=["name", field], limit_page_length=0
			):
				label = str(row.get(field) or "").strip()
				if label:
					names[(party_type, row["name"])] = label
		except Exception:
			continue
	return names


def suggest_for_invoice(invoice: dict[str, Any], branch: str) -> dict[str, Any]:
	"""Rank the couriers who could take ``invoice``, cheapest first.

	``invoice`` is the Sales Invoice row (``name`` + address and slot fields).
	Returns the contract's payload minus the ``success`` flag. Raises
	``frappe.ValidationError`` when the order has no usable door pin.
	"""
	name = str(invoice.get("name") or "")
	lat, lng = tracking._destination_pin(invoice)
	if lat is None or lng is None:
		frappe.throw("This order has no delivery pin, so a courier cannot be ranked for it.")

	now = now_datetime()
	window = tracking._slot_window(invoice)
	new_slot_end_s = (window[1] - now).total_seconds() if window else None
	new_point = RoutePoint(key=name, lat=lat, lng=lng)
	dwell_s = tracking.eta_dwell_minutes() * 60

	couriers = _candidate_couriers(branch, name)
	names = _display_names(couriers)
	candidates: list[dict[str, Any]] = []
	engine: str | None = None

	for party_type, party in couriers:
		try:
			hand = _gather(
				party_type,
				party,
				[branch],
				exclude_invoice=name,
				origin_branches=[branch],
				allow_branch_origin=True,
			)
			if hand.origin["source"] == "none" and not hand.specs:
				continue  # no position and nothing in hand: nothing to rank on
			_route, base_keys = _plan_hand(hand, remember=False)
			# Measured from THIS hand's clock, so a new 6:30 PM order lands in the same
			# slot group as the 6:30 PM orders the courier already holds (the solver
			# groups slots by exact value).
			hand_slot_end_s = (window[1] - hand.now).total_seconds() if window else None
			result = solver.compute_insertion(
				hand.origin_point,
				hand.specs,
				base_keys,
				(new_point, hand_slot_end_s),
				dwell_s=dwell_s,
				osrm_provider=osrm_client.table,
			)
		except Exception:
			_log_once("courier route: ranking a courier failed")
			continue

		has_origin = hand.origin["source"] != "none"
		eta = now + _dt.timedelta(seconds=result.new_stop_arrival_s) if has_origin else None
		finish = now + _dt.timedelta(seconds=result.after.total_s) if has_origin else None
		candidates.append(
			{
				"party_type": party_type,
				"party": party,
				"display_name": names.get((party_type, party)) or party,
				"stops_in_hand": hand.stops_in_hand,
				"added_duration_s": round(result.added_duration_s, 1),
				"added_late_s": int(round(result.added_late_s)),
				"insert_position": result.insert_position,
				"eta_for_order": _iso(eta),
				"new_finish_at": _iso(finish),
				"score": round(result.score, 1),
			}
		)
		engine = engine or result.engine

	candidates.sort(key=lambda c: (c["score"], c["stops_in_hand"], c["party"]))
	return {
		"invoice": name,
		"engine": engine,
		"candidates": candidates,
		"best": candidates[0] if candidates else None,
	}
