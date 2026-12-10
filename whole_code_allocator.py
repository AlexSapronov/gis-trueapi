"""Shared deterministic assignment of indivisible KMs to accounting quantity bins."""
from functools import lru_cache


def _assign_whole_codes_to_gtd_bins(scans, capacities, state_limit=100_000):
    """Place as many complete KMs as possible into accounting GTD buckets.

    Exact search is used for normal-sized batches. A deterministic best-fit
    fallback keeps large warehouse batches bounded in runtime.
    """
    order = sorted(range(len(scans)), key=lambda i: (-scans[i]['quantity'], i))

    if len(order) <= 64:
        class SearchLimit(Exception):
            pass

        visited = 0

        @lru_cache(maxsize=state_limit)
        def solve(position, remaining):
            nonlocal visited
            visited += 1
            if visited > state_limit:
                raise SearchLimit
            if position == len(order):
                return 0, ()

            scan_index = order[position]
            quantity = scans[scan_index]['quantity']
            skipped_count, skipped_choices = solve(position + 1, remaining)
            best_count = skipped_count
            best_choices = (-1,) + skipped_choices

            # Best-fit first; equal residual capacities are interchangeable.
            seen_capacities = set()
            candidates = sorted(
                (index for index, capacity in enumerate(remaining) if capacity >= quantity),
                key=lambda index: (remaining[index] - quantity, index),
            )
            for index in candidates:
                if remaining[index] in seen_capacities:
                    continue
                seen_capacities.add(remaining[index])
                updated = list(remaining)
                updated[index] -= quantity
                count, choices = solve(position + 1, tuple(updated))
                count += 1
                # On a tie prefer keeping the larger, earlier item whole.
                if count > best_count or (count == best_count and best_choices[0] == -1):
                    best_count = count
                    best_choices = (index,) + choices
            return best_count, best_choices

        try:
            _, choices = solve(0, tuple(capacities))
            assigned = {}
            remaining = list(capacities)
            for position, bin_index in enumerate(choices):
                if bin_index < 0:
                    continue
                scan_index = order[position]
                assigned[scan_index] = bin_index
                remaining[bin_index] -= scans[scan_index]['quantity']
            return assigned, remaining
        except SearchLimit:
            pass

    # Large batches: compare several deterministic best-fit strategies.
    item_orders = [
        order,
        sorted(range(len(scans)), key=lambda i: (scans[i]['quantity'], i)),
        list(range(len(scans))),
    ]
    bin_orders = [
        list(range(len(capacities))),
        sorted(range(len(capacities)), key=lambda i: capacities[i]),
        sorted(range(len(capacities)), key=lambda i: capacities[i], reverse=True),
    ]
    best_score = None
    best_assignment, best_remaining = {}, list(capacities)
    for item_order in item_orders:
        for bin_order in bin_orders:
            for tight_fit in (True, False):
                remaining = list(capacities)
                assigned = {}
                for scan_index in item_order:
                    quantity = scans[scan_index]['quantity']
                    fitting = [i for i in bin_order if remaining[i] >= quantity]
                    if not fitting:
                        continue
                    if tight_fit:
                        chosen = min(fitting, key=lambda i: (remaining[i] - quantity, i))
                    else:
                        chosen = max(fitting, key=lambda i: (remaining[i], -i))
                    assigned[scan_index] = chosen
                    remaining[chosen] -= quantity
                score = (
                    len(assigned),
                    -sum(value > 0 for value in remaining),
                    sum(value * value for value in remaining),
                )
                if best_score is None or score > best_score:
                    best_score = score
                    best_assignment, best_remaining = assigned, remaining
    return best_assignment, best_remaining
