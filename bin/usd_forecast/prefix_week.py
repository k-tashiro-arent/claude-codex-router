"""Coherent cumulative spend paths for mature local histories up to one week."""
from math import fsum, isfinite

from .calendar25_model import DAY, Ledger, paths
from .life36 import _MAX_REQUEST_PARTICLES
from .life36 import UsageCostForecast as Lifecycle
from .paired26_model import historical_starts
from .simprior27 import WEIGHT

WEEK = 7 * DAY
MODEL = "prefix_week"


def _couple(size, weekly_amounts, weights):
    """Split path masses at matching first-day cumulative probability ranks."""
    order = sorted(range(len(weights)), key=weekly_amounts.__getitem__)
    i = j = 0
    left, right = 1 / size, weights[order[0]]
    pairs = []
    while i < size and j < len(order):
        mass = min(left, right)
        if mass > 0:
            pairs.append((i, order[j], mass))
        left -= mass
        right -= mass
        if left <= 1e-14:
            i += 1
            left = 1 / size
        if right <= 1e-14:
            j += 1
            if j < len(order):
                right = weights[order[j]]
    if abs(fsum(p for _, _, p in pairs) - 1) > 1e-9:
        raise ValueError("invalid first-day coupling mass")
    return pairs


def _first_day(router, history, now, near, n, seed):
    # Always draw to the same terminal and seed, including for singleton queries.
    # Batch long lists using the same work limit as a 100-point display window.
    if not router._analog_within_budget(history, now, [DAY] * 101, n, paths=True):
        return None
    parts = {}
    for i in range(0, max(1, len(near)), 100):
        offsets = near[i:i + 100] + [DAY]
        sample = router.forecast_paths(history, now, offsets, n=n, seed=seed)
        if not sample:
            return None
        for j, h in enumerate(offsets):
            parts[h] = [max(0.0, path[j]) for path in sample]
    return parts


def _weekly_laws(router, history, native_history, start, now, horizons, n, seed):
    grid = sorted(set(horizons) | {DAY})
    if (2 * n + int((now - start) // DAY)) * len(grid) > 2 * _MAX_REQUEST_PARTICLES:
        raise ValueError("forecast exceeds the weekly path budget")
    draws = paths(history, start, now, grid, n=n, seed=seed)
    books = [Ledger(side, start, now) for side in history]
    donors = [(stamp, w) for stamp, _, w in historical_starts(books, start, now) if stamp + WEEK <= now]
    total = fsum(w for _, w in donors)
    weights = [(1 - WEIGHT) / n] * n + [w / total * WEIGHT for _, w in donors]
    near = [h for h in grid if 0 < h < DAY]
    result = [[], []]
    basis = []
    for s, book in enumerate(books):
        def tail(j):
            h = grid[j]
            return [draw[s][j] for draw in draws] + [book.amount(stamp, stamp + h) for stamp, _ in donors]

        first = _first_day(router, native_history[s], now, near, n, seed)
        day = tail(grid.index(DAY))
        if first is not None:
            order = sorted(range(n), key=first[DAY].__getitem__)
            pairs = [(order[i], k, p) for i, k, p in _couple(n, day, weights)]
        basis.append("first-day native paths with weekly increments" if first is not None else "calendar and complete weekly paths")
        columns = {}
        for j, h in enumerate(grid):
            if first is None:
                law = list(zip(tail(j), weights))
            elif h == 0:
                law = [(0.0, p) for _, _, p in pairs]
            elif h <= DAY:
                law = [(first[h][i], p) for i, _, p in pairs]
            else:
                amounts = tail(j)
                law = [(first[DAY][i] + max(0., amounts[k] - day[k]), p) for i, k, p in pairs]
            columns[h] = law
        result[s] = [columns[h] for h in horizons]
    return result, basis


class UsageCostForecast:
    def __init__(self, router):
        self.router = router
        self.lifecycle = Lifecycle(router)

    def predict(self, events, observed_from, now, horizons, n=400, seed=0, native_history=None):
        hs = tuple(horizons)
        if not hs or not all(isfinite(h) and h >= 0 for h in hs):
            raise ValueError("expected finite nonnegative horizons")
        if not isinstance(n, int) or n <= 0 or max(n, 800) * len(hs) > _MAX_REQUEST_PARTICLES:
            raise ValueError("invalid particle count or horizon budget")
        age = now - observed_from
        if not isfinite(age) or age < 28 * DAY or min(hs) > WEEK:
            return self.lifecycle.predict(events, observed_from, now, hs, n, seed)
        rows = [sorted((t, x) for t, x in side if observed_from <= t < now and x is not None) for side in events]
        if len(rows) != 2:
            raise ValueError("expected two local histories")
        short = sorted({h for h in hs if h <= WEEK})
        long = sorted(set(hs) - set(short))
        # The router's cost records may go back further on one side than the period both
        # sides cover. The first-day paths (router.forecast_paths) use each side's longer history.
        native = rows if native_history is None else native_history
        laws, basis = _weekly_laws(self.router, rows, native, observed_from, now, short, n, seed)
        legacy = self.lifecycle.predict(rows, observed_from, now, long, n, seed) if long else None
        result = dict(horizons=hs, laws=[], basis=[], models=[MODEL if h <= WEEK else "life36" for h in hs])
        for s in range(2):
            lookup = dict(zip(short, laws[s]))
            tags = dict.fromkeys(short, basis[s])
            if legacy:
                lookup.update(zip(long, legacy["laws"][s]))
                tags.update(zip(long, legacy["basis"][s]))
            result["laws"].append([lookup[h] for h in hs])
            result["basis"].append([tags[h] for h in hs])
        return result
