"""Fixed artificial donor generation for first-day forecasts."""

from math import exp, fsum
from random import Random

START = 1764583200
DONOR_PLAN = (
    ("launch", 10),
    ("persistent", 14),
    ("sparse", 10),
    ("delayed", 14),
    ("regular", 24),
)
DONOR_SEED = 710241


def _generate(group, seed):
    rng = Random(seed)
    events = ([], [])
    main = rng.randrange(2)
    budget_rate = exp(rng.gauss(-0.4, 0.64))
    offset = rng.randrange(5)
    habit = exp(rng.gauss(0, 0.35))

    def session(minute, duration, rate, share):
        side = main if rng.random() < share else 1 - main
        second = START + 60 * minute
        stop = second + 60 * duration
        n = rng.randint(2, 5)
        spending = duration / 25 * rate * budget_rate * rng.lognormvariate(-0.13, 0.44)
        weights = [rng.expovariate(1) for _ in range(n)]
        total = fsum(weights)
        for weight in weights:
            t = rng.randrange(second, stop, 20)
            events[side].append((t - START, spending * weight / total))

    if group in ("launch", "persistent"):
        for start in (rng.randrange(3, 20), rng.randrange(65, 108)):
            session(start, rng.randrange(25, 56), 3.4, 0.82)
    if group == "delayed":
        delay = rng.randrange(850, 9000)
        session(delay, rng.randrange(15, 71), 1.35, 0.75)
    else:
        delay = 0

    for day in range(15):
        weekday = (day + offset) % 7 < 5
        likelihood, rate, share, sessions, length = {
            "launch": (0.24, 0.55, 0.90, 2, 35),
            "persistent": (0.90 if weekday else 0.53, 2.35, 0.75, 4, 105),
            "sparse": (0.31, 0.8, 0.90, 2, 45),
            "delayed": (0.68 if weekday else 0.31, 1.20, 0.75, 3, 80),
            "regular": (0.72 if weekday else 0.25, 1.0, 0.67, 3, 64),
        }[group]
        if day == 0 and group in ("launch", "persistent"):
            continue
        if rng.random() >= min(0.98, likelihood * habit):
            continue
        for _ in range(rng.randint(1, sessions)):
            minute = day * 1440 + rng.randrange(250, 1290)
            if minute >= delay:
                session(minute, rng.randrange(12, length + 1), rate, share)

    return tuple(sorted(side) for side in events)


def references():
    """Regenerate the 72 donor histories relative to their observation start."""
    rng = Random(DONOR_SEED)
    return [
        _generate(group, rng.getrandbits(64))
        for group, count in DONOR_PLAN
        for _ in range(count)
    ]
