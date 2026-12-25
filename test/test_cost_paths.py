"""Check the forecast marginals used to construct router spend paths."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from usd_forecast import UsageCostForecast  # noqa: E402
from usd_forecast.routing import interpolate_paths, quantile_paths  # noqa: E402


class QuantilePathTests(unittest.TestCase):
    def test_a_lower_later_marginal_carries_the_earlier_value_forward(self):
        paths = quantile_paths((300, 600), [[(4.0, 1.0)], [(2.0, 1.0)]], 128)
        self.assertEqual(paths, [[4.0, 4.0]] * 128)

    def test_weighted_midpoints_and_crossing_marginals(self):
        laws = [[(4.0, 0.65), (1.0, 0.35)], [(9.0, 0.5), (2.0, 0.5)], [(3.0, 1.0)]]
        self.assertEqual(
            quantile_paths((60, 120, 300), laws, 4),
            [[1.0, 2.0, 3.0], [4.0, 4.0, 4.0], [4.0, 9.0, 9.0], [4.0, 9.0, 9.0]],
        )

    def test_first_observation_prior_produces_monotone_paths(self):
        horizons = (300.0, 18000.0, 86400.25)
        # With no records yet, the artificial histories built into the package (synth23_world) give the whole forecast.
        law = UsageCostForecast(object()).predict([[], []], 10.0, 10.0, horizons)
        paths = quantile_paths(horizons, law["laws"][0], 64)
        self.assertTrue(any(path[-1] > 0 for path in paths))
        self.assertTrue(all(path == sorted(path) for path in paths))
        self.assertEqual(interpolate_paths(horizons, paths, horizons), paths)

    def test_rejects_unsorted_anchors_and_invalid_atoms(self):
        with self.assertRaises(ValueError):
            quantile_paths((90, 60), [[(1.0, 1.0)], [(2.0, 1.0)]], 4)
        with self.assertRaises(ValueError):
            quantile_paths((60,), [[(float("inf"), 1.0)]], 4)


class PathInterpolationTests(unittest.TestCase):
    def test_fractional_offsets_and_exact_anchors(self):
        times = (2.5, 5.0, 9.0)
        paths = [[2.0, 6.0, 10.0], [0.0, 4.0, 4.0]]
        offsets = (0.0, 1.25, 2.5, 3.75, 5.0, 6.0, 9.0)
        self.assertEqual(
            interpolate_paths(times, paths, offsets),
            [[0.0, 1.0, 2.0, 4.0, 6.0, 7.0, 10.0], [0.0, 0.0, 0.0, 2.0, 4.0, 4.0, 4.0]],
        )
        self.assertEqual(
            interpolate_paths(times, paths, (9.0, 2.5, 2.5)),
            [[10.0, 2.0, 2.0], [4.0, 0.0, 0.0]],
        )

    def test_refuses_to_extrapolate(self):
        with self.assertRaises(ValueError):
            interpolate_paths((5.0,), [[3.0]], (5.01,))


class PrefixWeekTests(unittest.TestCase):
    def test_mixed_queries_preserve_standalone_laws_and_historical_scope(self):
        import router
        from usd_forecast.life36 import UsageCostForecast as Legacy

        day = 86400
        now = 50 * day
        rows = [[(i * day + 600, (i % 5) + 1.) for i in range(40, 50)], []]
        model = UsageCostForecast(router)
        hs = (8 * day, day + 1, 0, day - 1, day, 7 * day, day + 1)
        actual = model.predict(rows, 0, now, hs, n=24)
        self.assertEqual(actual['models'], ['life36'] + ['prefix_week'] * 6)
        for j, h in enumerate(hs):
            single = model.predict(rows, 0, now, [h], n=24)
            for side in (0, 1):
                self.assertEqual(actual['laws'][side][j], single['laws'][side][0])
                self.assertAlmostEqual(sum(p for _, p in single['laws'][side][0]), 1)
        for age, h in [(27 * day, day), (50 * day, 8 * day)]:
            legacy = Legacy(router).predict(rows, now - age, now, [h], n=24)
            self.assertEqual(model.predict(rows, now - age, now, [h], n=24), legacy)

    def test_routing_and_chart_keep_members_when_spending_ranks_cross(self):
        from usd_forecast.routing import spend_paths

        laws = [[(0., .25), (2., .75)], [(9., .25), (3., .75)]]
        self.assertEqual(spend_paths([5, 10], laws, ['prefix_week'] * 2, 4),
                         [[0., 9.], [2., 3.], [2., 3.], [2., 3.]])
