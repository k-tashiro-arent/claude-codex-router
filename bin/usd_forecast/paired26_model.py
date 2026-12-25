"""Marginal spend distributions from complete paired historical intervals."""

from math import exp, fsum, isfinite, log1p

from .calendar25_model import DAY, Ledger

_MAX_DONOR_QUERIES = 250_000


def historical_starts(series, start, origin):
    """Historical starts in increasing lag order, with recency and paired-state weights."""
    age = origin - start
    donor_stop = int(age // DAY) - 6
    spans = (DAY, 7 * DAY)
    rates = [book.amount(start, origin) / age if age else 0.0 for book in series]

    def state(stamp):
        return tuple(
            log1p(book.amount(stamp - span, stamp) / (rate * span)) if rate > 0 else 0.0
            for book, rate in zip(series, rates)
            for span in spans
        )

    current = state(origin)
    donors = []
    for lag in range(1, donor_stop):
        stamp = origin - lag * DAY
        recency = 2 ** (-lag / 28)
        distance = fsum(abs(a - b) for a, b in zip(state(stamp), current)) / 2
        weight = recency * (4 if lag % 7 == 0 else 1) * exp(-distance)
        donors.append((stamp, recency, weight))
    return donors


def laws(past, start, origin, horizons):
    hs = tuple(horizons)
    if (
        len(past) != 2
        or not hs
        or not isfinite(start)
        or not isfinite(origin)
        or start > origin
        or any(not isfinite(h) or h < 0 for h in hs)
    ):
        raise ValueError("expected two histories and finite nonnegative horizons")
    age = origin - start
    donor_stop = int(age // DAY) - 6
    unique_horizons = set(hs)
    if max(0, donor_stop - 1) * len(unique_horizons) > _MAX_DONOR_QUERIES:
        raise ValueError("forecast exceeds the budget for paired historical intervals")
    series = [Ledger(rows, start, origin) for rows in past]
    donors = historical_starts(series, start, origin)

    by_horizon = {}
    for h in unique_horizons:
        if h == 0:
            by_horizon[h] = {
                arm: [[(0.0, 1.0)], [(0.0, 1.0)]] for arm in ("plain", "paired")
            }
            continue
        eligible = [row for row in donors if row[0] + h <= origin]
        amounts = [
            [book.amount(stamp, stamp + h) for stamp, _, _ in eligible]
            for book in series
        ]
        result = {}
        for idx, arm in enumerate(("plain", "paired"), 1):
            weights = [row[idx] for row in eligible]
            total = fsum(weights)
            result[arm] = (
                [list(zip(side, (w / total for w in weights))) for side in amounts]
                if total
                else [None, None]
            )
        by_horizon[h] = result
    return {
        arm: [[by_horizon[h][arm][s] for h in hs] for s in range(2)]
        for arm in ("plain", "paired")
    }
