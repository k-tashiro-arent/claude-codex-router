"""Limit calendar mixing to horizons with few non-overlapping examples in local history."""

from math import isfinite

from .calendar25_model import DAY, HOUR, paths

CUT = 5 * HOUR


def _inputs(past, start, origin, horizons):
    hs = tuple(horizons)
    if not hs or not all(isfinite(h) and h >= 0 for h in hs):
        raise ValueError("expected finite nonnegative horizons")
    if not isfinite(start) or not isfinite(origin) or start > origin or len(past) != 2:
        raise ValueError("expected a finite observation interval and two event streams")
    rows = [sorted((t, v) for t, v in side if start <= t < origin) for side in past]
    return rows, hs


def calendar_fraction(age, horizon):
    if age < DAY or horizon <= CUT:
        return 0.0
    length = max(0.0, min(1.0, 4 * horizon / age - 1.0))
    ramp = min(1.0, (horizon - CUT) / (DAY - CUT))
    return 0.5 * ramp * length


def distributions(router, past, start, origin, horizons, n=400, seed=0):
    """Return native and candidate laws, sharing native atoms outside supported conditions."""
    rows, hs = _inputs(past, start, origin, horizons)
    age = origin - start
    weights = {h: calendar_fraction(age, h) for h in hs}
    targets = sorted(h for h in weights if weights[h] > 0)
    sample = paths(rows, start, origin, targets, n, seed) if targets else []
    index = {h: j for j, h in enumerate(targets)}
    native, forecasts = [], []
    for s, side in enumerate(rows):
        series = {}
        for h, w in weights.items():
            raw = router.forecast(side, origin, [h], n=n, seed=seed)[0] if h else [0.0]
            law = [(v, 1 / len(raw)) for v in raw] if raw else None
            if w:
                if not law:
                    w = 1.0
                mixed = [(v, p * (1 - w)) for v, p in (law or [])]
                mixed.extend((path[s][index[h]], w / n) for path in sample)
            else:
                mixed = law
            series[h] = law, mixed
        native.append([series[h][0] for h in hs])
        forecasts.append([series[h][1] for h in hs])
    return native, forecasts
