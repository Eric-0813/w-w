"""Stress-test the fitted ranking against changes to its comparable issuers."""
from itertools import combinations
from math import fsum, isclose


MIN_PEERS_FOR_DIRECTION = 6


def rank_contribution(target, peer):
    if isclose(peer, target, abs_tol=1e-12, rel_tol=1e-10):
        return 0.5
    return int(peer < target)


def score_bounds(target_values, peers, weights):
    """Bound the original score on a fixed peer set with missing inputs."""
    if len(peers) < 2:
        return None
    limits = []
    for index, target in enumerate(target_values):
        values = [peer[index] for peer in peers if peer[index] is not None]
        if target is None or not values:
            limits.append((0.0, 100.0))
            continue
        known = sum(rank_contribution(target, peer) for peer in values)
        missing = len(peers) - len(values)
        limits.append((100 * known / len(peers), 100 * (known + missing) / len(peers)))
    return dict(
        low=max(0.0, fsum(weight * low for weight, (low, _) in zip(weights, limits))),
        high=min(100.0, fsum(weight * high for weight, (_, high) in zip(weights, limits))),
        factors=limits,
        peer_count=len(peers),
    )


def peer_sensitivity(target_values, peers, weights):
    """Compare the published score with each one- and two-peer omission.

    The caller supplies complete vectors after screening for comparability.
    Omitting two peers is tested only if at least four remain.
    """
    ordered = sorted(peers, key=lambda peer: peer[0])
    count = len(ordered)
    sufficient = count >= MIN_PEERS_FOR_DIRECTION
    checks = []
    single_removals = pair_removals = 0
    if count >= 3:
        axes = tuple(zip(*(values for _, values in ordered)))
        wins = [
            tuple(rank_contribution(target, value) for value in axis)
            for target, axis in zip(target_values, axes)
        ]
        totals = [sum(axis) for axis in wins]
        indices = range(count)
        for size in (1, 2) if sufficient else (1,):
            for excluded in combinations(indices, size):
                ranks = [100 * (total - sum(axis[i] for i in excluded)) / (count - size)
                         for axis, total in zip(wins, totals)]
                checks.append({
                    "omitted": "、".join(ordered[i][0] for i in excluded),
                    "score": min(100.0, fsum(rank * weight for rank, weight in zip(ranks, weights))),
                    "equal_score": fsum(ranks) / len(ranks),
                })
        single_removals = count
        pair_removals = len(checks) - single_removals
    return {
        "peer_checks": checks,
        "peer_coverage": {
            "count": count, "sufficient": sufficient,
            "single_removals": single_removals, "pair_removals": pair_removals,
        },
    }
