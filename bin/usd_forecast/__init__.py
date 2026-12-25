"""Cumulative USD forecasts based on two streams of locally priced events.

UsageCostForecast(router).predict(events, observed_from, now, horizons)
returns one list of (USD, probability) atoms per side and horizon.
Observation times and horizons are in seconds. Only events in
[observed_from, now) with known USD prices contribute. The router passed in
(router.py) provides Analog, forecast_paths, FC_GRID and FC_MIX.
"""

from .prefix_week import UsageCostForecast as UsageCostForecast
