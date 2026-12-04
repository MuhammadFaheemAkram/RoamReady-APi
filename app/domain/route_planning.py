"""
ROUTE PLANNING (Phase 5): pure functions on a list of points. No database,
no FastAPI: tests/test_route_planning.py checks them with Hypothesis.

    route legs and totals         what /route answers
    exact up to 8 stops,          what /optimize proposes
    then nearest neighbour
      + 2-opt + Or-opt
    route first, cluster second   what /split-days proposes

DISTANCES: HAVERSINE, IN PYTHON (app/domain/geo.py)
Phase 1 said "for metres to the next stop, let PostGIS answer". Phase 5
changed its mind, on purpose:
  - the optimizer needs EVERY pair of stops: 100 stops = 4,950 distances,
    computed in a few milliseconds here, versus 10,000 rows from a
    CROSS JOIN in the database;
  - haversine is within ~0.5 % of PostGIS (Phase 2's property test checks
    that), while the WALKING estimate below is a 30 % guess anyway;
  - one formula for /route AND /optimize: "optimized saves 1.2 km" and the
    route of the new order then agree to the metre.

WALKING ESTIMATE. Streets don't go in straight lines. A DETOUR FACTOR of
1.3 (city streets are typically 1.2 to 1.4 times the straight line) and a
walking speed of 4.8 km/h (80 m a minute) give an honest "about 25 min".
The apps show it as an estimate ("~25 min walk"), never as directions.
A real router (OSRM, Google) is a future improvement.

THE TRAVELLING SALESMAN PROBLEM, CUT TO SIZE
"Visit these stops in the shortest order" is the TSP: NP-hard, so no exact
answer for 100 stops in reasonable time (100! orders). Two classic
heuristics, both explainable on a whiteboard:

  1. NEAREST NEIGHBOUR builds a first route: from the start, always walk
     to the closest stop not visited yet. O(n²). Usually 20-25 % longer
     than the best route: greedy choices strand a few far stops at the end.
  2. 2-OPT repairs it: take two legs A->B ... C->D; if A->C ... B->D is
     shorter, REVERSE the part between them (that's the only way to
     reconnect them). Repeat until no such swap helps: a "2-opt local
     optimum". Typically within ~5 % of the best route. It also untangles
     every crossing: two crossing legs can always be swapped shorter.
  3. OR-OPT (added in Phase 7): take a run of 1 to 3 consecutive stops
     and put it somewhere else (either way round). 2-opt can't do that in
     one move, and some orders are stuck without it. Hypothesis found one:
     four stops on a street, the start between them with a stop 5 km
     EAST and one 5 km WEST. Nearest neighbour picks west (a tie), and
     every single reversal is no shorter; moving the east stop to second
     place is 14 % shorter. 2-opt and Or-opt alternate until neither helps.

EXACT FOR A NORMAL DAY (also Phase 7). Even with Or-opt, a heuristic has
no GUARANTEE: Hypothesis kept finding small trips 11 % off the best. But
a walking day rarely has more than 8 stops, and 8 stops (start fixed)
have only 7! = 5,040 orders: trying them ALL takes a few milliseconds.
So up to EXACT_MAX_STOPS the answer is the true best order; above it,
the heuristic (tested for its invariants, and statistically for quality).

FIXED START, OPEN END. The first stop stays first (where you start the
day: often the hotel, or the stop you already planned first), and the
route doesn't come back to it: a walking day ends wherever it ends.
So 2-opt never moves position 0, and the last leg has no "D".

NEVER WORSE THAN WHAT YOU HAVE. 2-opt also runs on the traveller's own
order, and the shorter of the two results wins. A hand-planned order that
is already good is kept (and the app proposes nothing to change).
"""

import itertools
import math
from dataclasses import dataclass

from app.domain.geo import haversine_m

DETOUR_FACTOR = 1.3
WALKING_M_PER_MINUTE = 80.0  # 4.8 km/h

# A 2-opt swap must save more than a millimetre. Without this, two swaps
# that differ only by floating-point noise could undo each other forever.
EPSILON_M = 0.001

# A safety stop: 2-opt ends long before this for 100 stops (a few passes).
MAX_PASSES = 1000


@dataclass(frozen=True)
class Point:
    key: object  # whatever the caller identifies the point by (a stop id)
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Leg:
    from_index: int
    to_index: int
    straight_m: float
    walking_m: float
    walking_minutes: int


@dataclass(frozen=True)
class RouteTotals:
    straight_m: float
    walking_m: float
    walking_minutes: int


# ------------------------------------------------------------------ distances


def distance_matrix(points: list[Point]) -> list[list[float]]:
    """matrix[i][j] = metres from point i to point j. Symmetric: each pair computed once."""
    count = len(points)
    matrix = []
    for _ in range(count):
        matrix.append([0.0] * count)
    for i in range(count):
        for j in range(i + 1, count):
            metres = haversine_m(points[i].latitude, points[i].longitude, points[j].latitude, points[j].longitude)
            matrix[i][j] = metres
            matrix[j][i] = metres
    return matrix


def path_length(order: list[int], matrix: list[list[float]]) -> float:
    """The straight-line length of an open path visiting `order` (indexes into the matrix)."""
    total = 0.0
    for position in range(len(order) - 1):
        total = total + matrix[order[position]][order[position + 1]]
    return total


def walking_minutes(walking_m: float) -> int:
    """Rounded UP to a whole minute: "~1 min" for 30 m, never "0 min" for a real walk."""
    if walking_m <= 0:
        return 0
    return math.ceil(walking_m / WALKING_M_PER_MINUTE)


def route_legs(points: list[Point]) -> list[Leg]:
    """The legs of a route through `points` IN THE ORDER GIVEN: 3 stops, 2 legs."""
    legs = []
    for index in range(len(points) - 1):
        here = points[index]
        there = points[index + 1]
        straight = haversine_m(here.latitude, here.longitude, there.latitude, there.longitude)
        walking = straight * DETOUR_FACTOR
        legs.append(
            Leg(
                from_index=index,
                to_index=index + 1,
                straight_m=straight,
                walking_m=walking,
                walking_minutes=walking_minutes(walking),
            )
        )
    return legs


def totals_for(straight_m: float) -> RouteTotals:
    """
    Totals from the total straight distance. The minutes are computed from
    the TOTAL, not by adding the legs' rounded-up minutes (10 legs of 30 m
    would otherwise add up to "10 min" for a 5-minute walk).
    """
    walking = straight_m * DETOUR_FACTOR
    return RouteTotals(straight_m=straight_m, walking_m=walking, walking_minutes=walking_minutes(walking))


# ------------------------------------------------------------------ the optimizer


def nearest_neighbour(matrix: list[list[float]], start: int) -> list[int]:
    """From `start`, always go to the closest point not visited yet. Ties: the lower index (deterministic)."""
    count = len(matrix)
    order = [start]
    visited = [False] * count
    visited[start] = True
    current = start
    for _ in range(count - 1):
        best = -1
        best_distance = 0.0
        for candidate in range(count):
            if visited[candidate]:
                continue
            if best == -1 or matrix[current][candidate] < best_distance:
                best = candidate
                best_distance = matrix[current][candidate]
        order.append(best)
        visited[best] = True
        current = best
    return order


def two_opt_gain(order: list[int], matrix: list[list[float]], i: int, j: int) -> float:
    """
    How many metres reversing order[i..j] (both included) would SAVE.
    Positive = shorter. Only the two legs at the ends of the reversed part
    change; the legs inside are walked backwards, same length (A->B = B->A).

        before:  ... a -> [b ... c] -> d ...
        after:   ... a -> [c ... b] -> d ...
    """
    a = order[i - 1]
    b = order[i]
    c = order[j]
    removed = matrix[a][b]
    added = matrix[a][c]
    if j + 1 < len(order):  # an open path: the last stop has no "d"
        d = order[j + 1]
        removed = removed + matrix[c][d]
        added = added + matrix[b][d]
    return removed - added


def two_opt(order: list[int], matrix: list[list[float]]) -> list[int]:
    """
    Improve `order` until no single reversal makes it shorter. Position 0
    never moves (i starts at 1): the fixed start.

    FIRST IMPROVEMENT: apply a good swap as soon as it's found, then keep
    scanning. Simpler than looking for the BEST swap each pass, and just as
    good in practice. Each pass is O(n²); a handful of passes for 100 stops.
    """
    route = list(order)
    count = len(route)
    for _ in range(MAX_PASSES):
        improved = False
        for i in range(1, count - 1):
            for j in range(i + 1, count):
                if two_opt_gain(route, matrix, i, j) > EPSILON_M:
                    # Reverse the slice in place: route[i..j] backwards.
                    route[i : j + 1] = list(reversed(route[i : j + 1]))
                    improved = True
        if not improved:
            break
    return route


def or_opt(order: list[int], matrix: list[list[float]]) -> list[int]:
    """
    Move a run of 1 to 3 consecutive stops to the best other place, as
    long as that helps (first improvement, like two_opt). Position 0 never
    moves. Each candidate move is costed in O(1) from the matrix:

        saving = what removing the run saves:  prev->first + last->next - prev->next
        cost   = what inserting it costs:      a->first + last->b - a->b   (or reversed)

    No `next` / no `b` = the open end: no leg there.
    """
    route = list(order)
    count = len(route)
    for _ in range(MAX_PASSES):
        improved = False
        for length in (1, 2, 3):
            for i in range(1, count - length + 1):
                first = route[i]
                last = route[i + length - 1]
                before = route[i - 1]
                after = route[i + length] if i + length < count else None
                saving = matrix[before][first]
                if after is not None:
                    saving = saving + matrix[last][after] - matrix[before][after]
                rest = route[:i] + route[i + length :]
                # Insert between rest[k-1] and rest[k] (k from 1: the start stays first).
                for k in range(1, len(rest) + 1):
                    if k == i:
                        continue  # its own place
                    a = rest[k - 1]
                    b = rest[k] if k < len(rest) else None
                    forward = matrix[a][first]
                    backward = matrix[a][last]
                    if b is not None:
                        forward = forward + matrix[last][b] - matrix[a][b]
                        backward = backward + matrix[first][b] - matrix[a][b]
                    segment = route[i : i + length]
                    if saving - forward > EPSILON_M:
                        route = rest[:k] + segment + rest[k:]
                        improved = True
                        break
                    if length > 1 and saving - backward > EPSILON_M:
                        route = rest[:k] + list(reversed(segment)) + rest[k:]
                        improved = True
                        break
                if improved:
                    break
            if improved:
                break
        if not improved:
            break
    return route


def local_search(order: list[int], matrix: list[list[float]]) -> list[int]:
    """2-opt, then Or-opt, again and again until neither shortens the route (each never makes it longer)."""
    route = two_opt(order, matrix)
    for _ in range(MAX_PASSES):
        moved = or_opt(route, matrix)
        if path_length(moved, matrix) >= path_length(route, matrix) - EPSILON_M:
            break
        route = two_opt(moved, matrix)
    return route


# 7! = 5,040 orders to try: a few milliseconds. 9 stops would be 40,320 (~50 ms), 10 would be 362,880.
EXACT_MAX_STOPS = 8


def best_order_exact(current: list[int], matrix: list[list[float]]) -> list[int]:
    """
    Every order of the stops after the start, the shortest kept. Ties keep
    the CURRENT order (it's the first permutation tried, and only a
    strictly shorter one replaces it): no pointless moves.
    """
    best = list(current)
    best_length = path_length(best, matrix)
    for rest in itertools.permutations(current[1:]):
        order = [current[0], *rest]
        length = path_length(order, matrix)
        if length < best_length - EPSILON_M:
            best = order
            best_length = length
    return best


def heuristic_order(current: list[int], matrix: list[list[float]]) -> list[int]:
    """
    For bigger trips. Two candidates, both polished by local_search (2-opt + Or-opt):
      - nearest neighbour from the start;
      - the current order.
    The shorter wins; on a tie, the current order (no pointless moves).
    """
    polished_current = local_search(current, matrix)
    polished_greedy = local_search(nearest_neighbour(matrix, current[0]), matrix)
    if path_length(polished_greedy, matrix) < path_length(polished_current, matrix) - EPSILON_M:
        return polished_greedy
    return polished_current


def optimize_order(points: list[Point], start: int = 0) -> list[int]:
    """
    The proposed visiting order, as indexes into `points` (which are in
    the CURRENT order). `start` stays first.

    Up to EXACT_MAX_STOPS: the best order (best_order_exact). Above:
    heuristic_order. Either way, never longer than the current order
    (with the start moved to the front), which wins ties.
    """
    count = len(points)
    if count <= 2:
        # 0, 1 or 2 stops: with a fixed start there's only one order.
        current = [start]
        for index in range(count):
            if index != start:
                current.append(index)
        return current[:count]

    matrix = distance_matrix(points)
    current = [start]
    for index in range(count):
        if index != start:
            current.append(index)
    if count <= EXACT_MAX_STOPS:
        return best_order_exact(current, matrix)
    return heuristic_order(current, matrix)


# ------------------------------------------------------------------ split into days


def balanced_sizes(count: int, days: int) -> list[int]:
    """7 stops over 3 days -> [3, 2, 2]: sizes differ by at most one, the extra ones go first."""
    base = count // days
    extra = count % days
    sizes = []
    for day in range(days):
        if day < extra:
            sizes.append(base + 1)
        else:
            sizes.append(base)
    return sizes


def split_into_days(points: list[Point], days: int, start: int = 0) -> list[list[int]]:
    """
    ROUTE FIRST, CLUSTER SECOND (a classic vehicle-routing heuristic):
      1. one good route through ALL the stops (optimize_order);
      2. cut it into `days` consecutive pieces of balanced size.

    Why it gives proximity clusters: a short route visits nearby stops one
    after another, so consecutive pieces of it ARE neighbourhoods ("day 1:
    Belém; day 2: Baixa and Alfama"). And each day comes already in a good
    walking order, for free.

    Balanced by COUNT, not by distance: "3 stops a day" is what travellers
    plan with. Returns one list of indexes per day (a day can be empty when
    there are fewer stops than days).
    """
    route = optimize_order(points, start)
    sizes = balanced_sizes(len(route), days)
    pieces = []
    position = 0
    for size in sizes:
        pieces.append(route[position : position + size])
        position = position + size
    return pieces
