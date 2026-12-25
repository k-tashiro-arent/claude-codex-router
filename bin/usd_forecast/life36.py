"""Pick the cumulative USD forecast by the length of the local history: under one day, one to three days, three days or more."""

from math import isfinite

from ._compat import zip_equal
from .calendar25_model import DAY
from .curve30 import UsageCostForecast as Curve
from .simprior27 import UsageCostForecast as Mature

# First-day forecasts can retain 800 synthetic particles independently of n.
_MAX_REQUEST_PARTICLES = 250_000


def _blend(reference, recent, weight):
    if weight == 0:
        return reference
    if weight == 1:
        return recent
    return [
        (amount, probability * factor)
        for law, factor in ((reference, 1.0 - weight), (recent, weight))
        for amount, probability in law
        if probability
    ]


class UsageCostForecast:
    """Return cumulative USD marginals for both sides at the requested horizons."""

    def __init__(self, router):
        self.young = Curve(router)
        self.mature = Mature(router)

    def predict(self, events, observed_from, now, horizons, n=400, seed=0):
        if not isfinite(now) or not isfinite(observed_from) or now < observed_from:
            raise ValueError("expected finite, ordered observation times")
        age = now - observed_from
        if not isfinite(age):
            raise ValueError("expected a finite observation span")
        horizons = tuple(horizons)
        if not isinstance(n, int) or n <= 0:
            raise ValueError("expected a positive integer forecast particle count")
        if max(n, 800) * len(horizons) > _MAX_REQUEST_PARTICLES:
            raise ValueError("forecast exceeds the particle and horizon budget")
        if age < DAY:
            return self.young.predict(
                events, observed_from, now, horizons, n=n, seed=seed
            )
        if age >= 3 * DAY:
            return self.mature.predict(
                events, observed_from, now, horizons, n=n, seed=seed
            )

        # From day one to day three, blend the forecast25 law on the whole history with the
        # first-day law on the latest day. The weight of the latest day falls linearly from 1 at
        # day one to 0 at day three, where the mature forecast takes over.
        rows = [list(side) for side in events]
        reference = self.young.reference.predict(
            rows, observed_from, now, horizons, n=n, seed=seed
        )
        recent = self.young.predict(rows, now - DAY + 1, now, horizons, n=n, seed=seed)
        weight = (3 * DAY - age) / (2 * DAY)
        laws = [
            [_blend(a, b, weight) for a, b in zip_equal(left, right)]
            for left, right in zip_equal(reference["laws"], recent["laws"])
        ]
        return dict(
            horizons=horizons,
            laws=laws,
            basis=[["first-day transition"] * len(horizons) for _ in rows],
            recent_weight=weight,
        )
