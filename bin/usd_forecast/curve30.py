"""A monotone marginal spending forecast for every first-day horizon."""

from bisect import bisect_left
from math import fsum, isfinite

from ._compat import zip_equal
from .episode29 import UsageCostForecast as Episodes
from .firstday28 import UsageCostForecast as Firstday

DAY = 86400
NEAR = (300, 37 * 60, 2 * 3600, 5 * 3600)
FAR = (DAY, 3 * DAY, 7 * DAY, 14 * DAY, 28 * DAY)


def equal_ranks(law, n):
    atoms = sorted((x, p) for x, p in law if p > 0)
    mass = fsum(p for _, p in atoms)
    if not atoms or abs(mass - 1) > 1e-8:
        raise ValueError("invalid forecast probability mass")
    j = 0
    total = atoms[0][1]
    out = []
    for i in range(n):
        rank = (i + 0.5) * mass / n
        while total < rank and j + 1 < len(atoms):
            j += 1
            total += atoms[j][1]
        out.append(atoms[j][0])
    return out


def interpolate(times, curves, h):
    if h == 0:
        return curves[0]
    i = min(bisect_left(times, h), len(times) - 1)
    if times[i] == h:
        return curves[i]
    fraction = (h - times[i - 1]) / (times[i] - times[i - 1])
    amounts = [a + (b - a) * fraction for a, b in zip_equal(curves[i - 1], curves[i])]
    # Beyond the final knot different slopes can change the ordering of ranks.
    if h > times[-1]:
        if any(not isfinite(amount) for amount in amounts):
            raise ValueError("forecast extrapolation exceeds the finite USD range")
        return sorted(amounts)
    return amounts


class UsageCostForecast:
    def __init__(self, router):
        self.episodes = Episodes(router)
        self.firstday = Firstday(router)
        self.reference = self.episodes.incumbent

    def predict(self, events, observed_from, now, horizons, n=400, seed=0):
        request = tuple(horizons)
        if (
            len(events) != 2
            or not request
            or not all(isfinite(h) and h >= 0 for h in request)
            or not isfinite(observed_from)
            or not isfinite(now)
            or observed_from > now
            or not isinstance(n, int)
            or n <= 0
        ):
            raise ValueError(
                "invalid observation interval, streams, probability resolution or horizons"
            )
        past = [
            sorted(
                (t, x) for t, x in side if observed_from <= t < now and x is not None
            )
            for side in events
        ]
        if any(not isfinite(x) or x < 0 for side in past for _, x in side):
            raise ValueError("spending amounts must be finite and nonnegative")
        if now - observed_from >= DAY or not any(
            x > 0 for side in past for _, x in side
        ):
            return self.reference.predict(past, observed_from, now, request, n, seed)
        near = self.episodes.predict(past, observed_from, now, NEAR, n, seed)["laws"]
        times = (0,) + NEAR
        sources = [list(side) for side in near]
        if max(request) > NEAR[-1]:
            times += FAR
            far = self.firstday.predict(past, observed_from, now, FAR, n, seed)["laws"]
            for side, addition in zip_equal(sources, far):
                side.extend(addition)
        laws, corrections = [], []
        for side in sources:
            curves = [[0.0] * n]
            changed = []
            for law in side:
                ranks = equal_ranks(law, n)
                previous = curves[-1]
                changed.append(sum(x < last for x, last in zip(ranks, previous)))
                curves.append([max(x, last) for x, last in zip(ranks, previous)])
            by_time = {
                h: [(x, 1 / n) for x in interpolate(times, curves, h)]
                for h in set(request)
            }
            laws.append([by_time[h] for h in request])
            corrections.append(changed)
        return dict(
            horizons=request,
            laws=laws,
            basis=[["first-day cumulative quantiles"] * len(request) for _ in past],
            knot_seconds=times[1:],
            raised_ranks=corrections,
        )
