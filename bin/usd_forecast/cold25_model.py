"""First-day forecasts from locally generated artificial reference paths."""

from math import isfinite

from .path23_model import DAY

WEEK = 7 * DAY
DIRECT = 2 * WEEK


def repeating_paths(model, past, start, origin, horizons):
    """Return equiprobable paired particles with the forecast25 repeating tail."""
    hs = tuple(horizons)
    age = origin - start
    if not (
        isfinite(age)
        and 0 <= age < DAY
        and len(past) == 2
        and hs
        and all(isfinite(h) and h >= 0 for h in hs)
    ):
        raise ValueError(
            "expected two sides, less than one day of exposure, and finite offsets"
        )
    terms = {h: divmod(h - DIRECT, WEEK) for h in hs if h > DIRECT}
    checkpoints = sorted(
        (
            {min(h, DIRECT) for h in hs}
            | ({WEEK} if terms else set())
            | {WEEK + part for _, part in terms.values()}
        )
    )
    index = {h: i for i, h in enumerate(checkpoints)}
    visible = tuple(
        tuple((t, x) for t, x in rows if start <= t < origin) for rows in past
    )
    base = model.paths(visible, start, origin, checkpoints)
    repeated = []
    for pair in base:
        tile = []
        for amounts in pair:
            after = [amounts[index[min(h, DIRECT)]] for h in hs]
            for j, h in enumerate(hs):
                if h in terms:
                    whole, part = terms[h]
                    wk2 = max(0.0, amounts[index[DIRECT]] - amounts[index[WEEK]])
                    fraction = max(
                        0.0, amounts[index[WEEK + part]] - amounts[index[WEEK]]
                    )
                    after[j] += whole * wk2 + fraction
                    if not isfinite(after[j]):
                        raise ValueError(
                            "forecast extrapolation exceeds the finite USD range"
                        )
            tile.append(after)
        repeated.append(tile)
    return repeated
