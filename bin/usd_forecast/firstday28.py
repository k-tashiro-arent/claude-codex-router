"""First-day spend marginals using observation duration and uncertainty about activity hours."""

from .calendar25_model import DAY
from .forecast25 import SingletonRouter
from .forecast25 import UsageCostForecast as Reference


def observed_phase(h, age):
    days, last = divmod(h, DAY)
    return days * age + max(0.0, last - (DAY - age))


def mix(first, second, w):
    if w == 0:
        return first
    if w == 1:
        return second
    return [
        (v, p * f) for law, f in ((first, 1 - w), (second, w)) for v, p in law if p * f
    ]


class UsageCostForecast:
    def __init__(self, router):
        self.router = router
        self.reference = Reference(router)

    def predict(self, events, observed_from, now, horizons, n=400, seed=0):
        inputs = tuple(tuple(side) for side in events)
        ref = self.reference.predict(inputs, observed_from, now, horizons, n, seed)
        age = now - observed_from
        if age < self.router.FC_GRID or age >= DAY:
            return ref
        rows_by_side = [
            sorted(
                (t, v) for t, v in side if observed_from <= t < now and v is not None
            )
            for side in inputs
        ]
        laws, basis = [[], []], [[], []]
        for s, rows in enumerate(rows_by_side):
            source = SingletonRouter(self.router)
            marked = SingletonRouter(self.router)
            exposed = [(observed_from, 0.0)] + rows
            cache = {}

            def local(h, anchor):
                if h == 0:
                    return [(0.0, 1.0)]
                span = min(h, 7 * DAY)
                key = (anchor, span)
                if key not in cache:
                    fit, data = (marked, exposed) if anchor else (source, rows)
                    cache[key] = fit.forecast(data, now, [span], n=n, seed=seed)[0]
                raw = cache[key]
                if not raw:
                    return None
                scale = h / span
                return [(x * scale, 1 / len(raw)) for x in raw]

            for j, h in enumerate(ref["horizons"]):
                prior = ref["laws"][s][j]
                w = min(1.0, max(0.0, h / age - 1.0))
                current = (local(h, False) or prior) if w < 1 else None
                if w:
                    full = local(h, True)
                    partial = local(observed_phase(h, age), True)
                    assert full and partial
                    alternative = mix(prior, mix(full, partial, 0.5), 0.5)
                    law = alternative if w == 1 else mix(current, alternative, w)
                    reason = "first-day observed hours and synthetic reference"
                else:
                    law = current
                    reason = ref["basis"][s][j] if current is prior else "local native"
                laws[s].append(law)
                basis[s].append(reason)
        return dict(horizons=ref["horizons"], laws=laws, basis=basis)
