"""
ROUTE PLANNING (Phase 5): pure functions on a list of points. No database,
no FastAPI: tests/test_route_planning.py checks them with Hypothesis.

    route legs and totals         what /route answers
    nearest neighbour + 2-opt     what /optimize proposes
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

FIXED START, OPEN END. The first stop stays first (where you start the
day: often the hotel, or the stop you already planned first), and the
route doesn't come back to it: a walking day ends wherever it ends.
So 2-opt never moves position 0, and the last leg has no "D".

NEVER WORSE THAN WHAT YOU HAVE. 2-opt also runs on the traveller's own
order, and the shorter of the two results wins. A hand-planned order that
is already good is kept (and the app proposes nothing to change).
"""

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


def optimize_order(points: list[Point], start: int = 0) -> list[int]:
    """
    The proposed visiting order, as indexes into `points` (which are in
    the CURRENT order). `start` stays first.

    Two candidates, both polished by 2-opt:
      - nearest neighbour from the start;
      - the current order (with the start moved to the front).
    The shorter wins; on a tie, the current order (no pointless moves).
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
    polished_current = two_opt(current, matrix)
    polished_greedy = two_opt(nearest_neighbour(matrix, start), matrix)

    if path_length(polished_greedy, matrix) < path_length(polished_current, matrix) - EPSILON_M:
        return polished_greedy
    return polished_current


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
