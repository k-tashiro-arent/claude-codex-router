"""Boundary-anchored, paired cost paths for newly observed users."""

from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate
from math import isfinite
from random import Random

from ._compat import zip_equal
from .startbank22_paths import CostPath

DAY = 86400


@dataclass
class Ledger:
    origin: float
    followup: float
    sides: tuple

    @classmethod
    def from_events(cls, events, origin, followup):
        return cls(
            origin,
            followup,
            tuple(
                CostPath.from_sorted_events(
                    (
                        (t, c)
                        for t, c in rows
                        if origin <= t < origin + followup and c is not None
                    ),
                    origin,
                    origin + followup,
                )
                for rows in events
            ),
        )

    def amount(self, side, lo, hi):
        if not 0 <= lo <= hi <= self.followup:
            raise ValueError("offsets outside available evidence")
        s = self.sides[side]
        return s.before(self.origin + hi) - s.before(self.origin + lo)


def predict(router, past, start, origin, donors, params, offsets, n=400):
    """One preassigned member ID for both roles and every legal horizon."""
    if any(
        not isfinite(h) or h < 0 or any(h > d.followup for d in donors) for h in offsets
    ):
        raise ValueError("forecast beyond donor follow-up")
    if not donors or len(params) != len(donors) or n < 2 or not offsets:
        raise ValueError("expected horizons, donor laws, and at least two members")
    age = origin - start
    cut = min(5 * 3600.0, age / 2)
    if cut <= 0:
        raise ValueError("use first-input bank at zero age")
    clipped = tuple(sorted({min(h, cut) for h in offsets} | {cut}))
    short_index = {h: i for i, h in enumerate(clipped)}
    cumulative = list(accumulate(w for w, _ in params))
    cumulative[-1] = 1.0
    selected = [bisect_left(cumulative, (i + 0.5) / n) for i in range(n)]
    near = []
    for side in (0, 1):
        events = [
            (t, c) for t, c in past[side] if start <= t < origin and c is not None
        ]
        raw = router.forecast_paths(events, origin, clipped, n=n, seed=37)
        if raw is None:
            near.append(
                [
                    [params[k][1] * donors[k].amount(side, 0, h) for h in clipped]
                    for k in selected
                ]
            )
            continue
        # Random keys only break ties at the boundary, never inspect the suffix.
        rng = Random(93214)
        ties = [rng.random() for _ in selected]
        rank = sorted(
            range(n),
            key=lambda i: (
                params[selected[i]][1] * donors[selected[i]].amount(side, 0, cut),
                ties[i],
            ),
        )
        paired = [None] * n
        for i, path in zip_equal(rank, sorted(raw, key=lambda p: p[-1])):
            paired[i] = path
        near.append(paired)
    forecasts = []
    for i, k in enumerate(selected):
        member = []
        for s in (0, 1):
            prefix = near[s][i]
            donor_path = []
            for h in offsets:
                base = max(0.0, prefix[short_index[min(h, cut)]])
                extra = params[k][1] * donors[k].amount(s, cut, h) if h > cut else 0.0
                donor_path.append(base + extra)
            member.append(donor_path)
        forecasts.append(member)
    return forecasts
