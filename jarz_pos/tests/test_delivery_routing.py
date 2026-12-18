"""Courier route planner -- the Frappe-facing layer, mocked (no site needed).

The solver itself is covered by ``test_delivery_route_solver``. This module pins
what the I/O layer adds around it:

* the ``route`` block has exactly the contracted keys and units;
* the origin ladder (live fix, branch pin, none) and what ETAs do without one;
* an open delivery leg is locked at position 1, an unpinned order is listed as
  unroutable, never silently dropped;
* the 60 s cache and the order memory behind the hysteresis;
* a planner that raises yields ``None`` and one log line, never an exception;
* the customer-page ETA agrees with the route only when a live OSRM route exists;
* ``suggest_courier`` ranks by added route cost, and its manager gate.

Pure ``unittest`` with mocks. Inside the bench container ``frappe`` is real and
every ``patch.object`` below replaces the I/O seam, so the same file runs
unchanged there; on a laptop a minimal stand-in is installed first.
"""

from __future__ import annotations

import datetime as dt
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _install_frappe_stand_in() -> None:
	try:  # pragma: no cover - real frappe inside the bench container
		import frappe

		return
	except Exception:
		pass

	frappe = types.ModuleType("frappe")
	utils = types.ModuleType("frappe.utils")

	class ValidationError(Exception):
		pass

	class PermissionError_(Exception):
		pass

	def throw(message, exc=ValidationError, **_kwargs):
		raise exc(str(message))

	def whitelist(*args, **_kwargs):
		if args and callable(args[0]):
			return args[0]
		return lambda func: func

	def get_datetime(value):
		if isinstance(value, dt.datetime):
			return value
		if isinstance(value, dt.date):
			return dt.datetime(value.year, value.month, value.day)
		return dt.datetime.fromisoformat(str(value).replace("T", " "))

	frappe.ValidationError = ValidationError
	frappe.PermissionError = PermissionError_
	frappe.throw = throw
	frappe.whitelist = whitelist
	frappe._ = lambda text, *a, **k: text
	frappe.log_error = lambda *a, **k: None
	frappe.get_traceback = lambda: "traceback"
	frappe.get_roles = lambda user=None: []
	frappe.get_all = lambda *a, **k: []
	frappe.get_meta = lambda *a, **k: types.SimpleNamespace(get_field=lambda name: None)
	frappe.cache = lambda: types.SimpleNamespace(get_value=lambda key: None, set_value=lambda *a, **k: None)
	frappe.session = types.SimpleNamespace(user="tester@example.com")
	frappe.local = types.SimpleNamespace()
	frappe.db = types.SimpleNamespace(get_value=lambda *a, **k: None, get_single_value=lambda *a, **k: None)
	frappe.utils = utils
	utils.get_datetime = get_datetime
	utils.now_datetime = dt.datetime.now
	utils.cint = lambda v: int(v or 0)
	utils.flt = lambda v, *a: float(v or 0)
	utils.get_url = lambda *a, **k: "http://localhost"
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils


_install_frappe_stand_in()

import frappe

from jarz_pos.api import courier_routing as api
from jarz_pos.services import delivery_routing as dr
from jarz_pos.services import tracking
from jarz_pos.services.route_planner import CostMatrix

NOW = dt.datetime(2026, 12, 12, 19, 5, 0)
BRANCH = "Dokki"
PARTY = "HR-EMP-00001"

#: Door pins around central Cairo: NEAR is close to the courier, FAR is not.
PINS = {
	"SINV-NEAR": (30.0500, 31.2357),
	"SINV-FAR": (30.1000, 31.2357),
	"SINV-MID": (30.0750, 31.2357),
	"SINV-SOUTH": (29.9800, 31.2357),
}
COURIER_FIX = {"latitude": 30.0444, "longitude": 31.2357, "updated_at": "2026-12-12 19:04:48"}


def _row(name: str, **extra):
	row = {
		"name": name,
		"custom_kanban_profile": BRANCH,
		"pos_profile": BRANCH,
		"custom_delivery_date": "2026-12-12",
		"custom_delivery_time_from": dt.timedelta(hours=19),
		"custom_delivery_duration": 3600,
		"custom_leg_started_at": None,
		"custom_leg_ended_at": None,
	}
	row.update(extra)
	return row


class _Env:
	"""Patches every I/O seam of ``delivery_routing`` and hands back the knobs."""

	def __init__(self, rows, *, fix=COURIER_FIX, osrm=None, branch_pin=None):
		self.rows = rows
		self.fix = fix
		self.branch_pin = branch_pin
		self.osrm = osrm
		self.store: dict = {}
		self.osrm_calls = 0
		self.patches = []

	def __enter__(self):
		def table(points):
			self.osrm_calls += 1
			return self.osrm(points) if self.osrm else None

		targets = [
			patch.object(dr, "_hand_rows", side_effect=lambda *a, **k: list(self.rows)),
			patch.object(dr, "now_datetime", return_value=NOW),
			patch.object(tracking, "now_datetime", return_value=NOW),
			patch.object(
				tracking, "_destination_pin", side_effect=lambda row: PINS.get(row["name"], (None, None))
			),
			patch.object(
				tracking, "courier_last_known_position", side_effect=lambda branch, party: self.fix or {}
			),
			patch.object(tracking, "eta_dwell_minutes", return_value=4),
			patch.object(dr, "_branch_pin", side_effect=lambda branch: self.branch_pin),
			patch.object(dr.osrm_client, "table", side_effect=table),
			patch.object(dr, "_cache_get", side_effect=lambda key: self.store.get(key)),
			patch.object(
				dr, "_cache_set", side_effect=lambda key, value, ttl: self.store.__setitem__(key, value)
			),
		]
		self.patches = targets
		for target in targets:
			target.start()
		return self

	def __exit__(self, *exc):
		for target in reversed(self.patches):
			target.stop()


def _osrm_from_haversine(points):
	"""Pretend OSRM: the haversine numbers, labelled osrm (so the 1.35 factor applies)."""
	from jarz_pos.services.route_planner import haversine_matrix

	plain = haversine_matrix(points)
	return CostMatrix(plain.distances_m, plain.durations_s, engine="osrm")


class RouteBlockTests(unittest.TestCase):
	def test_the_block_has_exactly_the_contracted_keys(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR")]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(
			set(route),
			{
				"engine",
				"origin",
				"computed_at",
				"dwell_s",
				"total_distance_m",
				"total_duration_s",
				"finish_at",
				"current_order_duration_s",
				"saving_s",
				"stops",
				"unroutable",
				"manual_order",
			},
		)
		self.assertEqual(set(route["origin"]), {"source", "latitude", "longitude", "fix_age_sec"})
		self.assertEqual(
			set(route["stops"][0]),
			{
				"invoice",
				"position",
				"leg_distance_m",
				"leg_duration_s",
				"eta",
				"eta_minutes",
				"slot_end",
				"late_by_s",
				"manual",
			},
		)

	def test_it_puts_the_near_stop_first_and_reports_the_saving(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR")]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual([s["invoice"] for s in route["stops"]], ["SINV-NEAR", "SINV-FAR"])
		self.assertEqual([s["position"] for s in route["stops"]], [1, 2])
		self.assertGreater(route["saving_s"], 0)
		self.assertAlmostEqual(
			route["saving_s"], route["current_order_duration_s"] - route["total_duration_s"], places=0
		)
		self.assertEqual(route["engine"], "haversine")
		self.assertEqual(route["dwell_s"], 240)
		self.assertEqual(route["computed_at"], "2026-12-12T19:05:00")

	def test_fix_age_reads_epoch_and_utc_z_timestamps(self):
		"""The handset writes ``ts`` as UTC ``...Z``; a naive subtraction raised and
		the age cap silently never applied (staging, 2026-12-12)."""
		import datetime as _dt
		import time

		self.assertLess(tracking.fix_age_seconds(None, time.time() - 30), 35)
		self.assertGreater(tracking.fix_age_seconds(None, time.time() - 3 * 3600), 3 * 3600 - 5)
		old_utc = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=2)).strftime(
			"%Y-%m-%dT%H:%M:%S.%fZ"
		)
		self.assertGreater(tracking.fix_age_seconds(old_utc), 2 * 3600 - 5)
		self.assertFalse(tracking._fix_is_fresh(old_utc))
		self.assertIsNone(tracking.fix_age_seconds("not a time"))
		self.assertTrue(tracking._fix_is_fresh(None))

	def test_with_a_live_fix_every_stop_gets_an_arrival_time(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR")]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "live_fix")
		self.assertEqual(route["origin"]["fix_age_sec"], 12)
		first, second = route["stops"]
		self.assertTrue(first["eta"].startswith("2026-12-12T19:"))
		self.assertGreaterEqual(first["eta_minutes"], 1)
		self.assertGreater(second["eta_minutes"], first["eta_minutes"])
		self.assertEqual(first["slot_end"], "2026-12-12T20:00:00")
		self.assertEqual(first["late_by_s"], 0)
		# finish = computed + driving + a handover at each of the two stops.
		finish = dt.datetime.fromisoformat(route["finish_at"])
		self.assertAlmostEqual((finish - NOW).total_seconds(), route["total_duration_s"], delta=1.0)

	def test_a_slot_already_past_makes_the_stop_late(self):
		late = _row("SINV-NEAR", custom_delivery_time_from=dt.timedelta(hours=17))  # ended 18:00
		with _Env([late]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertGreater(route["stops"][0]["late_by_s"], 3600)

	def test_an_order_without_a_slot_has_a_null_slot_end(self):
		bare = _row("SINV-NEAR", custom_delivery_date=None)
		with _Env([bare]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertIsNone(route["stops"][0]["slot_end"])
		self.assertEqual(route["stops"][0]["late_by_s"], 0)

	def test_without_a_fix_etas_are_null_but_the_order_is_still_optimised(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR"), _row("SINV-MID")], fix=None):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "none")
		self.assertIsNone(route["origin"]["latitude"])
		self.assertIsNone(route["finish_at"])
		for stop in route["stops"]:
			self.assertIsNone(stop["eta"])
			self.assertIsNone(stop["eta_minutes"])
			self.assertEqual(stop["late_by_s"], 0)
		# Best open path over three collinear stops: end to end, never zig-zag.
		self.assertIn(
			[s["invoice"] for s in route["stops"]],
			(["SINV-NEAR", "SINV-MID", "SINV-FAR"], ["SINV-FAR", "SINV-MID", "SINV-NEAR"]),
		)

	def test_a_stale_fix_is_not_an_origin(self):
		stale = dict(COURIER_FIX, updated_at="2026-12-12 18:00:00")
		with _Env([_row("SINV-NEAR")], fix=stale):
			with patch.object(tracking, "_fix_is_fresh", return_value=False):
				route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "none")

	def test_an_unpinned_order_is_listed_as_unroutable_not_dropped(self):
		with _Env([_row("SINV-NEAR"), _row("SINV-NOPIN")]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual([s["invoice"] for s in route["stops"]], ["SINV-NEAR"])
		self.assertEqual(route["unroutable"], ["SINV-NOPIN"])

	def test_an_open_leg_is_locked_at_position_one(self):
		started = "2026-12-12 19:00:00"
		rows = [_row("SINV-NEAR"), _row("SINV-FAR", custom_leg_started_at=started)]
		with _Env(rows):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["stops"][0]["invoice"], "SINV-FAR")

	def test_a_closed_leg_does_not_lock(self):
		rows = [
			_row("SINV-NEAR"),
			_row(
				"SINV-FAR",
				custom_leg_started_at="2026-12-12 19:00:00",
				custom_leg_ended_at="2026-12-12 19:01:00",
			),
		]
		with _Env(rows):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["stops"][0]["invoice"], "SINV-NEAR")

	def test_an_empty_hand_is_an_empty_route(self):
		with _Env([]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["stops"], [])
		self.assertEqual(route["total_duration_s"], 0)

	def test_osrm_durations_carry_the_traffic_factor(self):
		with _Env([_row("SINV-NEAR")], osrm=_osrm_from_haversine) as env:
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["engine"], "osrm")
		self.assertEqual(env.osrm_calls, 1)
		with _Env([_row("SINV-NEAR")]):
			plain = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertAlmostEqual(
			route["stops"][0]["leg_duration_s"], plain["stops"][0]["leg_duration_s"] * 1.35, delta=0.2
		)


class BranchOriginTests(unittest.TestCase):
	"""No GPS fix: the courier's own route starts at the branch pin.

	Staging 2026-12-18: with the phone not sharing, the route had no start, so the
	first stop was arbitrary and an 8 PM order led three 6:30 PM ones.
	"""

	#: South of every pin, so the route must run SOUTH -> NEAR -> MID -> FAR.
	BRANCH_PIN = (29.9700, 31.2357)

	def test_no_fix_starts_the_route_at_the_branch(self):
		rows = [_row("SINV-FAR"), _row("SINV-SOUTH"), _row("SINV-MID"), _row("SINV-NEAR")]
		with _Env(rows, fix=None, branch_pin=self.BRANCH_PIN):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "branch")
		self.assertEqual(
			(route["origin"]["latitude"], route["origin"]["longitude"]), self.BRANCH_PIN
		)
		self.assertEqual(
			[s["invoice"] for s in route["stops"]],
			["SINV-SOUTH", "SINV-NEAR", "SINV-MID", "SINV-FAR"],
		)
		# Measured from the branch, so ETAs and the finish are real numbers now.
		self.assertIsNotNone(route["finish_at"])
		for stop in route["stops"]:
			self.assertIsNotNone(stop["eta"])
			self.assertIsNotNone(stop["eta_minutes"])

	def test_a_live_fix_still_wins_over_the_branch(self):
		with _Env([_row("SINV-NEAR")], branch_pin=self.BRANCH_PIN):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "live_fix")

	def test_a_stale_fix_falls_back_to_the_branch(self):
		stale = dict(COURIER_FIX, updated_at="2026-12-12 18:00:00")
		with _Env([_row("SINV-NEAR")], fix=stale, branch_pin=self.BRANCH_PIN):
			with patch.object(tracking, "_fix_is_fresh", return_value=False):
				route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "branch")

	def test_a_branch_without_a_pin_leaves_no_origin(self):
		with _Env([_row("SINV-NEAR")], fix=None, branch_pin=None):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(route["origin"]["source"], "none")

	def test_the_customer_page_never_shows_a_branch_based_eta(self):
		row = dict(_row("SINV-NEAR"), custom_courier_party=PARTY, custom_courier_party_type="Employee")
		with _Env([row], fix=None, branch_pin=self.BRANCH_PIN, osrm=lambda points: None):
			self.assertIsNone(dr.eta_for_invoice(row))

	def test_suggest_courier_keeps_branch_origin_for_empty_hands_only(self):
		with _Env([_row("SINV-NEAR")], fix=None, branch_pin=self.BRANCH_PIN):
			busy = dr._gather("Employee", PARTY, [BRANCH], allow_branch_origin=True)
		self.assertEqual(busy.origin["source"], "none")
		with _Env([], fix=None, branch_pin=self.BRANCH_PIN):
			idle = dr._gather("Employee", PARTY, [BRANCH], origin_branches=[BRANCH], allow_branch_origin=True)
		self.assertEqual(idle.origin["source"], "branch")


class ManagerOrderTests(unittest.TestCase):
	"""A manager's stop order (custom_delivery_sequence > 0) is locked, in sequence."""

	def test_the_managers_order_wins_over_the_optimiser(self):
		rows = [
			_row("SINV-NEAR", custom_delivery_sequence=2),
			_row("SINV-FAR", custom_delivery_sequence=1),
			_row("SINV-MID"),
		]
		with _Env(rows):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual([s["invoice"] for s in route["stops"]], ["SINV-FAR", "SINV-NEAR", "SINV-MID"])
		self.assertTrue(route["manual_order"])
		self.assertEqual([s["manual"] for s in route["stops"]], [True, True, False])

	def test_the_stop_being_driven_to_still_comes_first(self):
		rows = [
			_row("SINV-NEAR", custom_delivery_sequence=1),
			_row("SINV-FAR", custom_leg_started_at="2026-12-12 19:00:00"),
		]
		with _Env(rows):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual([s["invoice"] for s in route["stops"]], ["SINV-FAR", "SINV-NEAR"])

	def test_without_a_manager_order_the_flag_is_false(self):
		with _Env([_row("SINV-NEAR"), _row("SINV-FAR")]):
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertFalse(route["manual_order"])
		self.assertFalse(any(s["manual"] for s in route["stops"]))

	def _set(self, held, wanted):
		writes = {}
		with _Env([_row(n) for n in held]), patch.object(
			dr.frappe.db, "set_value", side_effect=lambda dt, name, field, value, **k: writes.__setitem__(name, value), create=True
		), patch.object(dr, "_cache_delete") as forget:
			dr.set_manual_stop_order("Employee", PARTY, wanted, [BRANCH])
		return writes, forget

	def test_setting_an_order_numbers_the_stops_and_forgets_the_old_route(self):
		writes, forget = self._set(["SINV-NEAR", "SINV-FAR", "SINV-MID"], ["SINV-MID", "SINV-NEAR", "SINV-FAR"])
		self.assertEqual(writes, {"SINV-MID": 1, "SINV-NEAR": 2, "SINV-FAR": 3})
		forget.assert_called_once()

	def test_an_empty_order_resets_to_automatic(self):
		writes, _ = self._set(["SINV-NEAR", "SINV-FAR"], [])
		self.assertEqual(writes, {"SINV-NEAR": 0, "SINV-FAR": 0})

	def test_an_order_the_courier_does_not_hold_is_refused(self):
		with self.assertRaises(Exception):
			self._set(["SINV-NEAR"], ["SINV-NEAR", "SINV-OTHER"])

	def test_a_duplicate_is_refused(self):
		with self.assertRaises(Exception):
			self._set(["SINV-NEAR", "SINV-FAR"], ["SINV-NEAR", "SINV-NEAR"])


class ReviewFixTests(unittest.TestCase):
	def test_a_manager_order_change_is_a_new_cache_key(self):
		with _Env([_row("SINV-NEAR"), _row("SINV-FAR")]):
			auto = dr._gather("Employee", PARTY, [BRANCH]).signature()
		with _Env([_row("SINV-NEAR"), _row("SINV-FAR", custom_leg_started_at="2026-12-12 19:00:00")]):
			leg = dr._gather("Employee", PARTY, [BRANCH]).signature()
		with _Env(
			[_row("SINV-NEAR"), _row("SINV-FAR", custom_leg_started_at="2026-12-12 19:00:00", custom_delivery_sequence=1)]
		):
			leg_and_manual = dr._gather("Employee", PARTY, [BRANCH]).signature()
		self.assertNotEqual(auto, leg)
		# Same order, same locks -- only the manual flag differs, and it must count.
		self.assertNotEqual(leg, leg_and_manual)

	def test_a_changed_slot_is_a_new_cache_key(self):
		with _Env([_row("SINV-NEAR")]):
			first = dr._gather("Employee", PARTY, [BRANCH]).signature()
		with _Env([_row("SINV-NEAR", custom_delivery_time_from=dt.timedelta(hours=21))]):
			moved = dr._gather("Employee", PARTY, [BRANCH]).signature()
		self.assertNotEqual(first, moved)


class CacheAndMemoryTests(unittest.TestCase):
	def test_a_second_call_within_the_window_is_served_from_the_cache(self):
		with _Env([_row("SINV-NEAR")], osrm=_osrm_from_haversine) as env:
			first = dr.plan_courier_route("Employee", PARTY, [BRANCH])
			second = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(first, second)
		self.assertEqual(env.osrm_calls, 1)

	def test_a_changed_stop_set_misses_the_cache(self):
		env = _Env([_row("SINV-NEAR")], osrm=_osrm_from_haversine)
		with env:
			dr.plan_courier_route("Employee", PARTY, [BRANCH])
			env.rows = [_row("SINV-NEAR"), _row("SINV-FAR")]
			route = dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(env.osrm_calls, 2)
		self.assertEqual(len(route["stops"]), 2)

	def test_the_origin_is_part_of_the_cache_key_on_a_100m_grid(self):
		env = _Env([_row("SINV-NEAR")], osrm=_osrm_from_haversine)
		with env:
			dr.plan_courier_route("Employee", PARTY, [BRANCH])
			env.fix = dict(COURIER_FIX, latitude=30.0442)  # 22 m: same cell
			dr.plan_courier_route("Employee", PARTY, [BRANCH])
			self.assertEqual(env.osrm_calls, 1)
			env.fix = dict(COURIER_FIX, latitude=30.0480)  # 400 m: new cell
			dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(env.osrm_calls, 2)

	def test_the_recommended_order_is_remembered_for_the_hysteresis(self):
		env = _Env([_row("SINV-FAR"), _row("SINV-NEAR")])
		with env:
			dr.plan_courier_route("Employee", PARTY, [BRANCH])
		memory = [value for key, value in env.store.items() if key.startswith(dr._ORDER_KEY_PREFIX)]
		self.assertEqual(memory, [["SINV-NEAR", "SINV-FAR"]])

	def test_the_remembered_order_is_handed_to_the_solver(self):
		env = _Env([_row("SINV-FAR"), _row("SINV-NEAR")])
		with env:
			env.store[f"{dr._ORDER_KEY_PREFIX}Employee:{PARTY}"] = ["SINV-FAR", "SINV-NEAR"]
			with patch.object(dr.solver, "compute_plan", wraps=dr.solver.compute_plan) as spy:
				dr.plan_courier_route("Employee", PARTY, [BRANCH])
		self.assertEqual(spy.call_args.kwargs["previous_keys"], ["SINV-FAR", "SINV-NEAR"])


class SafetyTests(unittest.TestCase):
	def test_a_planner_failure_is_none_and_logged_once(self):
		cache: dict = {}
		fake_cache = types.SimpleNamespace(
			get_value=lambda key: cache.get(key),
			set_value=lambda key, value, expires_in_sec=None: cache.__setitem__(key, value),
		)
		with (
			patch.object(dr, "_gather", side_effect=RuntimeError("boom")),
			patch.object(dr.frappe, "cache", return_value=fake_cache),
			patch.object(dr.frappe, "log_error") as log_error,
		):
			self.assertIsNone(dr.plan_courier_route_safe("Employee", PARTY, [BRANCH]))
			self.assertIsNone(dr.plan_courier_route_safe("Employee", PARTY, [BRANCH]))
		self.assertEqual(log_error.call_count, 1)
		self.assertLessEqual(len(log_error.call_args.args[1]), 60)

	def test_a_logging_failure_does_not_escape(self):
		with (
			patch.object(dr, "_gather", side_effect=RuntimeError("boom")),
			patch.object(dr.frappe, "log_error", side_effect=RuntimeError("log broke")),
		):
			self.assertIsNone(dr.plan_courier_route_safe("Employee", PARTY, [BRANCH]))

	def test_no_branch_scope_means_no_rows_never_everything(self):
		with patch.object(dr.frappe, "get_all") as get_all:
			self.assertEqual(dr._hand_rows("Employee", PARTY, []), [])
		get_all.assert_not_called()


class CustomerEtaTests(unittest.TestCase):
	ROW = {
		"name": "SINV-NEAR",
		"custom_courier_party_type": "Employee",
		"custom_courier_party": PARTY,
		"custom_kanban_profile": BRANCH,
	}

	def test_it_answers_from_the_route_when_osrm_and_a_live_fix_exist(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR")], osrm=_osrm_from_haversine):
			eta = dr.eta_for_invoice(self.ROW)
		self.assertEqual(eta["eta_basis"], "live")
		self.assertGreaterEqual(eta["eta_minutes"], 1)
		self.assertTrue(eta["eta_at"].startswith("2026-12-12T19:"))
		self.assertIsNone(eta["eta_window"])

	def test_the_order_second_in_the_route_waits_for_the_first(self):
		with _Env([_row("SINV-FAR"), _row("SINV-NEAR")], osrm=_osrm_from_haversine):
			near = dr.eta_for_invoice(self.ROW)
			far = dr.eta_for_invoice(dict(self.ROW, name="SINV-FAR"))
		self.assertGreater(far["eta_minutes"], near["eta_minutes"])

	def test_straight_line_routes_leave_the_page_on_its_old_behaviour(self):
		with _Env([_row("SINV-NEAR")]):
			self.assertIsNone(dr.eta_for_invoice(self.ROW))

	def test_no_fix_leaves_the_page_on_its_old_behaviour(self):
		with _Env([_row("SINV-NEAR")], fix=None, osrm=_osrm_from_haversine):
			self.assertIsNone(dr.eta_for_invoice(self.ROW))

	def test_an_order_not_on_the_route_falls_back(self):
		with _Env([_row("SINV-FAR")], osrm=_osrm_from_haversine):
			self.assertIsNone(dr.eta_for_invoice(self.ROW))

	def test_tracking_hook_swallows_every_failure(self):
		with patch.object(dr, "eta_for_invoice", side_effect=RuntimeError("boom")):
			self.assertIsNone(tracking._route_eta(self.ROW))
		with patch.object(dr, "eta_for_invoice", return_value=None):
			self.assertIsNone(tracking._route_eta(self.ROW))
		answer = {"eta_minutes": 7, "eta_at": "x", "eta_window": None, "eta_basis": "live"}
		with patch.object(dr, "eta_for_invoice", return_value=answer):
			self.assertEqual(tracking._route_eta(self.ROW), answer)


class SuggestTests(unittest.TestCase):
	INVOICE = _row("SINV-NEW", shipping_address_name="ADDR")

	def _run(self, couriers, hands, fixes):
		"""Rank ``couriers`` given per-party rows and fixes."""
		pins = dict(PINS, **{"SINV-NEW": (30.0800, 31.2357)})
		with (
			patch.object(dr, "_candidate_couriers", return_value=couriers),
			patch.object(dr, "_display_names", return_value={}),
			patch.object(
				dr, "_hand_rows", side_effect=lambda ptype, party, branches: list(hands.get(party, []))
			),
			patch.object(dr, "now_datetime", return_value=NOW),
			patch.object(tracking, "now_datetime", return_value=NOW),
			patch.object(
				tracking, "_destination_pin", side_effect=lambda row: pins.get(row["name"], (None, None))
			),
			patch.object(
				tracking,
				"courier_last_known_position",
				side_effect=lambda branch, party: fixes.get(party, {}),
			),
			patch.object(tracking, "eta_dwell_minutes", return_value=4),
			patch.object(dr.osrm_client, "table", return_value=None),
			patch.object(dr, "_cache_get", return_value=None),
			patch.object(dr, "_cache_set"),
			patch.object(dr, "_branch_pin", return_value=None),
		):
			return dr.suggest_for_invoice(self.INVOICE, BRANCH)

	def test_the_courier_already_heading_that_way_ranks_first(self):
		couriers = [("Employee", "HR-SOUTH"), ("Employee", "HR-NORTH")]
		hands = {
			"HR-NORTH": [_row("SINV-MID")],  # 30.075 -- right next to the new order
			"HR-SOUTH": [_row("SINV-SOUTH")],  # 29.98 -- the other way
		}
		fixes = {
			"HR-NORTH": dict(COURIER_FIX, latitude=30.0500),
			"HR-SOUTH": dict(COURIER_FIX, latitude=30.0444),
		}
		result = self._run(couriers, hands, fixes)
		self.assertEqual([c["party"] for c in result["candidates"]], ["HR-NORTH", "HR-SOUTH"])
		self.assertEqual(result["best"]["party"], "HR-NORTH")
		self.assertLess(result["candidates"][0]["score"], result["candidates"][1]["score"])
		self.assertEqual(result["invoice"], "SINV-NEW")
		self.assertEqual(result["engine"], "haversine")
		best = result["best"]
		self.assertEqual(
			set(best),
			{
				"party_type",
				"party",
				"display_name",
				"stops_in_hand",
				"added_duration_s",
				"added_late_s",
				"insert_position",
				"eta_for_order",
				"new_finish_at",
				"score",
			},
		)
		self.assertEqual(best["stops_in_hand"], 1)
		self.assertTrue(best["eta_for_order"].startswith("2026-12-12T19:"))

	def test_ties_prefer_the_courier_holding_fewer_orders(self):
		couriers = [("Employee", "HR-BUSY"), ("Employee", "HR-FREE")]
		fix = dict(COURIER_FIX, latitude=30.0800)
		result = self._run(
			couriers,
			{"HR-BUSY": [_row("SINV-MID")], "HR-FREE": []},
			{"HR-BUSY": fix, "HR-FREE": fix},
		)
		# Not a strict tie (the busy courier also pays a second handover), but the free
		# courier must be at least as cheap and rank first.
		self.assertEqual(result["best"]["party"], "HR-FREE")

	def test_a_courier_with_no_position_and_nothing_in_hand_cannot_be_ranked(self):
		result = self._run([("Employee", "HR-GHOST")], {}, {})
		self.assertEqual(result["candidates"], [])
		self.assertIsNone(result["best"])
		self.assertIsNone(result["engine"])

	def test_a_courier_with_orders_but_no_fix_is_ranked_without_times(self):
		result = self._run([("Employee", "HR-BLIND")], {"HR-BLIND": [_row("SINV-MID")]}, {})
		candidate = result["candidates"][0]
		self.assertIsNone(candidate["eta_for_order"])
		self.assertIsNone(candidate["new_finish_at"])

	def test_an_order_without_a_pin_cannot_be_ranked(self):
		invoice = dict(self.INVOICE, name="SINV-UNPINNED")
		with (
			patch.object(tracking, "_destination_pin", return_value=(None, None)),
			self.assertRaises(frappe.ValidationError),
		):
			dr.suggest_for_invoice(invoice, BRANCH)


class ApiGateTests(unittest.TestCase):
	def test_only_a_manager_may_reorder_or_reset(self):
		with patch.object(api.frappe, "get_roles", return_value=["Jarz Courier"]):
			with self.assertRaises(frappe.PermissionError):
				api.set_courier_stop_order("Employee", PARTY, '["SINV-NEAR"]')
			with self.assertRaises(frappe.PermissionError):
				api.reset_courier_stop_order("Employee", PARTY)

	def _manager(self, **extra):
		return (
			patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]),
			patch.object(api.access_control, "get_user_pos_profiles", return_value=[BRANCH]),
			patch.object(api.frappe.db, "commit", create=True),
		)

	def test_set_order_parses_the_json_list_and_scopes_to_the_callers_branches(self):
		route = {"stops": [], "manual_order": True}
		a, b, c = self._manager()
		with a, b, c, patch.object(api.delivery_routing, "set_manual_stop_order", return_value=route) as setter:
			result = api.set_courier_stop_order("Employee", PARTY, '["SINV-FAR", "SINV-NEAR"]')
		self.assertEqual(result, {"success": True, "route": route})
		setter.assert_called_once_with("Employee", PARTY, ["SINV-FAR", "SINV-NEAR"], [BRANCH])

	def test_set_order_refuses_an_empty_or_malformed_list(self):
		a, b, c = self._manager()
		with a, b, c:
			for bad in ("[]", "", "not json", '{"a": 1}'):
				with self.assertRaises(frappe.ValidationError, msg=bad):
					api.set_courier_stop_order("Employee", PARTY, bad)

	def test_reset_sends_an_empty_order(self):
		a, b, c = self._manager()
		with a, b, c, patch.object(api.delivery_routing, "set_manual_stop_order", return_value={}) as setter:
			api.reset_courier_stop_order("Employee", PARTY)
		setter.assert_called_once_with("Employee", PARTY, [], [BRANCH])

	def test_a_courier_cannot_read_another_couriers_route(self):
		with patch.object(api.frappe, "get_roles", return_value=["Jarz Courier"]):
			with self.assertRaises(frappe.PermissionError):
				api.get_courier_route("Employee", PARTY)
			with self.assertRaises(frappe.PermissionError):
				api.suggest_courier("SINV-NEW")

	def test_both_spellings_of_the_line_manager_pass_the_gate(self):
		for role in ("jarz line manager", "JARZ line manager", "JARZ Manager", "System Manager"):
			with patch.object(api.frappe, "get_roles", return_value=[role]):
				api._ensure_manager()

	def test_get_courier_route_is_scoped_to_the_callers_branches(self):
		route = {"engine": "haversine", "stops": []}
		with (
			patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]),
			patch.object(api.access_control, "get_user_pos_profiles", return_value=[BRANCH]),
			patch.object(api.delivery_routing, "plan_courier_route", return_value=route) as plan,
		):
			result = api.get_courier_route("Employee", PARTY)
		self.assertEqual(result, {"success": True, "route": route})
		plan.assert_called_once_with("Employee", PARTY, [BRANCH])

	def test_a_bad_party_type_is_refused(self):
		with patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]):
			with self.assertRaises(frappe.ValidationError):
				api.get_courier_route("Customer", PARTY)

	def test_a_planner_error_is_a_failure_envelope_not_a_500(self):
		with (
			patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]),
			patch.object(api.access_control, "get_user_pos_profiles", return_value=[BRANCH]),
			patch.object(api.delivery_routing, "plan_courier_route", side_effect=RuntimeError("boom")),
			patch.object(api.frappe, "log_error"),
		):
			result = api.get_courier_route("Employee", PARTY)
		self.assertFalse(result["success"])

	def test_suggest_courier_wraps_the_ranking(self):
		payload = {"invoice": "SINV-NEW", "engine": "osrm", "candidates": [], "best": None}
		with (
			patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]),
			patch.object(
				api, "_load_invoice", return_value={"name": "SINV-NEW", "custom_kanban_profile": BRANCH}
			),
			patch.object(api.access_control, "ensure_profile_scoped_invoice_access"),
			patch.object(api.access_control, "get_user_pos_profiles", return_value=[BRANCH]),
			patch.object(api.delivery_routing, "suggest_for_invoice", return_value=payload) as suggest,
		):
			result = api.suggest_courier("SINV-NEW")
		self.assertEqual(result, {"success": True, **payload})
		self.assertEqual(suggest.call_args.args[1], BRANCH)

	def test_suggest_courier_refuses_a_branch_the_caller_is_not_in(self):
		with (
			patch.object(api.frappe, "get_roles", return_value=["JARZ Manager"]),
			patch.object(
				api, "_load_invoice", return_value={"name": "SINV-NEW", "custom_kanban_profile": BRANCH}
			),
			patch.object(api.access_control, "ensure_profile_scoped_invoice_access"),
			patch.object(api.access_control, "get_user_pos_profiles", return_value=["Other"]),
		):
			with self.assertRaises(frappe.PermissionError):
				api.suggest_courier("SINV-NEW")


if __name__ == "__main__":
	unittest.main()
