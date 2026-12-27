import unittest
from datetime import datetime, timedelta

import schnee as s


def hours(start, n, **over):
    base = dict(temperature=-8, windspeed=2, precipitation=0, snowfraction=1, felttemperature=-10, pictocode=1)
    return [{"time": start + timedelta(hours=i), **base, **over} for i in range(n)]


class Model(unittest.TestCase):
    def test_snow_adds_rain_and_warmth_remove(self):
        cold, rain, warm = ({"powder": 10.0, "hs": 100.0} for _ in range(3))
        s.step(cold, -8, 2, 5, 1)
        s.step(rain, 1, 2, 5, 0)
        s.step(warm, 5, 2)
        self.assertGreater(cold["powder"], 14)
        self.assertEqual(rain["powder"], 0)
        self.assertLess(warm["powder"], 9)
        self.assertLess(warm["hs"], 100)

    def test_wind_removes_powder(self):
        calm, storm = {"powder": 20.0, "hs": 100.0}, {"powder": 20.0, "hs": 100.0}
        s.step(calm, -8, 3)
        s.step(storm, -8, 15)
        self.assertLess(storm["powder"], calm["powder"])

    def test_score_bounds_and_thin_base(self):
        self.assertEqual(s.score(30, 150, 1), 100)
        self.assertEqual(s.score(30, 0, 1), 0)
        self.assertLess(s.score(20, 30, 1), s.score(5, 120, 1))

    def test_simulate_uses_only_snow_before_tour(self):
        h = hours(datetime(2026, 1, 1), 72)
        for x in h[24:32]:
            x["precipitation"] = 2
        for x in h[32:39]:
            x["precipitation"] = 50
        days = s.simulate({"powder": 0, "hs": 80}, [], h, datetime(2026, 1, 1, 9), {})
        self.assertEqual([d["date"].day for d in days], [2, 3])
        self.assertAlmostEqual(days[0]["new72"], 16 * s.snow_cm_per_mm(-8), places=5)

    def test_initial_state_without_depth(self):
        self.assertIsNone(s.initial_state([], []))
        self.assertEqual(s.initial_state([{"HS": 50, "HN_1D": None}], [])["hs"], 50)

    def test_region(self):
        f = [{"geometry": {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]},
              "properties": {"regions": [{"name": "A"}],
                             "dangerRatings": [{"mainValue": "low"}, {"mainValue": "high"}]}}]
        self.assertEqual(s.region_of({"lon": 1, "lat": 1}, f), ("A", (4, "gross")))
        self.assertEqual(s.region_of({"lon": 3, "lat": 1}, f), (None, None))


if __name__ == "__main__":
    unittest.main()
