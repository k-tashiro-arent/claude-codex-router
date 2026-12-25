"""Cumulative known-price spending forecasts from a local history."""

from bisect import bisect_right
from itertools import accumulate, chain
from math import ceil, isfinite
from random import Random

from .calendar25_model import DAY, paths
from .support25_model import calendar_fraction, distributions

_MAX_NATIVE_DRAWS = 8_000_000


class SingletonRouter:
    """Reuse a side's fit of the router's Analog forecast (router.py) for one horizon at a time, with a bound on the number of draws."""

    def __init__(self, router):
        self.router = router
        self.rows = None
        self.t = None
        self.draws_remaining = _MAX_NATIVE_DRAWS

    def component(self, model, h, n, seed):
        if not model.grid:
            return None
        width = min(h, (model.t - model.first) / 2)
        blocks = ceil(h / width - 1e-9)
        draws = blocks * n
        if draws > self.draws_remaining:
            raise ValueError(
                "forecast exceeds the native draw budget for the available history"
            )
        self.draws_remaining -= draws
        if draws <= 65536:
            return model.predict([h], n, seed)[0]
        m = bisect_right(model.grid, model.t - width)
        weights = model._weights(m) if m else []
        if not weights or sum(weights) <= 0:
            return None
        cumulative = list(accumulate(weights))
        support = [model.cum.at(t + width) - model.cum.at(t) for t in model.grid[:m]]
        rng = Random(seed)

        def pieces():
            for begin in range(0, blocks, 2048):
                yield rng.choices(
                    support, cum_weights=cumulative, k=min(2048, blocks - begin)
                )

        return [
            sum(chain.from_iterable(pieces())) * h / (blocks * width) for _ in range(n)
        ]

    def forecast(self, rows, t, offsets, n=400, seed=0):
        (h,) = offsets
        if h == 0:
            return [[0.0]]
        if not rows:
            return [None]
        if self.rows is not rows or self.t != t:
            self.rows, self.t = rows, t
            self.conditioned = self.router.Analog().fit(rows, t)
            self.plain = self.router.Analog(plain=True).fit(rows, t)
        a = self.component(self.conditioned, h, n, seed)
        b = self.component(self.plain, h, n, seed + 1)
        if not a or not b:
            return [a or b]
        k = round(n * self.router.FC_MIX / (self.router.FC_MIX + (t - rows[0][0]) / h))
        return [a[: n - k] + b[:k]]


class UsageCostForecast:
    """Predict two side-specific marginal laws from local price-tagged events.

    Pass the actual observation start and sorted or unsorted (epoch seconds, USD)
    rows for each provider. Each side returns one list of (USD, probability) atoms
    per requested horizon, plus the basis for that law. No registration data or
    fitted parameters from other real users are required.
    """

    def __init__(self, router):
        self.router = router
        self.prior = None

    def predict(self, events, observed_from, now, horizons, n=400, seed=0):
        hs = tuple(horizons)
        if (
            not hs
            or not all(isfinite(h) and h >= 0 for h in hs)
            or len(events) != 2
            or not isfinite(now)
            or not isfinite(observed_from)
            or now < observed_from
            or not isinstance(n, int)
            or n <= 0
        ):
            raise ValueError(
                "expected two histories, finite observation times and nonnegative horizons"
            )
        age = now - observed_from
        past = [
            sorted(
                (t, v) for t, v in side if observed_from <= t < now and v is not None
            )
            for side in events
        ]
        if any(not isfinite(v) or v < 0 for side in past for _, v in side):
            raise ValueError("spend must be finite and nonnegative")
        if age < DAY:
            from .cold25_model import repeating_paths
            from .startup23_forecast import StartupForecast

            if self.prior is None:
                self.prior = StartupForecast(self.router)
            sample = repeating_paths(self.prior, past, observed_from, now, hs)
            output = [
                [[(p[s][j], 1 / len(sample)) for p in sample] for j in range(len(hs))]
                for s in (0, 1)
            ]
            basis = [
                [
                    "synthetic reference with local prefix"
                    if age
                    else "synthetic prior"
                    for _ in hs
                ]
                for _ in past
            ]
        else:
            native, output = distributions(
                SingletonRouter(self.router), past, observed_from, now, hs, n, seed
            )
            missing = sorted(
                {h for side in output for h, law in zip(hs, side) if law is None}
            )
            fallback = (
                paths(past, observed_from, now, missing, n, seed) if missing else []
            )
            indices = {h: j for j, h in enumerate(missing)}
            basis = []
            for s, side in enumerate(output):
                tags = []
                for j, h in enumerate(hs):
                    if side[j] is None:
                        side[j] = [(p[s][indices[h]], 1 / n) for p in fallback]
                    if native[s][j] is None:
                        tags.append("local completed days")
                    elif calendar_fraction(age, h) > 0:
                        tags.append("local native and calendar mixture")
                    else:
                        tags.append("local native")
                basis.append(tags)
        return dict(horizons=hs, laws=output, basis=basis)
