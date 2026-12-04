"""
FROM "THE NEW ORDER" TO THE FEWEST MOVE_STOP OPERATIONS (Phase 5).

/optimize and /split-days PROPOSE an order; the app applies it as normal
MOVE_STOP operations (so it syncs to everyone, and Undo works like for any
drag). Which stops need a new sort key?

    current:   A(B)  B(F)  C(K)  D(P)  E(T)      (sort keys in brackets)
    proposed:  A     C     B     D     E

Re-keying all five would work, but it's 5 operations, 5 history lines,
and 5 changes on every member's phone. Only B really moved: A, C, D, E are
still in increasing key order, so they can KEEP their keys, and B gets a
new key between C's and D's. 1 operation.

THE STOPS THAT KEEP THEIR KEYS = THE LONGEST INCREASING SUBSEQUENCE (LIS)
of the current keys, read in the proposed order. Any increasing
subsequence can stay put; the LONGEST one leaves the fewest to move. Every
other stop gets a fresh key in the gap between its kept neighbours
(fractional_index.keys_between: a run of 3 movers in one gap gets 3 keys).

The textbook LIS is O(n log n); this is the O(n²) version (for each
position, the longest increasing run ending there), plenty for 100 stops
and much easier to read.

Kotlin analogy: like DiffUtil working out the minimal moves for a
RecyclerView, instead of notifyDataSetChanged().
"""

from app.domain.fractional_index import InvalidKeyError, keys_between, keys_for


def longest_increasing_positions(values: list) -> set[int]:
    """The POSITIONS of one longest strictly increasing subsequence of `values`."""
    count = len(values)
    if count == 0:
        return set()
    # length[i] = the longest increasing run that ENDS at position i;
    # previous[i] = the position before i in that run (-1: i starts it).
    length = [1] * count
    previous = [-1] * count
    for i in range(count):
        for j in range(i):
            if values[j] < values[i] and length[j] + 1 > length[i]:
                length[i] = length[j] + 1
                previous[i] = j
    # Walk back from where the longest run ends.
    end = 0
    for i in range(count):
        if length[i] > length[end]:
            end = i
    positions = set()
    while end != -1:
        positions.add(end)
        end = previous[end]
    return positions


def new_keys(proposed: list[tuple[object, str]]) -> dict[object, str]:
    """
    `proposed`: (stop id, its CURRENT sort key), in the PROPOSED order.
    Returns {stop id: new key} for the stops that must move: empty when the
    proposed order is already the current one.

    Stops are ordered by (sort_key, id) (app/models/trip.py), so the LIS
    compares (key, id) pairs: two stops can share a key.

    One rare case can't be filled: two kept neighbours with the SAME key
    (only the id tells them apart) leave no room between them. Then every
    stop gets a fresh key: still correct, just more operations.
    """
    ordered = []
    for stop_id, key in proposed:
        ordered.append((key, stop_id))
    kept = longest_increasing_positions(ordered)

    result = {}
    position = 0
    previous_key = None  # the key of the last KEPT stop before the current run
    count = len(proposed)
    try:
        while position < count:
            if position in kept:
                previous_key = proposed[position][1]
                position = position + 1
                continue
            # A run of stops to move: up to the next kept stop (or the end).
            run_end = position
            while run_end < count and run_end not in kept:
                run_end = run_end + 1
            next_key = proposed[run_end][1] if run_end < count else None
            fresh = keys_between(previous_key, next_key, run_end - position)
            for offset in range(run_end - position):
                result[proposed[position + offset][0]] = fresh[offset]
            position = run_end
    except InvalidKeyError:
        result = {}
        fresh = keys_for(count)
        for index in range(count):
            stop_id, key = proposed[index]
            if key != fresh[index]:
                result[stop_id] = fresh[index]
    return result
