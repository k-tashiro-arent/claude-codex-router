"""First-observation forecasts with a reproducible artificial reference population."""

from math import isfinite

from .adapt23_model import make_prefix, parameters
from .path23_model import DAY, Ledger, predict
from .synth23_world import references


class StartupForecast:
    """Use a supplied analog router and locally generated artificial histories."""

    def __init__(self, router):
        self.router = router
        self.references = references()

    def paths(self, events, observed_from, now, horizons):
        """Equally weighted paired samples of [now,now+h) spend for each h in seconds.

        observed_from is the known observation start. Inputs have complete nominal
        exposure and are ordered (timestamp, dollar) pairs, one stream per side.
        The synthetic panel has 15 days of follow-up from registration.
        """
        age = now - observed_from
        hs = tuple(horizons)
        if not isfinite(age) or not 0 <= age < DAY:
            raise ValueError("startup forecasts require less than one observed day")
        followup = 15 * DAY - age
        if (
            len(events) != 2
            or not hs
            or any(not isfinite(h) or not 0 <= h <= followup for h in hs)
        ):
            raise ValueError(
                "expected two streams and offsets within reference follow-up"
            )
        past = tuple(
            sorted(
                (stamp, cost)
                for stamp, cost in rows
                if observed_from <= stamp < now and cost is not None
            )
            for rows in events
        )
        bank, ledgers = [], []
        for reference in self.references:
            for sides in (reference, reference[::-1]):
                bank.append(make_prefix(sides, 0.0, age))
                ledgers.append(Ledger.from_events(sides, age, followup))
        if age == 0:
            # Whole paths in mirror pairs give each artificial person and each
            # orientation equal probability, including when all recent spend is zero.
            return [
                [[ledger.amount(s, 0.0, h) for h in hs] for s in (0, 1)]
                for ledger in ledgers
            ]
        # Systematic sampling from 144 paths to 400 can slightly favor one of
        # two otherwise identical sides. Integrate both label orders explicitly.
        members = []
        for reverse in (False, True):
            pair = past[::-1] if reverse else past
            weights = parameters(bank, make_prefix(pair, observed_from, now))
            samples = predict(
                self.router, pair, observed_from, now, ledgers, weights, hs
            )
            members.extend(p[::-1] if reverse else p for p in samples)
        return members
