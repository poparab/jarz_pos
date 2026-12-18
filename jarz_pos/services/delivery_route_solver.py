"""Order a courier's orders in hand into the cheapest round -- the pure half.

``services/delivery_routing.py`` is the Frappe-facing planner (it reads the
invoices, the courier's live fix, the settings and Redis). This module is what
it calls to do the actual thinking, and like :mod:`jarz_pos.services.route_planner`
it imports no Frappe: everything arrives as plain values, so the whole solver
unit-tests on a laptop with no site.

What is optimised
-----------------
An *open path* from where the courier is now (no return to the branch), over the
stops they hold, minimising::

    total time  +  LATE_WEIGHT * sum(lateness past each order's slot end)

``total time`` is driving plus the handover (dwell) at every stop. Lateness of a
stop is how far its arrival passes the end of its delivery slot; an order with no
slot adds no lateness term. A weight of 3 means a minute late costs as much as
three minutes of extra driving, which is the owner's priority order: a late
customer is worse than a longer round.

This is deliberately *not* nearest-first. 1-2-3 against 3-2-1 is a question about
the whole round, and a greedy chain gets it wrong exactly when the stops sit on
two sides of the origin.

How it solves
-------------
* up to :data:`EXACT_MAX_STOPS` free stops: exact, depth-first with a lower-bound
  cut (partial time and partial lateness only ever grow), so the optimum is
  certain and ties break deterministically by stop key;
* above that: several seeds (nearest-neighbour, today's list order, slot-end
  order) each polished by 2-opt and Or-opt on the *full* objective, best seed
  wins. No randomness anywhere -- the same inputs give the same route, which is
  what makes the hysteresis below meaningful.

Locked stops
------------
A stop whose delivery leg is open (the courier tapped "Start delivery") is
already being driven to, and a stop a manager placed by hand is where the manager
wants it. Both are fixed at the front, in the order given, and every move
permutes only the free stops behind them.

Earlier slots first
-------------------
The owner's rule (2026-12-18): a customer with an earlier delivery slot is always
visited before one with a later slot, even when the later one is on the way and
nobody would be late. The free stops are therefore solved slot group by slot
group (:func:`slot_groups`): every stop whose slot ends first, then the next
slot, ..., stops without a slot last. Inside one group the objective above
decides, so two customers of the same slot are still ordered by the fastest
round.

Hysteresis
----------
A route that reshuffles while the courier drives gets ignored. :func:`stabilise`
keeps the previously recommended order unless the new optimum beats it by more
than ``max(HYSTERESIS_MIN_GAIN_S, HYSTERESIS_MIN_GAIN_PCT * old objective)``, or
the stop set changed.

Units: metres and seconds. Time zero is "now"; slot ends are seconds after it
(negative when the slot has already closed).
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from jarz_pos.services.route_planner import CostMatrix, RoutePoint, build_matrix

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: One second late costs this many seconds of driving.
LATE_WEIGHT = 3.0

#: Free stops up to this many are solved exactly (8! = 40,320 leaves, cut hard
#: by the lower bound in practice).
EXACT_MAX_STOPS = 8

#: A courier holding more than this is not a normal run; the planner refuses
#: rather than burn a request on it (the caller treats a refusal as "no route").
MAX_ROUTE_STOPS = 30

#: OSRM answers free-flow times and Cairo is not free-flow. Applied to OSRM
#: durations only. ``tracking.py`` has no traffic factor of its own, so this is
#: the tunable: 1.35 matches ``route_planner.DEFAULT_ROAD_FACTOR``'s reading of
#: a dense city. The haversine fallback is NOT scaled: its 22 km/h door-to-door
#: speed already includes traffic and parking, and scaling it again would
#: double count.
TRAFFIC_FACTOR = 1.35

#: Hysteresis: keep the previous order unless the new one is better by more than
#: this many seconds *and* more than this share of the previous objective.
HYSTERESIS_MIN_GAIN_S = 120.0
HYSTERESIS_MIN_GAIN_PCT = 0.05

#: Cap on objective evaluations spent polishing seeds (keeps a 30-stop worst
#: case to well under a second).
_MAX_LOCAL_EVALS = 60000

_EPS = 1e-9


# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SolverStop:
	"""One stop. ``key`` is the invoice name and the deterministic tie-breaker."""

	key: str
	slot_end_s: float | None = None
	locked: bool = False


@dataclass
class RouteProblem:
	"""Stops plus the node matrix they index into.

	``stop_nodes[i]`` is the matrix row of ``stops[i]``; ``origin_node`` is the
	courier's row, or ``None`` when the position is unknown -- then the first stop
	is reached at time zero (a free start) and the order is the best open path
	over the stops alone.
	"""

	stops: list[SolverStop]
	durations_s: list[list[float]]
	distances_m: list[list[float]]
	stop_nodes: list[int]
	origin_node: int | None
	dwell_s: float = 0.0
	late_weight: float = LATE_WEIGHT


@dataclass
class Evaluation:
	"""A costed order. ``arrivals_s`` etc. are per position, in visiting order."""

	order: list[int]
	total_s: float = 0.0
	drive_s: float = 0.0
	distance_m: float = 0.0
	late_s: float = 0.0
	objective: float = 0.0
	arrivals_s: list[float] = field(default_factory=list)
	leg_distance_m: list[float] = field(default_factory=list)
	leg_duration_s: list[float] = field(default_factory=list)
	late_by_s: list[float] = field(default_factory=list)


@dataclass
class PlanResult:
	"""What :func:`compute_plan` returns."""

	keys: list[str]
	best: Evaluation
	current: Evaluation
	engine: str
	note: str | None
	kept_previous: bool

	@property
	def saving_s(self) -> float:
		return max(0.0, self.current.total_s - self.best.total_s)


@dataclass
class InsertionResult:
	"""What :func:`compute_insertion` returns for one candidate courier."""

	engine: str
	note: str | None
	insert_position: int
	before: Evaluation
	after: Evaluation
	new_stop_arrival_s: float
	added_duration_s: float
	added_late_s: float
	score: float


# ---------------------------------------------------------------------------
# Matrix
# ---------------------------------------------------------------------------


def build_scaled_matrix(
	points: Sequence[RoutePoint],
	osrm_provider: Callable[[Sequence[RoutePoint]], CostMatrix | None] | None,
	traffic_factor: float = TRAFFIC_FACTOR,
) -> CostMatrix:
	"""OSRM -> haversine ladder, with the traffic factor applied to OSRM only."""
	matrix = build_matrix(points, osrm_provider=osrm_provider)
	factor = max(1.0, float(traffic_factor or 1.0))
	if matrix.engine == "osrm" and factor != 1.0:
		matrix = CostMatrix(
			distances_m=matrix.distances_m,
			durations_s=[[cell * factor for cell in row] for row in matrix.durations_s],
			engine=matrix.engine,
			note=matrix.note,
		)
	return matrix


# ---------------------------------------------------------------------------
# Costing
# ---------------------------------------------------------------------------


def _drive(problem: RouteProblem, prev_node: int | None, stop_index: int) -> float:
	if prev_node is None:
		return 0.0
	return problem.durations_s[prev_node][problem.stop_nodes[stop_index]]


def objective(problem: RouteProblem, order: Sequence[int]) -> float:
	"""Time + weighted lateness of ``order`` (any subset of the stops, in visiting order)."""
	t = 0.0
	late = 0.0
	prev = problem.origin_node
	for idx in order:
		node = problem.stop_nodes[idx]
		if prev is not None:
			t += problem.durations_s[prev][node]
		slot_end = problem.stops[idx].slot_end_s
		if slot_end is not None and t > slot_end:
			late += t - slot_end
		t += problem.dwell_s
		prev = node
	return t + problem.late_weight * late


def evaluate(problem: RouteProblem, order: Sequence[int]) -> Evaluation:
	"""Full timeline of ``order``: arrivals, legs, lateness, totals."""
	result = Evaluation(order=list(order))
	t = 0.0
	prev = problem.origin_node
	for idx in order:
		node = problem.stop_nodes[idx]
		if prev is not None:
			leg_s = problem.durations_s[prev][node]
			leg_m = problem.distances_m[prev][node]
		else:
			leg_s = leg_m = 0.0
		t += leg_s
		result.drive_s += leg_s
		result.distance_m += leg_m
		result.arrivals_s.append(t)
		result.leg_duration_s.append(leg_s)
		result.leg_distance_m.append(leg_m)
		slot_end = problem.stops[idx].slot_end_s
		late = max(0.0, t - slot_end) if slot_end is not None else 0.0
		result.late_by_s.append(late)
		result.late_s += late
		t += problem.dwell_s
		prev = node
	result.total_s = t
	result.objective = t + problem.late_weight * result.late_s
	return result


# ---------------------------------------------------------------------------
# Solver
# ---------------------------------------------------------------------------


def _split(problem: RouteProblem) -> tuple[list[int], list[int]]:
	"""``(locked prefix, free stops)`` as stop indices, prefix in list order."""
	prefix = [i for i, s in enumerate(problem.stops) if s.locked]
	free = [i for i, s in enumerate(problem.stops) if not s.locked]
	return prefix, free


def _prefix_state(problem: RouteProblem, prefix: Sequence[int]) -> tuple[float, float, int | None]:
	"""Clock, weighted lateness and position after driving the locked prefix."""
	t = 0.0
	late = 0.0
	prev = problem.origin_node
	for idx in prefix:
		node = problem.stop_nodes[idx]
		if prev is not None:
			t += problem.durations_s[prev][node]
		slot_end = problem.stops[idx].slot_end_s
		if slot_end is not None and t > slot_end:
			late += t - slot_end
		t += problem.dwell_s
		prev = node
	return t, late, prev


def solve_exact(problem: RouteProblem, prefix: Sequence[int], free: Sequence[int]) -> list[int]:
	"""The optimal order, by depth-first search with a lower-bound cut.

	Iterates stops in key order and accepts only a strictly better leaf, so among
	equal-cost orders the lexicographically smallest key sequence wins.
	"""
	ordered_free = sorted(free, key=lambda i: problem.stops[i].key)
	t0, late0, prev0 = _prefix_state(problem, prefix)
	weight = problem.late_weight
	best_cost = float("inf")
	best_seq: list[int] = list(ordered_free)

	def dfs(prev: int | None, t: float, late: float, remaining: list[int], seq: list[int]) -> None:
		nonlocal best_cost, best_seq
		cost = t + weight * late
		if cost >= best_cost - _EPS:
			return
		if not remaining:
			best_cost = cost
			best_seq = list(seq)
			return
		for pos, idx in enumerate(remaining):
			node = problem.stop_nodes[idx]
			arrive = t + (problem.durations_s[prev][node] if prev is not None else 0.0)
			slot_end = problem.stops[idx].slot_end_s
			new_late = late + (arrive - slot_end if slot_end is not None and arrive > slot_end else 0.0)
			seq.append(idx)
			dfs(node, arrive + problem.dwell_s, new_late, remaining[:pos] + remaining[pos + 1 :], seq)
			seq.pop()

	dfs(prev0, t0, late0, ordered_free, [])
	return list(prefix) + best_seq


def _nearest_neighbour_seed(problem: RouteProblem, prefix: Sequence[int], free: Sequence[int]) -> list[int]:
	"""Greedy chain from the origin (or the best of every start when there is none)."""
	_, _, prev0 = _prefix_state(problem, prefix)

	def chain(start_prev: int | None, forced_first: int | None) -> list[int]:
		remaining = sorted(free, key=lambda i: problem.stops[i].key)
		out: list[int] = []
		prev = start_prev
		if forced_first is not None:
			remaining.remove(forced_first)
			out.append(forced_first)
			prev = problem.stop_nodes[forced_first]
		while remaining:
			if prev is None:
				pick = remaining[0]
			else:
				pick = min(
					remaining,
					key=lambda i: (problem.durations_s[prev][problem.stop_nodes[i]], problem.stops[i].key),
				)
			remaining.remove(pick)
			out.append(pick)
			prev = problem.stop_nodes[pick]
		return out

	if prev0 is not None or not free:
		return list(prefix) + chain(prev0, None)
	candidates = [
		list(prefix) + chain(None, first) for first in sorted(free, key=lambda i: problem.stops[i].key)
	]
	return min(candidates, key=lambda seq: (objective(problem, seq), [problem.stops[i].key for i in seq]))


def _slot_order_seed(problem: RouteProblem, prefix: Sequence[int], free: Sequence[int]) -> list[int]:
	"""Earliest slot end first; orders without a slot last."""
	inf = float("inf")
	ordered = sorted(
		free,
		key=lambda i: (
			problem.stops[i].slot_end_s if problem.stops[i].slot_end_s is not None else inf,
			problem.stops[i].key,
		),
	)
	return list(prefix) + ordered


class _Budget:
	def __init__(self, limit: int) -> None:
		self.left = limit

	def spend(self) -> bool:
		self.left -= 1
		return self.left > 0


def _polish(problem: RouteProblem, seq: list[int], prefix_len: int, budget: _Budget) -> list[int]:
	"""2-opt then Or-opt (1-3 stop runs) on the full objective, over the free tail only."""
	best = list(seq)
	best_cost = objective(problem, best)
	size = len(best)
	improved = True
	while improved and budget.left > 0:
		improved = False
		# 2-opt: reverse a run of free stops.
		for i in range(prefix_len, size - 1):
			for j in range(i + 1, size):
				cand = best[:i] + best[i : j + 1][::-1] + best[j + 1 :]
				cost = objective(problem, cand)
				if not budget.spend():
					return best
				if cost < best_cost - 1e-6:
					best, best_cost, improved = cand, cost, True
		# Or-opt: lift a short run and reinsert it elsewhere.
		for seg_len in (1, 2, 3):
			if size - prefix_len <= seg_len:
				break
			for start in range(prefix_len, size - seg_len + 1):
				segment = best[start : start + seg_len]
				rest = best[:start] + best[start + seg_len :]
				for at in range(prefix_len, len(rest) + 1):
					if at == start:
						continue
					cand = rest[:at] + segment + rest[at:]
					cost = objective(problem, cand)
					if not budget.spend():
						return best
					if cost < best_cost - 1e-6:
						best, best_cost, improved = cand, cost, True
						break
				if improved:
					break
			if improved:
				break
	return best


def solve_heuristic(
	problem: RouteProblem,
	prefix: Sequence[int],
	free: Sequence[int],
	extra_seeds: Sequence[Sequence[int]] = (),
) -> list[int]:
	"""Best of several deterministic seeds, each polished on the full objective."""
	seeds: list[list[int]] = [
		_nearest_neighbour_seed(problem, prefix, free),
		list(prefix) + sorted(free),
		_slot_order_seed(problem, prefix, free),
	]
	for extra in extra_seeds:
		seeds.append(list(extra))
	budget = _Budget(_MAX_LOCAL_EVALS)
	best: list[int] | None = None
	best_key: tuple | None = None
	for seed in seeds:
		polished = _polish(problem, seed, len(prefix), budget)
		key = (objective(problem, polished), [problem.stops[i].key for i in polished])
		if best_key is None or key < best_key:
			best, best_key = polished, key
	return best or list(prefix) + list(free)


def slot_groups(problem: RouteProblem, free: Sequence[int]) -> list[list[int]]:
	"""``free`` split by slot end, earliest slot first; stops with no slot last."""
	groups: dict[float | None, list[int]] = {}
	for idx in free:
		groups.setdefault(problem.stops[idx].slot_end_s, []).append(idx)
	timed = sorted(k for k in groups if k is not None)
	ordered = [groups[k] for k in timed]
	if None in groups:
		ordered.append(groups[None])
	return ordered


def respects_slot_order(problem: RouteProblem, order: Sequence[int]) -> bool:
	"""True when no free stop follows a free stop of a later slot (no-slot counts as latest)."""
	inf = float("inf")
	last = -inf
	for idx in order:
		stop = problem.stops[idx]
		if stop.locked:
			continue
		end = stop.slot_end_s if stop.slot_end_s is not None else inf
		if end < last:
			return False
		last = end
	return True


def solve(problem: RouteProblem, extra_seeds: Sequence[Sequence[int]] = ()) -> list[int]:
	"""Best visiting order (stop indices): locked stops, then slot group by slot group.

	Each group is solved exactly when it is small enough, else heuristically, with
	everything already placed as its fixed prefix.
	"""
	if len(problem.stops) > MAX_ROUTE_STOPS:
		raise ValueError(
			f"A courier route may hold at most {MAX_ROUTE_STOPS} stops; got {len(problem.stops)}."
		)
	prefix, free = _split(problem)
	order = list(prefix)
	groups = slot_groups(problem, free)
	for group in groups:
		if len(group) <= EXACT_MAX_STOPS:
			order = solve_exact(problem, order, group)
		else:
			# A whole-route seed only fits when this group is the whole free set.
			seeds = extra_seeds if len(groups) == 1 else ()
			order = solve_heuristic(problem, order, group, seeds)
	return order


# ---------------------------------------------------------------------------
# Stability
# ---------------------------------------------------------------------------


def order_from_keys(problem: RouteProblem, keys: Sequence[str]) -> list[int] | None:
	"""Stop indices for ``keys`` with locked stops forced to the front.

	``None`` when ``keys`` is not exactly the problem's stop set -- the stop set
	changed, so the memory of the last recommendation no longer applies.
	"""
	by_key = {s.key: i for i, s in enumerate(problem.stops)}
	if len(keys) != len(by_key) or set(keys) != set(by_key):
		return None
	prefix, _ = _split(problem)
	locked = set(prefix)
	return list(prefix) + [by_key[k] for k in keys if by_key[k] not in locked]


def stabilise(
	problem: RouteProblem, candidate: Sequence[int], previous_keys: Sequence[str] | None
) -> tuple[list[int], bool]:
	"""``(order, kept_previous)`` -- apply the hysteresis rule."""
	candidate = list(candidate)
	if not previous_keys:
		return candidate, False
	previous = order_from_keys(problem, previous_keys)
	if previous is None or previous == candidate:
		return candidate, False
	# An order remembered from before the slot rule (or before a slot changed) is
	# not kept just because it is cheap: earlier slots first is not negotiable.
	if not respects_slot_order(problem, previous):
		return candidate, False
	old_cost = objective(problem, previous)
	new_cost = objective(problem, candidate)
	gain = old_cost - new_cost
	threshold = max(HYSTERESIS_MIN_GAIN_S, HYSTERESIS_MIN_GAIN_PCT * old_cost)
	if gain > threshold:
		return candidate, False
	return previous, True


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------


def _problem(
	origin: RoutePoint | None,
	stops: Sequence[tuple[RoutePoint, float | None, bool]],
	matrix: CostMatrix,
	dwell_s: float,
) -> RouteProblem:
	offset = 1 if origin is not None else 0
	return RouteProblem(
		stops=[SolverStop(key=p.key, slot_end_s=slot_end, locked=locked) for p, slot_end, locked in stops],
		durations_s=matrix.durations_s,
		distances_m=matrix.distances_m,
		stop_nodes=[offset + i for i in range(len(stops))],
		origin_node=0 if origin is not None else None,
		dwell_s=float(dwell_s),
	)


def compute_plan(
	origin: RoutePoint | None,
	stops: Sequence[tuple[RoutePoint, float | None, bool]],
	*,
	dwell_s: float,
	osrm_provider: Callable[[Sequence[RoutePoint]], CostMatrix | None] | None = None,
	traffic_factor: float = TRAFFIC_FACTOR,
	previous_keys: Sequence[str] | None = None,
	matrix: CostMatrix | None = None,
) -> PlanResult:
	"""Optimise ``stops`` (``(point, slot_end_s, locked)`` in today's list order).

	``current`` costs the same stops in the order given (locked ones first) so the
	caller can report what the optimisation saves.
	"""
	stops = list(stops)
	points = ([origin] if origin is not None else []) + [p for p, _, _ in stops]
	if matrix is None:
		matrix = (
			build_scaled_matrix(points, osrm_provider, traffic_factor)
			if points
			else CostMatrix([], [], "haversine")
		)
	problem = _problem(origin, stops, matrix, dwell_s)

	candidate = solve(problem)
	order, kept = stabilise(problem, candidate, previous_keys)

	prefix, free = _split(problem)
	current_order = list(prefix) + list(free)
	return PlanResult(
		keys=[problem.stops[i].key for i in order],
		best=evaluate(problem, order),
		current=evaluate(problem, current_order),
		engine=matrix.engine,
		note=matrix.note,
		kept_previous=kept,
	)


def compute_insertion(
	origin: RoutePoint | None,
	stops: Sequence[tuple[RoutePoint, float | None, bool]],
	base_keys: Sequence[str],
	new_stop: tuple[RoutePoint, float | None],
	*,
	dwell_s: float,
	osrm_provider: Callable[[Sequence[RoutePoint]], CostMatrix | None] | None = None,
	traffic_factor: float = TRAFFIC_FACTOR,
	matrix: CostMatrix | None = None,
) -> InsertionResult:
	"""What does taking ``new_stop`` cost this courier?

	``stops`` are the stops already in hand and ``base_keys`` the order currently
	recommended for them. The new stop is tried at every position behind the
	locked prefix; if the courier would then hold at most
	:data:`EXACT_MAX_STOPS` free stops the whole set is also re-optimised and the
	better of the two is kept. ``added_duration_s`` is the change in total time
	against ``base_keys``, ``added_late_s`` the extra lateness over all stops,
	new one included, and ``score = added_duration_s + LATE_WEIGHT * added_late_s``.
	"""
	stops = list(stops)
	new_point, new_slot_end = new_stop
	all_stops = [*stops, (new_point, new_slot_end, False)]
	points = ([origin] if origin is not None else []) + [p for p, _, _ in all_stops]
	if matrix is None:
		matrix = build_scaled_matrix(points, osrm_provider, traffic_factor)
	problem = _problem(origin, all_stops, matrix, dwell_s)
	new_index = len(stops)

	existing = RouteProblem(
		stops=problem.stops[:new_index],
		durations_s=problem.durations_s,
		distances_m=problem.distances_m,
		stop_nodes=problem.stop_nodes[:new_index],
		origin_node=problem.origin_node,
		dwell_s=problem.dwell_s,
	)
	base_order = order_from_keys(existing, list(base_keys))
	if base_order is None:
		prefix, free = _split(existing)
		base_order = list(prefix) + list(free)
	before = evaluate(problem, base_order)

	locked_count = sum(1 for i in base_order if problem.stops[i].locked)
	best_order: list[int] | None = None
	best_cost = float("inf")
	for position in range(locked_count, len(base_order) + 1):
		cand = base_order[:position] + [new_index] + base_order[position:]
		# Only where the new order's slot allows it (earlier slots first).
		if not respects_slot_order(problem, cand):
			continue
		cost = objective(problem, cand)
		if cost < best_cost - _EPS:
			best_order, best_cost = cand, cost

	prefix, free = _split(problem)
	if len(free) <= EXACT_MAX_STOPS or best_order is None:
		resolved = solve(problem)
		resolved_cost = objective(problem, resolved)
		if resolved_cost < best_cost - _EPS:
			best_order, best_cost = resolved, resolved_cost

	after = evaluate(problem, best_order or [])
	position = (best_order or []).index(new_index)
	added_duration = after.total_s - before.total_s
	added_late = max(0.0, after.late_s - before.late_s)
	return InsertionResult(
		engine=matrix.engine,
		note=matrix.note,
		insert_position=position + 1,
		before=before,
		after=after,
		new_stop_arrival_s=after.arrivals_s[position],
		added_duration_s=added_duration,
		added_late_s=added_late,
		score=added_duration + problem.late_weight * added_late,
	)


def brute_force_best(problem: RouteProblem) -> tuple[float, list[int]]:
	"""Reference optimum (earlier slots first) by full enumeration. Tests only; factorial."""
	prefix, free = _split(problem)
	best_cost = float("inf")
	best: list[int] = []
	for perm in itertools.permutations(sorted(free, key=lambda i: problem.stops[i].key)):
		seq = list(prefix) + list(perm)
		if not respects_slot_order(problem, seq):
			continue
		cost = objective(problem, seq)
		if cost < best_cost - _EPS:
			best_cost, best = cost, seq
	return best_cost, best
