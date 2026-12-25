"""A single synthetic-trained mixture weight for local paired spend intervals."""

from math import ceil

from ._compat import zip_equal
from .calendar25_model import DAY
from .forecast25 import UsageCostForecast as Incumbent
from .paired26_model import laws

# Share of the paired-interval forecast (paired26_model) in the mixture for an eligible horizon; the rest goes to
# forecast25. A fixed value fitted on synthetic histories, not refit from the local records.
WEIGHT = 0.7159588041923515


def eligible(age, horizon):
    return DAY <= horizon <= age and age >= (7 + 3 * ceil(horizon / DAY)) * DAY


def combine(base, events, start, now, weight):
    hs = base["horizons"]
    eligible_hs = sorted({h for h in hs if eligible(now - start, h)}) if weight else []
    paired = {}
    if eligible_hs:
        past = [
            [(t, x) for t, x in side if start <= t < now and x is not None]
            for side in events
        ]
        paired_laws = laws(past, start, now, eligible_hs)["paired"]
        paired = {
            h: (paired_laws[0][j], paired_laws[1][j]) for j, h in enumerate(eligible_hs)
        }
    output = dict(horizons=hs, laws=[[], []], basis=[[], []], weights=[[], []])
    for s in range(2):
        for h, incumbent, basis in zip_equal(hs, base["laws"][s], base["basis"][s]):
            analog = paired[h][s] if h in paired else None
            chosen = weight if analog is not None else 0.0
            law = incumbent
            if chosen:
                law = [(x, p * (1.0 - chosen)) for x, p in incumbent if chosen < 1.0]
                law.extend((x, p * chosen) for x, p in analog)
                basis += ", fixed synthetic-trained paired26 mixture"
            output["laws"][s].append(law)
            output["basis"][s].append(basis)
            output["weights"][s].append((1.0 - chosen, chosen))
    return output


class UsageCostForecast:
    """Forecast25-compatible predictor using the frozen synthetic coefficient."""

    def __init__(self, router):
        self.incumbent = Incumbent(router)
        self.weight = WEIGHT

    def predict(self, events, observed_from, now, horizons, n=400, seed=0):
        past = tuple(tuple(side) for side in events)
        base = self.incumbent.predict(past, observed_from, now, horizons, n, seed)
        return combine(base, past, observed_from, now, self.weight)
