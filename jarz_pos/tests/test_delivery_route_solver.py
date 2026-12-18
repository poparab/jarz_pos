"""Courier route solver tests (pure -- no site, no database, no network).

:mod:`jarz_pos.services.delivery_route_solver` imports no Frappe, so this whole
module runs with plain ``python -m unittest`` on a laptop as well as in CI's
logic gate. The solver is the one part of the feature whose correctness cannot be
read off the output: a route that is merely plausible looks exactly like the
optimal one. So the exact solver is checked against full enumeration on random
instances, and everything else is checked structurally (lateness steers the
order, a lock holds, a tiny gain keeps the old order) rather than against
hard-coded seconds that would only pin today's constants.
"""

from __future__ import annotations

import itertools
import random
import unittest

from jarz_pos.services import delivery_route_solver as solver
from jarz_pos.services.route_planner import CostMatrix, RoutePoint, haversine_matrix

_LAT = 30.0444
_LNG = 31.2357


def _random_problem(
	rng: random.Random, count: int, *, with_origin: bool = True, with_slots: bool = True
) -> solver.RouteProblem:
	"""A random (asymmetric) cost matrix: nothing about it lets a heuristic cheat."""
	nodes = count + (1 if with_origin else 0)
	durations = [[0.0 if i == j else rng.uniform(60, 900) for j in range(nodes)] for i in range(nodes)]
	distances = [[cell * 8 for cell in row] for row in durations]
	offset = 1 if with_origin else 0
	stops = []
	for i in range(count):
		slot_end = rng.uniform(200, 3000) if with_slots and rng.random() < 0.7 else None
		stops.append(solver.SolverStop(key=f"INV-{i:02d}", slot_end_s=slot_end))
	return solver.RouteProblem(
		stops=stops,
		durations_s=durations,
		distances_m=distances,
		stop_nodes=[offset + i for i in range(count)],
		origin_node=0 if with_origin else None,
		dwell_s=240.0,
	)


def _points(*coords: tuple[float, float]) -> list[RoutePoint]:
	return [RoutePoint(key=f"P{i}", lat=lat, lng=lng) for i, (lat, lng) in enumerate(coords)]


def _line_problem(count: int, *, slots: dict[int, float] | None = None) -> solver.RouteProblem:
	"""Origin at 0 and stops at 1..count on a line, one minute per unit, no dwell."""
	nodes = count + 1
	durations = [[abs(i - j) * 60.0 for j in range(nodes)] for i in range(nodes)]
	distances = [[abs(i - j) * 500.0 for j in range(nodes)] for i in range(nodes)]
	slots = slots or {}
	return solver.RouteProblem(
		stops=[solver.SolverStop(key=f"INV-{i:02d}", slot_end_s=slots.get(i)) for i in range(count)],
		durations_s=durations,
		distances_m=distances,
		stop_nodes=[i + 1 for i in range(count)],
		origin_node=0,
		dwell_s=0.0,
	)


class ExactSolverTests(unittest.TestCase):
	def test_exact_equals_brute_force_on_random_instances(self):
		rng = random.Random(20261212)
		for trial in range(60):
			count = rng.randint(1, 6)
			problem = _random_problem(
				rng, count, with_origin=rng.random() < 0.8, with_slots=rng.random() < 0.8
			)
			order = solver.solve(problem)
			best_cost, _ = solver.brute_force_best(problem)
			self.assertAlmostEqual(
				solver.objective(problem, order), best_cost, places=6, msg=f"trial {trial}"
			)
			self.assertEqual(sorted(order), list(range(count)))

	def test_exact_matches_enumeration_up_to_eight_stops(self):
		rng = random.Random(8)
		problem = _random_problem(rng, 8)
		order = solver.solve(problem)
		best_cost, _ = solver.brute_force_best(problem)
		self.assertAlmostEqual(solver.objective(problem, order), best_cost, places=6)

	def test_it_is_not_nearest_first(self):
		# Origin 0, stops at +1.0, -1.1 and +3.0 (a minute per unit). Nearest-first
		# takes +1.0, then +3.0 (2.0 away beats 2.1), then doubles back to -1.1:
		# 1 + 2 + 4.1 = 7.1 units. The optimum clears the short arm first:
		# -1.1, +1.0, +3.0 = 1.1 + 2.1 + 2 = 5.2 units.
		positions = [0.0, 1.0, -1.1, 3.0]
		durations = [[abs(a - b) * 60.0 for b in positions] for a in positions]
		problem = solver.RouteProblem(
			stops=[solver.SolverStop(key=f"INV-{i}") for i in range(3)],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[1, 2, 3],
			origin_node=0,
		)
		order = solver.solve(problem)
		self.assertEqual(order, [1, 0, 2])
		self.assertAlmostEqual(solver.objective(problem, order), 5.2 * 60.0)
		nearest_first = [0, 2, 1]
		self.assertAlmostEqual(solver.objective(problem, nearest_first), 7.1 * 60.0)

	def test_ties_break_by_stop_key_and_are_deterministic(self):
		# Two stops at the same spot: either order costs the same.
		durations = [[0.0, 100.0, 100.0], [100.0, 0.0, 0.0], [100.0, 0.0, 0.0]]
		problem = solver.RouteProblem(
			stops=[solver.SolverStop(key="B"), solver.SolverStop(key="A")],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[1, 2],
			origin_node=0,
		)
		first = solver.solve(problem)
		self.assertEqual([problem.stops[i].key for i in first], ["A", "B"])
		self.assertEqual(first, solver.solve(problem))

	def test_no_stops_and_one_stop(self):
		self.assertEqual(solver.solve(_line_problem(0)), [])
		self.assertEqual(solver.solve(_line_problem(1)), [0])

	def test_no_origin_is_the_best_open_path_over_the_stops_alone(self):
		# Stops on a line, no origin: the best open path walks the line end to end
		# (cost count-1 units), never zig-zags.
		count = 5
		durations = [[abs(i - j) * 60.0 for j in range(count)] for i in range(count)]
		problem = solver.RouteProblem(
			stops=[solver.SolverStop(key=f"INV-{i}") for i in (3, 0, 4, 1, 2)],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[3, 0, 4, 1, 2],
			origin_node=None,
		)
		order = solver.solve(problem)
		self.assertAlmostEqual(solver.objective(problem, order), (count - 1) * 60.0)
		nodes = [problem.stop_nodes[i] for i in order]
		self.assertIn(nodes, ([0, 1, 2, 3, 4], [4, 3, 2, 1, 0]))
		self.assertEqual(solver.evaluate(problem, order).arrivals_s[0], 0.0)


class LatenessTests(unittest.TestCase):
	def test_without_slots_the_near_stop_goes_first(self):
		problem = _line_problem(2)  # stop 0 at +1, stop 1 at +2
		self.assertEqual(solver.solve(problem), [0, 1])

	@staticmethod
	def _two_sided(far_slot_end: float) -> solver.RouteProblem:
		"""Origin at 0, stop A one minute behind it, stop B two minutes ahead (``far_slot_end`` for B).

		A first: A at 60 s, B at 60 + 180 = 240 s (240 s of driving).
		B first: B at 120 s, A at 120 + 180 = 300 s (300 s of driving: 60 s more).
		"""
		positions = [0.0, -1.0, 2.0]
		durations = [[abs(a - b) * 60.0 for b in positions] for a in positions]
		return solver.RouteProblem(
			stops=[solver.SolverStop(key="A"), solver.SolverStop(key="B", slot_end_s=far_slot_end)],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[1, 2],
			origin_node=0,
		)

	def test_a_tight_slot_pulls_the_far_stop_forward(self):
		problem = self._two_sided(130.0)
		order = solver.solve(problem)
		self.assertEqual(order, [1, 0])
		self.assertEqual(solver.evaluate(problem, order).late_s, 0.0)
		# Without the slot the near stop wins.
		self.assertEqual(solver.solve(self._two_sided(None)), [0, 1])

	def test_a_slotted_stop_goes_before_an_unslotted_one_even_off_the_way(self):
		# Owner's rule 2026-12-18: earlier slots first, and "no slot" is the latest.
		# Near-first would be 60 s faster and only 10 s late; the slot still wins.
		for slot_end in (230.0, 210.0, 10_000.0):
			problem = self._two_sided(slot_end)
			order = solver.solve(problem)
			self.assertEqual(order, [1, 0], slot_end)
			self.assertAlmostEqual(solver.objective(problem, order), solver.brute_force_best(problem)[0])

	def test_lateness_is_still_weighted_three_to_one_inside_one_slot(self):
		"""Same slot for both: the objective decides, as before the slot rule."""
		positions = [0.0, -1.0, 2.0]
		durations = [[abs(a - b) * 60.0 for b in positions] for a in positions]

		def problem(slot_end):
			return solver.RouteProblem(
				stops=[solver.SolverStop(key="A", slot_end_s=slot_end), solver.SolverStop(key="B", slot_end_s=slot_end)],
				durations_s=durations,
				distances_m=durations,
				stop_nodes=[1, 2],
				origin_node=0,
			)

		for slot_end in (50.0, 150.0, 230.0, 1000.0):
			p = problem(slot_end)
			self.assertAlmostEqual(
				solver.objective(p, solver.solve(p)), solver.brute_force_best(p)[0], msg=str(slot_end)
			)
		# Plenty of time: the shorter round (near stop first) wins.
		self.assertEqual(solver.solve(problem(1000.0)), [0, 1])

	def test_stops_without_a_slot_add_no_lateness(self):
		problem = _line_problem(3)
		evaluation = solver.evaluate(problem, [0, 1, 2])
		self.assertEqual(evaluation.late_s, 0.0)
		self.assertEqual(evaluation.late_by_s, [0.0, 0.0, 0.0])

	def test_evaluate_reports_arrivals_legs_and_lateness(self):
		problem = _line_problem(2, slots={0: 30.0})
		evaluation = solver.evaluate(problem, [0, 1])
		self.assertEqual(evaluation.arrivals_s, [60.0, 120.0])
		self.assertEqual(evaluation.leg_duration_s, [60.0, 60.0])
		self.assertEqual(evaluation.leg_distance_m, [500.0, 500.0])
		self.assertEqual(evaluation.late_by_s, [30.0, 0.0])
		self.assertEqual(evaluation.total_s, 120.0)
		self.assertEqual(evaluation.objective, 120.0 + solver.LATE_WEIGHT * 30.0)

	def test_dwell_is_charged_at_every_stop(self):
		problem = _line_problem(2)
		problem.dwell_s = 240.0
		evaluation = solver.evaluate(problem, [0, 1])
		# arrive 60, dwell 240, drive 60 -> arrive 360, dwell 240 -> done at 600.
		self.assertEqual(evaluation.arrivals_s, [60.0, 360.0])
		self.assertEqual(evaluation.total_s, 600.0)


class SlotOrderTests(unittest.TestCase):
	"""Earlier slots always first (owner, 2026-12-18)."""

	def _problem(self, slots, xs):
		positions = [0.0] + xs
		durations = [[abs(a - b) * 60.0 for b in positions] for a in positions]
		return solver.RouteProblem(
			stops=[solver.SolverStop(key=f"S{i}", slot_end_s=s) for i, s in enumerate(slots)],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[i + 1 for i in range(len(slots))],
			origin_node=0,
		)

	def test_a_later_slot_on_the_way_waits_for_the_earlier_slot(self):
		# S0 (8 PM slot) sits right next to the origin, S1/S2 (6:30 PM) are far out.
		problem = self._problem([5400.0, 3600.0, 3600.0], [1.0, 20.0, 25.0])
		order = solver.solve(problem)
		self.assertEqual(order[-1], 0)
		self.assertTrue(solver.respects_slot_order(problem, order))

	def test_inside_a_slot_the_fastest_round_wins(self):
		problem = self._problem([3600.0, 3600.0, 3600.0], [3.0, 1.0, 2.0])
		self.assertEqual(solver.solve(problem), [1, 2, 0])

	def test_no_slot_goes_last(self):
		problem = self._problem([None, 3600.0], [1.0, 9.0])
		self.assertEqual(solver.solve(problem), [1, 0])

	def test_the_heuristic_path_keeps_slot_order_too(self):
		rng = random.Random(5)
		problem = _random_problem(rng, 14)
		self.assertTrue(solver.respects_slot_order(problem, solver.solve(problem)))

	def test_a_remembered_order_that_breaks_slot_order_is_dropped(self):
		problem = self._problem([5400.0, 3600.0], [1.0, 20.0])
		candidate = solver.solve(problem)
		order, kept = solver.stabilise(problem, candidate, ["S0", "S1"])
		self.assertEqual(order, candidate)
		self.assertFalse(kept)

	def test_locked_stops_are_exempt(self):
		problem = self._problem([5400.0, 3600.0], [1.0, 20.0])
		problem.stops[0] = solver.SolverStop(key="S0", slot_end_s=5400.0, locked=True)
		self.assertEqual(solver.solve(problem), [0, 1])
		self.assertTrue(solver.respects_slot_order(problem, [0, 1]))


class LockTests(unittest.TestCase):
	def test_a_locked_stop_stays_first_even_when_it_is_the_worst_choice(self):
		# The locked stop is the far one; free optimum would take it last.
		problem = _line_problem(3)
		problem.stops[2] = solver.SolverStop(key="INV-02", locked=True)
		order = solver.solve(problem)
		self.assertEqual(order[0], 2)
		self.assertEqual(sorted(order), [0, 1, 2])

	def test_a_lock_holds_in_the_heuristic_path_too(self):
		rng = random.Random(3)
		problem = _random_problem(rng, 11)
		problem.stops[7] = solver.SolverStop(
			key="INV-07", slot_end_s=problem.stops[7].slot_end_s, locked=True
		)
		order = solver.solve(problem)
		self.assertEqual(order[0], 7)
		self.assertEqual(sorted(order), list(range(11)))

	def test_exact_with_a_lock_equals_enumeration_of_the_free_stops(self):
		rng = random.Random(11)
		for _ in range(20):
			problem = _random_problem(rng, 5)
			locked = rng.randrange(5)
			stop = problem.stops[locked]
			problem.stops[locked] = solver.SolverStop(key=stop.key, slot_end_s=stop.slot_end_s, locked=True)
			order = solver.solve(problem)
			self.assertEqual(order[0], locked)
			best_cost, _ = solver.brute_force_best(problem)
			self.assertAlmostEqual(solver.objective(problem, order), best_cost, places=6)


class HeuristicTests(unittest.TestCase):
	def test_above_eight_stops_it_finds_the_line_optimum(self):
		count = 12
		problem = _line_problem(count)
		# Shuffle the stops so today's list order is bad.
		shuffled = list(range(count))
		random.Random(5).shuffle(shuffled)
		problem.stops = [solver.SolverStop(key=f"INV-{i:02d}") for i in shuffled]
		problem.stop_nodes = [i + 1 for i in shuffled]
		order = solver.solve(problem)
		self.assertAlmostEqual(solver.objective(problem, order), count * 60.0)

	def test_heuristic_is_deterministic_and_beats_the_list_order(self):
		rng = random.Random(99)
		problem = _random_problem(rng, 14)
		first = solver.solve(problem)
		second = solver.solve(problem)
		self.assertEqual(first, second)
		self.assertLessEqual(
			solver.objective(problem, first), solver.objective(problem, list(range(14))) + 1e-6
		)
		self.assertEqual(sorted(first), list(range(14)))

	def test_heuristic_prices_lateness(self):
		# 10 stops on a line; the farthest has a tight slot. The result must not
		# leave it late when an on-time order exists (far-first is on time).
		problem = _line_problem(10, slots={9: 650.0})
		order = solver.solve(problem)
		self.assertEqual(solver.evaluate(problem, order).late_s, 0.0)

	def test_too_many_stops_is_refused(self):
		problem = _line_problem(solver.MAX_ROUTE_STOPS + 1)
		with self.assertRaises(ValueError):
			solver.solve(problem)


class HysteresisTests(unittest.TestCase):
	def _problem(self, bc_gap: float) -> solver.RouteProblem:
		"""Origin, then B and C at slightly different distances; order B,C vs C,B differs by ``bc_gap``."""
		durations = [
			[0.0, 100.0, 100.0 + bc_gap],
			[100.0, 0.0, 300.0],
			[100.0 + bc_gap, 300.0, 0.0],
		]
		return solver.RouteProblem(
			stops=[solver.SolverStop(key="B"), solver.SolverStop(key="C")],
			durations_s=durations,
			distances_m=durations,
			stop_nodes=[1, 2],
			origin_node=0,
		)

	def test_a_tiny_gain_keeps_the_previous_order(self):
		problem = self._problem(20.0)
		candidate = solver.solve(problem)  # B then C: the cheaper
		self.assertEqual(candidate, [0, 1])
		order, kept = solver.stabilise(problem, candidate, ["C", "B"])
		self.assertTrue(kept)
		self.assertEqual(order, [1, 0])

	def test_a_big_gain_switches(self):
		problem = self._problem(0.0)
		problem.durations_s[0][2] = 100.0
		# C,B costs 100 + 300; B,C costs 100 + 300: equal -- make B,C clearly better.
		problem.durations_s[2][1] = 900.0
		problem.durations_s[1][2] = 300.0
		candidate = solver.solve(problem)
		self.assertEqual(candidate, [0, 1])
		order, kept = solver.stabilise(problem, candidate, ["C", "B"])
		self.assertFalse(kept)
		self.assertEqual(order, [0, 1])

	def test_a_changed_stop_set_ignores_the_memory(self):
		problem = self._problem(20.0)
		candidate = solver.solve(problem)
		order, kept = solver.stabilise(problem, candidate, ["C", "B", "GONE"])
		self.assertFalse(kept)
		self.assertEqual(order, candidate)
		order, kept = solver.stabilise(problem, candidate, ["C"])
		self.assertFalse(kept)

	def test_no_memory_returns_the_candidate(self):
		problem = self._problem(20.0)
		self.assertEqual(solver.stabilise(problem, [0, 1], None), ([0, 1], False))
		self.assertEqual(solver.stabilise(problem, [0, 1], []), ([0, 1], False))

	def test_the_previous_order_keeps_the_locked_stop_first(self):
		problem = self._problem(20.0)
		problem.stops[1] = solver.SolverStop(key="C", locked=True)
		self.assertEqual(solver.order_from_keys(problem, ["B", "C"]), [1, 0])

	def test_threshold_is_the_larger_of_120s_and_five_percent(self):
		# A 4000 s route: 5% is 200 s, so a 150 s gain stays put but a 250 s one moves.
		self.assertEqual(max(solver.HYSTERESIS_MIN_GAIN_S, solver.HYSTERESIS_MIN_GAIN_PCT * 4000), 200.0)
		for gain, expect_kept in ((150.0, True), (250.0, False)):
			durations = [[0.0, 2000.0, 2000.0], [2000.0, 0.0, 2000.0], [2000.0, 2000.0, 0.0]]
			durations[0][1] = 2000.0 - gain  # reaching B first is `gain` cheaper
			problem = solver.RouteProblem(
				stops=[solver.SolverStop(key="B"), solver.SolverStop(key="C")],
				durations_s=durations,
				distances_m=durations,
				stop_nodes=[1, 2],
				origin_node=0,
			)
			candidate = solver.solve(problem)
			self.assertEqual(candidate, [0, 1])
			_, kept = solver.stabilise(problem, candidate, ["C", "B"])
			self.assertEqual(kept, expect_kept, msg=f"gain {gain}")


class MatrixTests(unittest.TestCase):
	POINTS = _points((_LAT, _LNG), (_LAT + 0.01, _LNG), (_LAT + 0.02, _LNG + 0.01))

	def _osrm_matrix(self, size: int) -> CostMatrix:
		return CostMatrix(
			distances_m=[[0.0 if i == j else 1000.0 for j in range(size)] for i in range(size)],
			durations_s=[[0.0 if i == j else 100.0 for j in range(size)] for i in range(size)],
			engine="osrm",
		)

	def test_no_provider_is_the_haversine_estimate_unscaled(self):
		matrix = solver.build_scaled_matrix(self.POINTS, None)
		self.assertEqual(matrix.engine, "haversine")
		plain = haversine_matrix(self.POINTS)
		self.assertEqual(matrix.durations_s, plain.durations_s)

	def test_a_failing_provider_falls_back_to_haversine_and_says_so(self):
		def boom(points):
			raise RuntimeError("OSRM is down")

		matrix = solver.build_scaled_matrix(self.POINTS, boom)
		self.assertEqual(matrix.engine, "haversine")
		self.assertIn("RuntimeError", matrix.note)

	def test_a_provider_with_no_answer_falls_back(self):
		matrix = solver.build_scaled_matrix(self.POINTS, lambda points: None)
		self.assertEqual(matrix.engine, "haversine")
		self.assertTrue(matrix.note)

	def test_a_wrong_sized_matrix_is_rejected(self):
		matrix = solver.build_scaled_matrix(self.POINTS, lambda points: self._osrm_matrix(2))
		self.assertEqual(matrix.engine, "haversine")

	def test_osrm_durations_get_the_traffic_factor_and_distances_do_not(self):
		matrix = solver.build_scaled_matrix(self.POINTS, lambda points: self._osrm_matrix(3))
		self.assertEqual(matrix.engine, "osrm")
		self.assertAlmostEqual(matrix.durations_s[0][1], 100.0 * solver.TRAFFIC_FACTOR)
		self.assertEqual(matrix.distances_m[0][1], 1000.0)
		self.assertEqual(matrix.durations_s[1][1], 0.0)

	def test_compute_plan_works_on_the_haversine_fallback(self):
		origin = RoutePoint(key="courier", lat=_LAT, lng=_LNG)
		near = RoutePoint(key="NEAR", lat=_LAT + 0.005, lng=_LNG)
		far = RoutePoint(key="FAR", lat=_LAT + 0.05, lng=_LNG)
		result = solver.compute_plan(origin, [(far, None, False), (near, None, False)], dwell_s=240.0)
		self.assertEqual(result.engine, "haversine")
		self.assertEqual(result.keys, ["NEAR", "FAR"])
		self.assertGreaterEqual(result.saving_s, 0.0)
		self.assertGreater(result.current.total_s, result.best.total_s)
		self.assertAlmostEqual(result.saving_s, result.current.total_s - result.best.total_s)


class PlanTests(unittest.TestCase):
	def test_saving_is_zero_when_today_s_order_is_already_best(self):
		origin = RoutePoint(key="courier", lat=_LAT, lng=_LNG)
		stops = [
			(RoutePoint(key="A", lat=_LAT + 0.005, lng=_LNG), None, False),
			(RoutePoint(key="B", lat=_LAT + 0.05, lng=_LNG), None, False),
		]
		result = solver.compute_plan(origin, stops, dwell_s=0.0)
		self.assertEqual(result.keys, ["A", "B"])
		self.assertEqual(result.saving_s, 0.0)

	def test_a_locked_first_stop_is_honoured_end_to_end(self):
		origin = RoutePoint(key="courier", lat=_LAT, lng=_LNG)
		stops = [
			(RoutePoint(key="NEAR", lat=_LAT + 0.005, lng=_LNG), None, False),
			(RoutePoint(key="FAR", lat=_LAT + 0.05, lng=_LNG), None, True),
		]
		result = solver.compute_plan(origin, stops, dwell_s=0.0)
		self.assertEqual(result.keys, ["FAR", "NEAR"])

	def test_previous_keys_are_threaded_through_hysteresis(self):
		origin = RoutePoint(key="courier", lat=_LAT, lng=_LNG)
		a = RoutePoint(key="A", lat=_LAT + 0.0100, lng=_LNG)
		b = RoutePoint(key="B", lat=_LAT + 0.0101, lng=_LNG)  # a few metres from A
		stops = [(a, None, False), (b, None, False)]
		fresh = solver.compute_plan(origin, stops, dwell_s=0.0)
		other = ["B", "A"] if fresh.keys == ["A", "B"] else ["A", "B"]
		kept = solver.compute_plan(origin, stops, dwell_s=0.0, previous_keys=other)
		self.assertTrue(kept.kept_previous)
		self.assertEqual(kept.keys, other)


class InsertionTests(unittest.TestCase):
	def _stop(self, key: str, north_km: float, east_km: float = 0.0, slot_end_s=None, locked=False):
		return (
			RoutePoint(key=key, lat=_LAT + north_km / 111.0, lng=_LNG + east_km / 96.0),
			slot_end_s,
			locked,
		)

	def test_the_courier_already_heading_that_way_ranks_cheaper(self):
		new = (RoutePoint(key="NEW", lat=_LAT + 6 / 111.0, lng=_LNG), None)
		# Courier 1 is at the origin with a stop 5 km north: the new stop is on the way.
		near_origin = RoutePoint(key="c1", lat=_LAT, lng=_LNG)
		on_the_way = [self._stop("N5", 5.0)]
		# Courier 2 is 8 km south of there with a stop further south: the new stop is a detour.
		far_origin = RoutePoint(key="c2", lat=_LAT - 8 / 111.0, lng=_LNG)
		wrong_way = [self._stop("S12", -12.0)]

		first = solver.compute_insertion(near_origin, on_the_way, ["N5"], new, dwell_s=240.0)
		second = solver.compute_insertion(far_origin, wrong_way, ["S12"], new, dwell_s=240.0)
		self.assertLess(first.score, second.score)
		self.assertEqual(first.insert_position, 2)  # 6 km north is beyond the 5 km stop
		self.assertGreater(second.added_duration_s, first.added_duration_s)

	def test_an_empty_courier_costs_the_drive_plus_a_handover(self):
		origin = RoutePoint(key="c", lat=_LAT, lng=_LNG)
		new = (RoutePoint(key="NEW", lat=_LAT + 0.02, lng=_LNG), None)
		result = solver.compute_insertion(origin, [], [], new, dwell_s=240.0)
		self.assertEqual(result.insert_position, 1)
		self.assertEqual(result.before.total_s, 0.0)
		self.assertAlmostEqual(result.added_duration_s, result.after.drive_s + 240.0)
		self.assertAlmostEqual(result.new_stop_arrival_s, result.after.drive_s)
		self.assertEqual(result.added_late_s, 0.0)

	def test_lateness_for_the_whole_route_is_priced_in_the_score(self):
		origin = RoutePoint(key="c", lat=_LAT, lng=_LNG)
		held = [self._stop("HELD", 2.0, slot_end_s=1500.0)]
		# A new stop 10 km away with no slot: taking it BEFORE HELD would make HELD late,
		# so the insertion goes after and costs only time.
		new = (RoutePoint(key="NEW", lat=_LAT + 10 / 111.0, lng=_LNG), None)
		result = solver.compute_insertion(origin, held, ["HELD"], new, dwell_s=240.0)
		self.assertEqual(result.added_late_s, 0.0)
		self.assertAlmostEqual(result.score, result.added_duration_s)
		# Now the new stop itself arrives late wherever it goes (slot already past).
		late_new = (RoutePoint(key="NEW", lat=_LAT + 10 / 111.0, lng=_LNG), 60.0)
		result = solver.compute_insertion(origin, held, ["HELD"], late_new, dwell_s=240.0)
		self.assertGreater(result.added_late_s, 0.0)
		self.assertAlmostEqual(
			result.score, result.added_duration_s + solver.LATE_WEIGHT * result.added_late_s
		)

	def test_insertion_never_displaces_a_locked_first_stop(self):
		origin = RoutePoint(key="c", lat=_LAT, lng=_LNG)
		held = [self._stop("LOCKED", 8.0, locked=True), self._stop("OTHER", 1.0)]
		new = (RoutePoint(key="NEW", lat=_LAT + 0.5 / 111.0, lng=_LNG), None)
		result = solver.compute_insertion(origin, held, ["LOCKED", "OTHER"], new, dwell_s=0.0)
		self.assertGreaterEqual(result.insert_position, 2)
		self.assertEqual(result.after.order[0], 0)

	def test_a_big_hand_is_inserted_without_a_full_reoptimisation(self):
		origin = RoutePoint(key="c", lat=_LAT, lng=_LNG)
		held = [self._stop(f"H{i:02d}", i * 0.7) for i in range(10)]
		keys = [stop[0].key for stop in held]
		new = (RoutePoint(key="NEW", lat=_LAT + 3.1 / 111.0, lng=_LNG), None)
		result = solver.compute_insertion(origin, held, keys, new, dwell_s=0.0)
		self.assertEqual(len(result.after.order), 11)
		self.assertGreaterEqual(result.added_duration_s, -1e-6)

	def test_without_an_origin_the_new_stop_still_ranks(self):
		held = [self._stop("A", 0.0), self._stop("B", 3.0)]
		new = (RoutePoint(key="NEW", lat=_LAT + 3.2 / 111.0, lng=_LNG), None)
		result = solver.compute_insertion(None, held, ["A", "B"], new, dwell_s=0.0)
		self.assertEqual(result.insert_position, 3)

	def test_exact_reoptimisation_can_beat_pure_insertion(self):
		# Base order A,B is deliberately poor; with the new stop the exact solver
		# is allowed to reorder, so the result is never worse than best insertion.
		origin = RoutePoint(key="c", lat=_LAT, lng=_LNG)
		held = [self._stop("A", 6.0), self._stop("B", 1.0)]
		new = (RoutePoint(key="NEW", lat=_LAT + 3.0 / 111.0, lng=_LNG), None)
		result = solver.compute_insertion(origin, held, ["A", "B"], new, dwell_s=0.0)
		best = float("inf")
		points = [origin, *[p for p, _, _ in held], new[0]]
		matrix = solver.build_scaled_matrix(points, None)
		problem = solver.RouteProblem(
			stops=[solver.SolverStop("A"), solver.SolverStop("B"), solver.SolverStop("NEW")],
			durations_s=matrix.durations_s,
			distances_m=matrix.distances_m,
			stop_nodes=[1, 2, 3],
			origin_node=0,
		)
		for perm in itertools.permutations(range(3)):
			best = min(best, solver.objective(problem, perm))
		self.assertAlmostEqual(result.after.objective, best, places=4)


if __name__ == "__main__":
	unittest.main()
