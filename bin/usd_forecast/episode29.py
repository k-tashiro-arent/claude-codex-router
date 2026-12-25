"""First-day marked episode process with arrival and permanent-dropout uncertainty."""

from bisect import bisect_left
from collections import defaultdict
from itertools import accumulate
from math import exp, fsum, isfinite, log, log1p
from random import Random
from statistics import median

from ._compat import zip_equal
from .forecast25 import UsageCostForecast as Incumbent

DAY = 86400
GAP = 45 * 60
MARK_DURATION_CAP = 3 * 3600
MIX = 2.0 / 3.0
RATES = (
    (0.25, 0.10),
    (0.75, 0.16),
    (1.5, 0.20),
    (3.0, 0.27),
    (6.0, 0.19),
    (12.0, 0.08),
)
DROPOUT = ((0.025, 0.26), (0.15, 0.24), (0.45, 0.27), (0.80, 0.23))
P_CONTINUATION = 0.65


def _episodes(past):
    by_time = defaultdict(lambda: ([], []))
    for s, rows in enumerate(past):
        for stamp, amount in rows:
            if amount > 0:
                by_time[stamp][s].append(amount)
    chunks = []
    for stamp, pair in sorted(by_time.items()):
        if not chunks or stamp - chunks[-1][-1][0] >= GAP:
            chunks.append([])
        chunks[-1].append((stamp, fsum(pair[0]), fsum(pair[1])))
    return chunks


def _posterior(chunks, now):
    waits = fsum(b[0][0] - a[-1][0] - GAP for a, b in zip(chunks, chunks[1:])) / DAY
    quiet = max(0.0, now - chunks[-1][-1][0] - GAP) / DAY
    count = len(chunks) - 1
    states, log_weights = [], []
    for rate, rate_prior in RATES:
        for p, p_prior in DROPOUT:
            common = (
                log(rate_prior * p_prior)
                + count * (log(rate) + log1p(-p))
                - rate * waits
            )
            states.extend(((rate, p, False), (rate, p, True)))
            log_weights.extend((common + log(p), common + log1p(-p) - rate * quiet))
    center = max(log_weights)
    masses = [exp(value - center) for value in log_weights]
    total = fsum(masses)
    weights = [m / total for m in masses]
    active = fsum(w for state, w in zip_equal(states, weights) if state[2])
    return states, weights, active


def _mark(chunk):
    return (
        min(MARK_DURATION_CAP, chunk[-1][0] - chunk[0][0]),
        (fsum(row[1] for row in chunk), fsum(row[2] for row in chunk)),
    )


def _pending(chunk, now):
    quiet = now - chunk[-1][0]
    if quiet >= GAP:
        return 0.0, quiet, 12 * 60
    inside_gaps = [b[0] - a[0] for a, b in zip(chunk, chunk[1:])]
    mean_gap = max(120.0, min(1200.0, median(inside_gaps))) if inside_gaps else 720.0
    tail, limit = exp(-quiet / mean_gap), exp(-GAP / mean_gap)
    conditional_survival = max(0.0, (tail - limit) / (1 - limit))
    ongoing = P_CONTINUATION * conditional_survival
    return ongoing / (1 - P_CONTINUATION + ongoing), quiet, mean_gap


def _noise(rng, spread):
    return rng.lognormvariate(-0.5 * spread**2, spread)


def _path(rng, horizon, states, cumulative, marks, ongoing, quiet, mean_gap, live_mark):
    rate, dropout, active = rng.choices(states, cum_weights=cumulative, k=1)[0]
    earliest = max(0.0, GAP - quiet)
    future = []
    if rng.random() < ongoing:
        tail, limit = exp(-quiet / mean_gap), exp(-GAP / mean_gap)
        delay = max(0.0, -mean_gap * log(tail - rng.random() * (tail - limit)) - quiet)
        ratio = 0.5 * max(0.15, (GAP - quiet) / GAP) * _noise(rng, 0.50)
        finish = delay + 12 * 60
        for stamp, part in ((delay, 0.70), (finish, 0.30)):
            future.append(
                (stamp, live_mark[0] * ratio * part, live_mark[1] * ratio * part)
            )
        earliest = finish + GAP
    while active and earliest < horizon:
        start = earliest + rng.expovariate(rate / DAY)
        if start >= horizon:
            break
        duration, amounts = rng.choice(marks)
        ratio = _noise(rng, 0.65)
        for fraction, share in ((0.0, 0.4), (0.4, 0.35), (1.0, 0.25)):
            future.append(
                (
                    start + fraction * duration,
                    amounts[0] * ratio * share,
                    amounts[1] * ratio * share,
                )
            )
        earliest = start + duration + GAP
        active = rng.random() >= dropout
    return future


def _conditional(chunks, now, horizons, n, seed):
    states, weights, active = _posterior(chunks, now)
    cumulative = list(accumulate(weights))
    ongoing, quiet, mean_gap = _pending(chunks[-1], now)
    closed = chunks if quiet >= GAP else chunks[:-1]
    marks = tuple(_mark(chunk) for chunk in (closed or chunks))
    live_mark = _mark(chunks[-1])[1]
    law = [[[] for _ in horizons] for _ in range(2)]
    seeds = Random(seed)
    for _ in range(n):
        rng = Random(seeds.getrandbits(64))
        path = _path(
            rng,
            max(horizons),
            states,
            cumulative,
            marks,
            ongoing,
            quiet,
            mean_gap,
            live_mark,
        )
        stamps = [t for t, _, _ in path]
        prefixes = [
            list(accumulate((row[s + 1] for row in path), initial=0.0)) for s in (0, 1)
        ]
        for j, horizon in enumerate(horizons):
            cutoff = bisect_left(stamps, horizon)
            for s in (0, 1):
                law[s][j].append((prefixes[s][cutoff], 1.0 / n))
    return law, dict(episode_count=len(chunks), p_active=active, p_pending=ongoing)


class UsageCostForecast:
    """Return both the episode mixture and the pure episode law when applicable."""

    def __init__(self, router):
        self.incumbent = Incumbent(router)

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
        past = [
            [(t, x) for t, x in side if observed_from <= t < now and x is not None]
            for side in events
        ]
        if any(not isfinite(x) or x < 0 for side in past for _, x in side):
            raise ValueError("spend must be finite and nonnegative")
        incumbent = self.incumbent.predict(past, observed_from, now, hs, n, seed)
        chunks = _episodes(past) if now - observed_from < DAY else []
        diagnostics = dict(episode_count=len(chunks), p_active=None, p_pending=None)
        pure = incumbent["laws"]
        if chunks and any(hs):
            pure, diagnostics = _conditional(chunks, now, hs, n, seed)
        basis = [[], []]
        mixed = [[], []]
        weights = [[], []]
        for s in (0, 1):
            for j, h in enumerate(hs):
                base = incumbent["laws"][s][j]
                tag = incumbent["basis"][s][j]
                weight = MIX if chunks and h > 0 else 0.0
                law = base
                if weight:
                    law = [(x, (1 - weight) * w) for x, w in base]
                    law.extend((x, weight * w) for x, w in pure[s][j])
                    tag += ", episodic marked arrival and dropout mixture"
                basis[s].append(tag)
                mixed[s].append(law)
                weights[s].append(weight)
        return dict(
            horizons=hs,
            laws=mixed,
            basis=basis,
            weights=weights,
            pure_laws=pure,
            diagnostics=diagnostics,
        )
