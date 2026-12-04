"""
The route planner's maths (Phase 5): app/domain/route_planning.py and
app/domain/reorder.py. Pure functions, so most tests are PROPERTIES that
Hypothesis checks on hundreds of random cities' worth of stops:

  - the optimizer returns every stop exactly once, with the start first;
  - it's never longer than the current order, nor than nearest neighbour;
  - the result is a true 2-opt local optimum: no single reversal helps;
  - on small inputs, it's compared with the BEST order (brute force);
  - split-days covers every stop once, with balanced days;
  - the fewest moves really produce the proposed order, and no fewer
    moves could (n - the longest increasing subsequence).
"""

import itertools
import random
import time
import uuid

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.domain.fractional_index import keys_between, keys_for
from app.domain.reorder import longest_increasing_positions, new_keys
from app.domain.route_planning import (
    DETOUR_FACTOR,
    EXACT_MAX_STOPS,
    Point,
    balanced_sizes,
    distance_matrix,
    heuristic_order,
    nearest_neighbour,
    optimize_order,
    path_length,
    route_legs,
    split_into_days,
    totals_for,
    two_opt,
    two_opt_gain,
    walking_minutes,
)

# Stops within a city-sized box around Lisbon (about 20 x 20 km).
coordinate = st.tuples(
    st.floats(min_value=38.65, max_value=38.83, allow_nan=False),
    st.floats(min_value=-9.30, max_value=-9.05, allow_nan=False),
)


def points_from(coordinates) -> list[Point]:
    points = []
    for index in range(len(coordinates)):
        latitude, longitude = coordinates[index]
        points.append(Point(key=index, latitude=latitude, longitude=longitude))
    return points


def line_of(count: int) -> list[Point]:
    """Stops on one street, west to east, about 110 m apart."""
    points = []
    for index in range(count):
        points.append(Point(key=index, latitude=38.7, longitude=-9.2 + index * 0.00127))
    return points


# ------------------------------------------------------------------ route legs


def test_route_legs_and_totals():
    points = line_of(3)
    legs = route_legs(points)
    assert [(leg.from_index, leg.to_index) for leg in legs] == [(0, 1), (1, 2)]
    for leg in legs:
        assert 105 < leg.straight_m < 115
        assert leg.walking_m == pytest.approx(leg.straight_m * DETOUR_FACTOR)
        assert leg.walking_minutes == 2  # ~143 m at 80 m/min, rounded up
    totals = totals_for(legs[0].straight_m + legs[1].straight_m)
    # From the TOTAL (~286 m walk = 3.6 min -> 4), not 2 + 2 from the rounded legs.
    assert totals.walking_minutes == 4


def test_walking_minutes_round_up_but_zero_is_zero():
    assert walking_minutes(0) == 0
    assert walking_minutes(1) == 1
    assert walking_minutes(80) == 1
    assert walking_minutes(81) == 2


def test_no_stops_or_one_stop_has_no_legs():
    assert route_legs([]) == []
    assert route_legs(line_of(1)) == []


# ------------------------------------------------------------------ the optimizer


def test_a_zigzag_on_one_street_is_straightened():
    points = line_of(6)
    shuffled = [points[0], points[4], points[1], points[5], points[2], points[3]]
    order = optimize_order(shuffled, start=0)
    assert [shuffled[index].key for index in order] == [0, 1, 2, 3, 4, 5]


def test_the_start_stays_first_even_in_the_middle_of_the_street():
    points = line_of(5)
    order = optimize_order(points, start=2)
    assert order[0] == 2
    # From the middle, the best open walk goes to one end, then back past the start to the other.
    assert sorted(order) == [0, 1, 2, 3, 4]


def test_tiny_inputs():
    assert optimize_order([], 0) == []
    assert optimize_order(line_of(1), 0) == [0]
    assert optimize_order(line_of(2), 1) == [1, 0]


@settings(max_examples=150, deadline=None)
@given(st.lists(coordinate, min_size=3, max_size=25), st.data())
def test_optimize_properties(coordinates, data):
    points = points_from(coordinates)
    start = data.draw(st.integers(min_value=0, max_value=len(points) - 1))
    matrix = distance_matrix(points)
    order = optimize_order(points, start)

    # Every stop once, the start first.
    assert sorted(order) == list(range(len(points)))
    assert order[0] == start

    current = [start] + [index for index in range(len(points)) if index != start]
    length = path_length(order, matrix)
    assert length <= path_length(current, matrix) + 0.01  # never worse than what you have
    assert length <= path_length(nearest_neighbour(matrix, start), matrix) + 0.01  # nor than greedy

    # A 2-opt local optimum: no reversal of any part (after the start) saves anything.
    for i in range(1, len(order) - 1):
        for j in range(i + 1, len(order)):
            assert two_opt_gain(order, matrix, i, j) <= 0.01


def best_length(points: list[Point], start: int) -> float:
    matrix = distance_matrix(points)
    others = [index for index in range(len(points)) if index != start]
    best = None
    for rest in itertools.permutations(others):
        length = path_length([start, *rest], matrix)
        if best is None or length < best:
            best = length
    return best


@settings(max_examples=60, deadline=None)
@given(st.lists(coordinate, min_size=3, max_size=EXACT_MAX_STOPS))
def test_small_trips_get_the_best_order(coordinates):
    """
    Phase 7: up to EXACT_MAX_STOPS, /optimize tries every order, so it
    equals the brute force here. (Phase 5 asserted "within 10 %" of the
    heuristic instead, and Hypothesis found an 11 % case: a heuristic can't
    promise a bound like that.)
    """
    points = points_from(coordinates)
    order = optimize_order(points, 0)
    assert path_length(order, distance_matrix(points)) == pytest.approx(best_length(points, 0), abs=0.01)


def test_the_heuristic_is_usually_exact():
    """
    The heuristic (for trips above EXACT_MAX_STOPS) measured where an
    oracle exists: 400 small trips, a FIXED seed so the numbers never
    flake, coordinates on a grid so ties (the hard case) are common.
    A statistical claim, the honest kind for a heuristic.
    """
    generator = random.Random(11)
    ratios = []
    for _ in range(400):
        count = generator.randint(5, 8)
        coordinates = []
        for _ in range(count):
            coordinates.append(
                (round(generator.uniform(38.70, 38.80) * 32) / 32, round(generator.uniform(-9.30, -9.10) * 32) / 32)
            )
        points = points_from(coordinates)
        matrix = distance_matrix(points)
        found = path_length(heuristic_order(list(range(count)), matrix), matrix)
        best = best_length(points, 0)
        ratios.append(found / best if best else 1.0)
    exact = 0
    for ratio in ratios:
        if ratio < 1.0001:
            exact = exact + 1
    assert exact >= 380  # at least 95 % exactly the best (measured: 397)
    assert max(ratios) < 1.10  # measured: 2.7 % at worst on this sample


def test_or_opt_finds_what_two_opt_cant():
    """
    Hypothesis's counterexample (Phase 7): a street, the start in the
    middle, one stop 5.4 km east and two west. Nearest neighbour picks west
    (a tie), and no single reversal helps: 2-opt alone stops at 21.7 km.
    Moving the east stop to second place gives the best, 19.0 km.
    """
    points = points_from([(38.75, -9.1875), (38.75, -9.25), (38.75, -9.28125), (38.75, -9.125)])
    matrix = distance_matrix(points)
    stuck = two_opt([0, 1, 2, 3], matrix)
    assert stuck in ([0, 1, 2, 3], [0, 3, 2, 1], [0, 2, 1, 3])
    order = heuristic_order([0, 1, 2, 3], matrix)
    assert order == [0, 3, 1, 2]
    assert path_length(order, matrix) == pytest.approx(best_length(points, 0))


def test_two_opt_untangles_a_crossing():
    # A square walked corner to corner (the legs cross): 0 -> 2 -> 1 -> 3.
    square = [
        Point(0, 38.700, -9.200),
        Point(1, 38.700, -9.190),
        Point(2, 38.708, -9.190),
        Point(3, 38.708, -9.200),
    ]
    matrix = distance_matrix(square)
    crossed = [0, 2, 1, 3]
    fixed = two_opt(crossed, matrix)
    assert path_length(fixed, matrix) < path_length(crossed, matrix)
    assert fixed == [0, 1, 2, 3]


def test_a_hundred_stops_take_milliseconds():
    """The service runs this on the event loop (app/services/planning_service.py): it must stay quick."""
    generator = random.Random(7)
    coordinates = []
    for _ in range(100):
        coordinates.append((generator.uniform(38.65, 38.83), generator.uniform(-9.30, -9.05)))
    points = points_from(coordinates)
    started = time.perf_counter()
    order = optimize_order(points, 0)
    elapsed = time.perf_counter() - started
    assert sorted(order) == list(range(100))
    # Typically well under 0.2 s; generous for a slow CI machine.
    assert elapsed < 2.0, f"{elapsed:.3f} s"


# ------------------------------------------------------------------ split into days


@pytest.mark.parametrize(
    ("count", "days", "sizes"),
    [(7, 3, [3, 2, 2]), (6, 3, [2, 2, 2]), (2, 4, [1, 1, 0, 0]), (0, 2, [0, 0])],
)
def test_balanced_sizes(count, days, sizes):
    assert balanced_sizes(count, days) == sizes


@settings(max_examples=100, deadline=None)
@given(st.lists(coordinate, min_size=0, max_size=30), st.integers(min_value=1, max_value=10))
def test_split_days_properties(coordinates, days):
    points = points_from(coordinates)
    pieces = split_into_days(points, days)
    assert len(pieces) == days
    everyone = []
    for piece in pieces:
        everyone.extend(piece)
    assert sorted(everyone) == list(range(len(points)))  # every stop, once
    sizes = [len(piece) for piece in pieces]
    assert max(sizes) - min(sizes) <= 1  # balanced
    # The days are consecutive pieces of one optimized route, in order.
    assert everyone == optimize_order(points, 0)


def test_split_days_keeps_neighbourhoods_together():
    # Two neighbourhoods 5 km apart, 3 stops each, listed mixed up.
    west = [Point(f"w{i}", 38.70, -9.20 + i * 0.001) for i in range(3)]
    east = [Point(f"e{i}", 38.70, -9.14 + i * 0.001) for i in range(3)]
    mixed = [west[0], east[0], west[1], east[1], west[2], east[2]]
    pieces = split_into_days(mixed, 2)
    day_keys = [{mixed[index].key for index in piece} for piece in pieces]
    assert day_keys == [{"w0", "w1", "w2"}, {"e0", "e1", "e2"}]


# ------------------------------------------------------------------ the fewest moves


def brute_lis_length(values: list) -> int:
    best = 0
    for size in range(len(values) + 1):
        for chosen in itertools.combinations(range(len(values)), size):
            picked = [values[index] for index in chosen]
            if all(picked[k] < picked[k + 1] for k in range(len(picked) - 1)):
                best = max(best, size)
    return best


@settings(max_examples=150, deadline=None)
@given(st.lists(st.integers(min_value=0, max_value=20), max_size=10))
def test_longest_increasing_positions(values):
    positions = sorted(longest_increasing_positions(values))
    picked = [values[index] for index in positions]
    assert all(picked[k] < picked[k + 1] for k in range(len(picked) - 1))
    assert len(positions) == brute_lis_length(values)


@settings(max_examples=200, deadline=None)
@given(st.permutations(list(range(12))), st.integers(min_value=1, max_value=12))
def test_new_keys_produce_the_proposed_order_with_the_fewest_moves(permutation, size):
    ids = [uuid.UUID(int=index + 1) for index in range(size)]
    current_keys = dict(zip(ids, keys_for(size)))
    order = [index for index in permutation if index < size]
    proposed = [(ids[index], current_keys[ids[index]]) for index in order]

    moves = new_keys(proposed)

    final = dict(current_keys)
    final.update(moves)
    resorted = sorted(ids, key=lambda stop_id: (final[stop_id], stop_id))
    assert resorted == [stop_id for stop_id, _ in proposed]
    kept = longest_increasing_positions([key for _, key in proposed])
    assert len(moves) == size - len(kept)


def test_new_keys_for_the_current_order_is_empty():
    ids = [uuid.UUID(int=index + 1) for index in range(5)]
    proposed = list(zip(ids, keys_for(5)))
    assert new_keys(proposed) == {}


def test_new_keys_moves_one_stop_for_one_swap():
    ids = [uuid.UUID(int=index + 1) for index in range(5)]
    keys = keys_for(5)
    # A C B D E: one stop moves (B or C), not three.
    proposed = [(ids[0], keys[0]), (ids[2], keys[2]), (ids[1], keys[1]), (ids[3], keys[3]), (ids[4], keys[4])]
    assert len(new_keys(proposed)) == 1


def test_new_keys_with_shared_keys_falls_back_to_fresh_keys():
    # Two stops with the same key (only their ids order them): no key fits between them.
    a, b, c = uuid.UUID(int=1), uuid.UUID(int=2), uuid.UUID(int=3)
    proposed = [(a, "V"), (c, "X"), (b, "V")]  # current order: a(V), b(V), c(X)
    moves = new_keys(proposed)
    final = {a: "V", b: "V", c: "X"}
    final.update(moves)
    assert sorted([a, b, c], key=lambda stop_id: (final[stop_id], stop_id)) == [a, c, b]


@settings(max_examples=100, deadline=None)
@given(st.integers(min_value=0, max_value=120))
def test_keys_between_stay_in_the_gap_and_short(count):
    keys = keys_between("V", "W", count)
    assert keys == sorted(keys)
    assert len(set(keys)) == count
    for key in keys:
        assert "V" < key < "W"
        assert len(key) <= 4  # bisection: log2(120) halvings fit in a few base-62 digits
