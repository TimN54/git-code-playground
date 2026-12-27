import unittest
from datetime import datetime, timedelta

import schnee as s

T0 = datetime(2026, 1, 1)
START, END = T0 + timedelta(hours=56), T0 + timedelta(hours=63)


def events(changes=None, n=72):
    """Kalte, trockene Stunden; changes überschreibt (Temperatur, Taupunkt, Neuschnee, Regen)."""
    return [(T0 + timedelta(hours=i), *(changes or {}).get(i, (-8, -10, 0, 0))) for i in range(n)]


def state(changes=None):
    return s.snow_state(events(changes), START, END)[0]


class Model(unittest.TestCase):
    def test_step(self):
        cold, warm = {"fresh": 0.0, "hs": 100.0}, {"fresh": 0.0, "hs": 100.0}
        self.assertGreater(s.step(cold, -8, 5, 1), 5)
        self.assertEqual(s.step(warm, 5, 5, 0), 0)
        self.assertGreater(cold["hs"], 100)
        self.assertLess(warm["hs"], 100)

    def test_dew_point(self):
        self.assertAlmostEqual(s.dew_point(5, 100), 5, places=5)
        self.assertAlmostEqual(s.dew_point(20, 50), 9.3, places=1)

    def test_wind_flags(self):
        self.assertEqual([s.wind_flags(g) for g in (0, 19.4, 20, 39.4, 39.6, 80, 80.6)], [0, 0, 1, 1, 2, 2, 3])

    def test_snow_state(self):
        self.assertEqual(state(), "pulvrig")
        self.assertEqual(state({10: (3, 1, 0, 0)}), "nicht mehr pulvrig")
        self.assertEqual(state({10: (3, 1, 0, 0), 30: (-8, -9, 12, 0)}), "pulvrig")
        self.assertEqual(state({30: (-8, -9, 12, 0), 40: (3, 1, 0, 0)}), "nicht mehr pulvrig")
        self.assertEqual(state({10: (4, -6, 0, 0)}), "Pulver nur schattseitig")
        self.assertEqual(state({58: (2, 0, 0, 0)}), "nass")
        self.assertEqual(state({64: (5, 3, 0, 0)}), "pulvrig")       # erst nach der Tour
        self.assertEqual(s.snow_state([], START, END), ("unbekannt", None))

    def test_valley_run(self):
        self.assertEqual([s.valley_run(x) for x in (0, 10, 29, 30)], ["nein", "knapp", "knapp", "ja"])

    def test_no_negative_zero(self):
        self.assertEqual([s.degrees(x) for x in (-0.3, 0.2, -1.6)], ["0", "0", "-2"])

    def test_snow_window_and_past_hours(self):
        hours = [{"time": T0 + timedelta(hours=i), "temperature": -5, "precipitation": 1, "snowfraction": 1}
                 for i in range(48)]
        new, depth = s.simulate(50, hours, T0 + timedelta(hours=20))
        self.assertEqual(len(new), 28)
        self.assertEqual(list(depth), [(T0 + timedelta(days=1)).date()])
        start = T0 + timedelta(hours=32)
        past = [(start - timedelta(hours=80), 99.0), (start - timedelta(hours=30), 5.0)]
        self.assertAlmostEqual(s.snow_72h(past, new, start), 17)

    def test_region(self):
        f = [{"geometry": {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]},
              "properties": {"regions": [{"name": "A"}],
                             "dangerRatings": [{"mainValue": "low"}, {"mainValue": "high"}]}}]
        self.assertEqual(s.region_of({"lon": 1, "lat": 1}, f), ("A", (4, "gross")))
        self.assertEqual(s.region_of({"lon": 3, "lat": 1}, f), (None, None))


if __name__ == "__main__":
    unittest.main()
