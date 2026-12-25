"""Adapt a bank of paired cost paths from money and occupied hours before a timer."""

from dataclasses import dataclass
from math import ceil, exp, fsum, isfinite, log, log1p
from statistics import median

HOUR = 3600


@dataclass(frozen=True)
class Prefix:
    seconds: float
    bins: tuple


def make_prefix(events, start, origin):
    """Relative hours from first observation."""
    duration = origin - start
    if not isfinite(duration) or duration < 0 or len(events) != 2:
        raise ValueError("expected a finite observation interval and two sides")
    cells = [([], []) for _ in range(ceil(duration / HOUR))]
    for side, rows in enumerate(events):
        for stamp, value in rows:
            if start <= stamp < origin and value is not None:
                cell = cells[int((stamp - start) // HOUR)]
                if not isfinite(value) or value < 0:
                    raise ValueError("expected a finite nonnegative priced amount")
                if value:
                    cell[side].append(value)
    return Prefix(duration, tuple(tuple(map(fsum, cell)) for cell in cells))


def _features(prefix):
    # Counts describe activity separately on each side in the latest 24 bins and earlier.
    counts = [0, 0, 0, 0]
    dollars = []
    recent = len(prefix.bins) - 24
    for i, (a, b) in enumerate(prefix.bins):
        offset = 0 if i >= recent else 2
        counts[offset] += a > 0
        counts[offset + 1] += b > 0
        if a or b:
            dollars.append(a + b)
    return tuple(map(log1p, counts)), len(dollars), fsum(dollars)


def parameters(bank, target):
    """Weights and path multipliers, identical across future horizons and sides."""
    if not bank or any(p.seconds != target.seconds for p in bank):
        raise ValueError(
            "a nonempty bank with the same elapsed observation time is required"
        )
    target_shape, hours, amount = _features(target)
    donors = [_features(p) for p in bank]
    raw = [
        exp(-fsum(abs(x - y) for x, y in zip(target_shape, shape)))
        for shape, _, _ in donors
    ]
    total = fsum(raw)
    weights = [w / total for w in raw]
    unit_logs = [log(value / n) for _, n, value in donors if n]
    factors = [1.0] * len(bank)
    if hours and unit_logs:
        reference = median(unit_logs)
        # Four occupied hours of shrinkage on each log-dollar estimate. A donor
        # without any positive hour inherits the bank reference for this feature.
        target_log = reference + (log(amount / hours) - reference) * hours / (hours + 4)
        for i, (_, n, value) in enumerate(donors):
            donor_log = (
                reference + (log(value / n) - reference) * n / (n + 4)
                if n
                else reference
            )
            factors[i] = exp(max(-log(16), min(log(16), target_log - donor_log)))
    return list(zip(weights, factors))
