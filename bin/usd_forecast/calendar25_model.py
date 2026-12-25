"""Joint empirical spend paths from calendar-matched days in one local history."""

from bisect import bisect_left
from itertools import accumulate
from math import exp, fsum, isfinite, log1p
from random import Random

HOUR = 3600
DAY = 24 * HOUR

_MAX_DONOR_STEPS = 100_000
_MAX_SIMULATED_DAYS = 2_000_000


class Ledger:
    def __init__(self, events, start, end):
        rows = sorted((t, v) for t, v in events if start <= t < end)
        if any(not isfinite(v) or v < 0 for _, v in rows):
            raise ValueError("expected nonnegative finite spend")
        self.times = [t for t, _ in rows]
        self.sums = list(accumulate((v for _, v in rows), initial=0.0))

    def amount(self, start, end):
        return (
            self.sums[bisect_left(self.times, end)]
            - self.sums[bisect_left(self.times, start)]
        )


def paths(past, start, origin, horizons, n=128, seed=0):
    """Simulate paired cumulative amounts on [origin, origin+h), for every requested h."""
    age = origin - start
    hs = tuple(horizons)
    if len(past) != 2 or not isfinite(age) or age < DAY or n < 1:
        raise ValueError(
            "expected two series, at least one observed day, and positive n"
        )
    if not hs or any(not isfinite(h) or h < 0 for h in hs):
        raise ValueError("expected finite nonnegative horizons")
    day_count = int(age // DAY)
    if 3 * (day_count + 1) > _MAX_DONOR_STEPS:
        raise ValueError("forecast exceeds the budget for historical calendar donors")
    if n * int(max(hs) // DAY) > _MAX_SIMULATED_DAYS:
        raise ValueError("forecast exceeds the budget for simulated calendar days")
    series = [Ledger(events, start, origin) for events in past]

    def amount(t, span):
        return fsum(side.amount(t - span, t) for side in series)

    rate = amount(origin, age) / age
    spans = (HOUR, DAY)
    current = [amount(origin, span) for span in spans]
    donors = []
    for lag in range(1, day_count + 2):
        for offset in (-2 * HOUR, 0, 2 * HOUR):
            t = origin - lag * DAY + offset
            if t < start or t + DAY > origin:
                continue
            recency = 2 ** (-(origin - t) / (28 * DAY))
            distance = 0.0
            for span, value in zip(spans, current):
                if t - span >= start and rate > 0:
                    scale = rate * span
                    distance += abs(
                        log1p(value / scale) - log1p(amount(t, span) / scale)
                    )
            donors.append(
                (t, lag, recency * (1 if offset == 0 else 0.5), exp(-distance))
            )
    times = [d[0] for d in donors]
    weekday_boost = 3 * min(1.0, age / (28 * DAY))

    def cumulative(phase, initial):
        return list(
            accumulate(
                w
                * (1 + weekday_boost * ((lag + phase) % 7 == 0))
                * (match if initial else 1.0)
                for _, lag, w, match in donors
            )
        )

    # A new block at offset j days compares historical weekdays to origin+j days.
    weights = [cumulative(phase, False) for phase in range(7)]
    first = cumulative(0, True)
    order = sorted(range(len(hs)), key=hs.__getitem__)
    samples = []
    for member in range(n):
        rng = Random(seed + member * 1000003)
        source = times[bisect_left(first, rng.random() * first[-1])]
        result = [[0.0] * len(hs) for _ in series]
        totals = [0.0, 0.0]
        day = 0
        for j in order:
            # Keep a query at an exact day boundary in the block on its left.
            while (day + 1) * DAY < hs[j]:
                for side, ledger in enumerate(series):
                    totals[side] += ledger.amount(source, source + DAY)
                day += 1
                keep = rng.random() < 0.5
                if keep and source + 2 * DAY <= origin:
                    source += DAY
                else:
                    cdf = weights[day % 7]
                    source = times[bisect_left(cdf, rng.random() * cdf[-1])]
            width = hs[j] - day * DAY
            for side, ledger in enumerate(series):
                result[side][j] = totals[side] + ledger.amount(source, source + width)
        samples.append(result)
    return samples
