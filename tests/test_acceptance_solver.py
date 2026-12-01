"""Unit tests for the interval acceptance solver (all sizes in 0.1 mm)."""

from __future__ import annotations

import itertools
import random

import pytest

from app.acceptance import ReadingSpec, evaluate


def reading(rid, front, rear, value, error, front_label="", rear_label=""):
    return ReadingSpec(rid, front, rear, value, error, front_label, rear_label)


# ----------------------------------------------------------------- basics


def test_no_readings_is_incomplete_with_missing_pair():
    outcome = evaluate(1, 2, [], tolerance_dmm=5)
    assert outcome.status == "INCOMPLETE"
    assert "补测" in outcome.message
    assert outcome.missing_links == ((1, 2),)
    assert outcome.min_dmm is None and outcome.max_dmm is None


def test_single_reading_bounds_and_pass():
    # rear - front in [-2, 2]
    outcome = evaluate(1, 2, [reading(1, 1, 2, 0, 2)], tolerance_dmm=2)
    assert outcome.status == "PASSED"
    assert (outcome.min_dmm, outcome.max_dmm) == (-2, 2)


def test_single_reading_one_side_outside_fails():
    # [-2, 2] but tolerance is 1: the interval partly sticks out.
    outcome = evaluate(1, 2, [reading(1, 1, 2, 0, 2)], tolerance_dmm=1)
    assert outcome.status == "FAILED"
    assert outcome.outside_by_dmm == 1
    assert (outcome.min_dmm, outcome.max_dmm) == (-2, 2)


def test_tolerance_band_must_contain_both_sides():
    # Exact bound is [-3, 5]; tolerance 4 -> the lower side is outside.
    outcome = evaluate(1, 2, [reading(1, 1, 2, 1, 4)], tolerance_dmm=4)
    assert outcome.status == "FAILED"
    assert outcome.outside_by_dmm == 1
    outcome = evaluate(1, 2, [reading(1, 1, 2, 1, 4)], tolerance_dmm=5)
    assert outcome.status == "PASSED"


def test_zero_error_readings_are_exact_points():
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 2, 0, 0), reading(2, 1, 2, 1, 0)],
        tolerance_dmm=5,
    )
    assert outcome.status == "CONFLICT"
    assert outcome.conflict_reading_ids == (1, 2)
    assert "冲突" in outcome.message or "无法同时成立" in outcome.message


# ------------------------------------------------------- indirect chains


def test_indirect_chain_accumulates_bounds():
    # 1 -> 3 -> 2: (h3-h1) in [0,2], (h2-h3) in [3,5]  => h2-h1 in [3,7].
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 3, 1, 1), reading(2, 3, 2, 4, 1)],
        tolerance_dmm=7,
    )
    assert outcome.status == "PASSED"
    assert (outcome.min_dmm, outcome.max_dmm) == (3, 7)
    assert outcome.components == ((1, 2, 3),)


def test_indirect_chain_can_fail_even_with_no_direct_reading():
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 3, 1, 1), reading(2, 3, 2, 4, 1)],
        tolerance_dmm=6,
    )
    assert outcome.status == "FAILED"
    assert outcome.outside_by_dmm == 1


def test_cycles_tighten_the_bounds():
    # Direct 1 -> 2 is [-10, 10], but 1 -> 3 -> 2 gives [3, 7]; the exact
    # bounds are the triangle-tightened ones.
    outcome = evaluate(
        1,
        2,
        [
            reading(1, 1, 2, 0, 10),
            reading(2, 1, 3, 1, 1),
            reading(3, 3, 2, 4, 1),
        ],
        tolerance_dmm=7,
    )
    assert outcome.status == "PASSED"
    assert (outcome.min_dmm, outcome.max_dmm) == (3, 7)


def test_parallel_readings_intersect():
    # h2-h1 in [-2,2] and in [0,10] -> [0,2].
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 2, 0, 2), reading(2, 1, 2, 5, 5)],
        tolerance_dmm=2,
    )
    assert outcome.status == "PASSED"
    assert (outcome.min_dmm, outcome.max_dmm) == (0, 2)


def test_parallel_readings_can_contradict():
    # [-1,1] and [5,7] share nothing.
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 2, 0, 1), reading(2, 1, 2, 6, 1)],
        tolerance_dmm=100,
    )
    assert outcome.status == "CONFLICT"
    assert set(outcome.conflict_reading_ids) == {1, 2}


def test_reversed_reading_is_used_in_reverse():
    # Reading front=2, rear=1, rear-front = -1 means h1 - h2 = -1, i.e. the
    # seam h2 - h1 is +1 even though the reading is negative.
    outcome = evaluate(1, 2, [reading(1, 2, 1, -1, 0)], tolerance_dmm=1)
    assert outcome.status == "PASSED"
    assert (outcome.min_dmm, outcome.max_dmm) == (1, 1)
    outcome = evaluate(1, 2, [reading(1, 2, 1, -1, 0)], tolerance_dmm=0)
    assert outcome.status == "FAILED"


def test_disconnected_graph_is_incomplete_and_reports_components():
    outcome = evaluate(
        1,
        2,
        [
            reading(1, 1, 3, 0, 1),
            reading(2, 4, 2, 0, 1),
        ],
        tolerance_dmm=50,
    )
    assert outcome.status == "INCOMPLETE"
    assert "补测" in outcome.message
    # Every cross pair between the two groups is reported.
    assert outcome.missing_links == ((1, 2), (1, 4), (3, 2), (3, 4)) or {
        frozenset(pair) for pair in outcome.missing_links
    } == {frozenset({1, 2}), frozenset({1, 4}), frozenset({3, 2}), frozenset({3, 4})}
    assert outcome.components == ((1, 3), (2, 4))


def test_conflict_cycle_reports_a_minimal_relevant_group():
    # A tight triangle: h2-h1 in [0,0], h3-h1 in [5,5], h2-h3 in [0,0] is
    # contradictory.  An unrelated reading on another component must not be
    # named as conflicting.
    outcome = evaluate(
        1,
        2,
        [
            reading(1, 1, 2, 0, 0),
            reading(2, 1, 3, 5, 0),
            reading(3, 3, 2, 0, 0),
            reading(4, 4, 5, 100, 0),
        ],
        tolerance_dmm=100,
    )
    assert outcome.status == "CONFLICT"
    assert set(outcome.conflict_reading_ids) == {1, 2, 3}
    assert 4 not in outcome.conflict_reading_ids
    assert outcome.conflict_description


def test_conflict_takes_precedence_over_incomplete():
    # Feet 1 and 2 are contradictory; foot 3 is isolated.  The contradiction
    # is the more serious finding, so it is reported first.
    outcome = evaluate(
        1,
        2,
        [reading(1, 1, 2, 0, 0), reading(2, 1, 2, 5, 0), reading(3, 3, 4, 0, 0)],
        tolerance_dmm=50,
    )
    assert outcome.status == "CONFLICT"
    assert set(outcome.conflict_reading_ids) == {1, 2}


def test_invalid_parameters_raise():
    with pytest.raises(ValueError):
        evaluate(1, 1, [], tolerance_dmm=0)
    with pytest.raises(ValueError):
        evaluate(1, 2, [], tolerance_dmm=-1)
    with pytest.raises(ValueError):
        evaluate(1, 2, [ReadingSpec(1, 1, 2, 0, -1)], tolerance_dmm=0)
    with pytest.raises(ValueError):
        evaluate(1, 2, [ReadingSpec(1, 1, 1, 0, 0)], tolerance_dmm=0)


# --------------------------------------------------- exhaustive cross-check


def brute_force_bounds(front, rear, specs):
    """Enumerate every integer height assignment in a bounded window.

    Returns (satisfiable, min, max) for h[rear]-h[front] over all assignments
    that satisfy every interval.  Heights are relative, so we pin
    ``h[front]`` to 0 and scan the other feet over a window wide enough to
    contain every tightest assignment for small random instances.
    """
    nodes = sorted({front, rear, *(s.front_foot_id for s in specs), *(s.rear_foot_id for s in specs)})
    others = [n for n in nodes if n != front]
    # Bound: offsets never need to exceed the sum of all absolute endpoints.
    width = sum(abs(s.rear_minus_front_dmm) + s.error_dmm for s in specs) + 1
    width = min(width, 12)
    found = set()
    for assignment in itertools.product(range(-width, width + 1), repeat=len(others)):
        h = {front: 0, **dict(zip(others, assignment))}
        ok = True
        for s in specs:
            delta = h[s.rear_foot_id] - h[s.front_foot_id]
            if not (s.lo <= delta <= s.hi):
                ok = False
                break
        if ok:
            found.add(h[rear])
    if not found:
        return False, None, None
    return True, min(found), max(found)


def test_random_small_instances_match_brute_force():
    rng = random.Random(20261201)
    for _ in range(300):
        foot_count = rng.randint(2, 4)
        front, rear = 1, 2
        reading_count = rng.randint(1, 3)
        specs = []
        for rid in range(1, reading_count + 1):
            f = rng.randint(1, foot_count)
            r = rng.randint(1, foot_count)
            if f == r:
                continue
            specs.append(ReadingSpec(rid, f, r, rng.randint(-3, 3), rng.randint(0, 2)))
        if not specs:
            continue
        outcome = evaluate(front, rear, specs, tolerance_dmm=10_000)
        satisfiable, lo, hi = brute_force_bounds(front, rear, specs)
        if outcome.status == "CONFLICT":
            # A negative cycle is conclusive regardless of the search window.
            assert not satisfiable, (specs, outcome)
        elif outcome.status == "INCOMPLETE":
            # The brute-force window cannot decide; nothing to compare.
            assert outcome.min_dmm is None
        else:
            assert satisfiable, (specs, outcome, satisfiable, lo, hi)
            assert (outcome.min_dmm, outcome.max_dmm) == (lo, hi), (
                specs,
                outcome,
                lo,
                hi,
            )


def test_bounds_are_attained_by_integer_heights():
    """The two bounds must be achievable at the same time as all readings."""
    rng = random.Random(99)
    for _ in range(150):
        foot_count = rng.randint(2, 5)
        specs = []
        for rid in range(1, rng.randint(1, 5) + 1):
            f = rng.randint(1, foot_count)
            r = rng.randint(1, foot_count)
            if f == r:
                continue
            specs.append(ReadingSpec(rid, f, r, rng.randint(-3, 3), rng.randint(0, 2)))
        if not specs:
            continue
        outcome = evaluate(1, 2, specs, tolerance_dmm=10_000)
        if outcome.status in ("CONFLICT", "INCOMPLETE"):
            continue
        for target in (outcome.min_dmm, outcome.max_dmm):
            assert _assignment_exists(specs, 1, 2, target)


def _assignment_exists(specs, front, rear, target):
    """Tiny constraint propagation: is h[rear]-h[front] == target feasible?"""
    sys_constraints = [
        (s.front_foot_id, s.rear_foot_id, s.lo, s.hi) for s in specs
    ]
    sys_constraints.append((front, rear, target, target))
    nodes = sorted(
        {n for a, b, _, _ in sys_constraints for n in (a, b)}
    )
    # Difference constraints: Bellman-Ford again but independent of the module
    # under test, using an offset variable h[v]-h[front].
    arcs = []
    for a, b, lo, hi in sys_constraints:
        arcs.append((a, b, hi))
        arcs.append((b, a, -lo))
    dist = {n: 0 for n in nodes}
    for _ in range(len(nodes)):
        changed = False
        for u, v, w in arcs:
            if dist[u] + w < dist[v]:
                dist[v] = dist[u] + w
                changed = True
        if not changed:
            return True
    return False
