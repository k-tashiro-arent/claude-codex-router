"""A cumulative cost path with half-open lookup boundaries."""

from array import array
from bisect import bisect_left
from dataclasses import dataclass
from math import isfinite


@dataclass
class CostPath:
    times: array
    cumulative: array

    @classmethod
    def from_sorted_events(cls, events, start, end):
        times, cumulative = array("d"), array("d", [0.0])
        for timestamp, cost in events:
            if not start <= timestamp < end or not isfinite(cost) or cost < 0:
                raise ValueError("invalid time or cost in path")
            if times and timestamp < times[-1]:
                raise ValueError("events must be sorted")
            times.append(timestamp)
            cumulative.append(cumulative[-1] + cost)
        return cls(times, cumulative)

    def before(self, timestamp):
        return self.cumulative[bisect_left(self.times, timestamp)]
