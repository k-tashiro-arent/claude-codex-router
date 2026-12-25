"""Convert forecast marginals to cumulative spend paths for window routing."""

from bisect import bisect_left
from math import isfinite

from .curve30 import equal_ranks


def _anchors(horizons):
    times = tuple(horizons)
    if not times or any(not isfinite(t) or t <= 0 for t in times):
        raise ValueError("expected positive, finite forecast anchors")
    if any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("forecast anchors must be strictly increasing")
    return times


def quantile_paths(horizons, laws, n):
    """Match midpoint quantile ranks across horizons and keep paths cumulative.

    Each returned path contains one USD amount per anchor. Following
    routebridge33, carry a rank's earlier value forward if the next marginal
    would otherwise put that rank below its previous spending.
    """
    times = _anchors(horizons)
    laws = tuple(laws)
    if len(laws) != len(times) or not isinstance(n, int) or n <= 0:
        raise ValueError("expected one law per anchor and a positive path count")

    layers = []
    previous = [0.0] * n
    for law in laws:
        atoms = tuple(law)
        if any(not isfinite(x) or x < 0 or not isfinite(p) or p < 0 for x, p in atoms):
            raise ValueError("expected finite nonnegative spend and probability")
        ranks = equal_ranks(atoms, n)
        previous = [max(old, new) for old, new in zip(previous, ranks)]
        layers.append(previous)
    return [list(path) for path in zip(*layers)]


def interpolate_paths(horizons, paths, offsets):
    """Read cumulative USD paths at offsets from zero through the final anchor.

    At an anchor the path value is returned exactly. Between anchors spend
    increases linearly, starting at zero at the forecast origin.
    """
    times = _anchors(horizons)
    queries = []
    for offset in offsets:
        if not isfinite(offset) or not 0 <= offset <= times[-1]:
            raise ValueError("path offsets must be between zero and the final anchor")
        i = bisect_left(times, offset)
        start = times[i - 1] if i else 0.0
        fraction = 1.0 if offset == times[i] else (offset - start) / (times[i] - start)
        queries.append((i, fraction))

    result = []
    for path in paths:
        if len(path) != len(times):
            raise ValueError("expected one path value per forecast anchor")
        values = []
        for i, fraction in queries:
            if fraction == 1.0:
                values.append(path[i])
            else:
                before = path[i - 1] if i else 0.0
                values.append(before + (path[i] - before) * fraction)
        result.append(values)
    return result


def spend_paths(horizons, laws, models, n):
    """Read complete prefix_week scenarios at fixed probability ranks for every horizon."""
    if any(model != "prefix_week" for model in models):
        return quantile_paths(horizons, laws, n)
    weights = [p for _, p in laws[0]]
    if not weights or abs(sum(weights) - 1) > 1e-8:
        raise ValueError("invalid weekly path masses")
    indices = []
    k, cumulative = 0, weights[0]
    for j in range(n):
        rank = (j + 0.5) / n
        while cumulative < rank and k + 1 < len(weights):
            k += 1
            cumulative += weights[k]
        indices.append(k)
    return [[col[k][0] for col in laws] for k in indices]
