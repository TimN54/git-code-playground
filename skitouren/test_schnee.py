import io
import json
import unittest
from unittest import mock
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

    def test_run_limit(self):
        self.assertEqual(s.run_limit({1000: 20, 1100: 30, 1200: 50}), ("ja", 1000))
        self.assertEqual(s.run_limit({1000: 6, 1100: 20, 1200: 50}), ("knapp", 1100))
        self.assertEqual(s.run_limit({1000: 0, 1100: 20, 1200: 50}), ("nein", 1100))
        self.assertEqual(s.run_limit({1000: 40, 1100: 2, 1200: 50}), ("nein", 1200))    # Lücke dazwischen
        self.assertEqual(s.run_limit({1000: 0, 1100: 3}), ("nein", None))

    def test_snow_bands(self):
        points = [[0, 0, 1010 + i] for i in range(4)] + [[1, 0, 1150]] * 3 + [[2, 0, 1250]] * 5
        self.assertEqual(s.snow_bands(points, lambda x, y: {0: 8.0, 1: 9.0, 2: None}[x]), {1000: 8.0})

    def test_map_values_and_terrain(self):
        self.assertEqual([s.red_to_cm(v) for v in (0, 255)], [0.0, 400.0])
        terrain = json.loads((s.HERE / "gelaende.json").read_text(encoding="utf-8"))
        self.assertEqual(set(terrain), set(s.AREAS))

    def test_between_and_agreement(self):
        low = [{"time": T0, "temperature": 4, "precipitation": 2}]
        high = [{"time": T0, "temperature": -4, "precipitation": 4}]
        h = s.between(low, high, 0.5)[0]
        self.assertEqual((h["temperature"], h["precipitation"], h["snowfraction"]), (0, 3, 1))
        self.assertTrue(s.same_view(2, 6) and s.same_view(30, 40))
        self.assertFalse(s.same_view(3, 21))

    def test_swiss_time(self):
        self.assertEqual([s.utc_offset(datetime(2027, *x)).seconds // 3600 for x in
                          ((1, 1), (3, 28, 0), (3, 28, 1), (7, 1), (10, 31, 0), (10, 31, 1))], [1, 1, 2, 2, 2, 1])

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

    def test_snow_on_day(self):
        new = [(datetime(2027, 1, 1, 23), 4), (datetime(2027, 1, 2, 0), 5), (datetime(2027, 1, 2, 23), 6),
               (datetime(2027, 1, 3, 0), 7)]
        self.assertEqual(s.snow_on_day(new, datetime(2027, 1, 2).date()), 11)

    def test_download_is_retried(self):
        answers = [ConnectionResetError(), io.BytesIO(b"ok")]
        with mock.patch.object(s.urllib.request, "urlopen", side_effect=answers), mock.patch.object(s.time, "sleep"):
            self.assertEqual(s.get("https://example.org", "Test"), b"ok")

    def test_sun_ignores_shaded_point(self):
        data = {"a": {"202701041000": {"sun": 0}}, "b": {"202701041000": {"sun": 60}, "202701050000": {"sun": 60}},
                "c": {"202701041000": {"sun": 60}, "202701041100": {"sun": 60}}}
        self.assertEqual(s.sun_hours(list("abc"), data, datetime(2027, 1, 4).date()), 1)

    def test_rain_matches_daily_total(self):
        def hour(h, rain, high):
            return {f"20261231{h:02d}00": {"rain": rain, "rain_high": high}}
        data = {"x": {**hour(8, 0, 1), **hour(9, 1, 2), **hour(10, 0, 0)}}
        rain = s.mch_rain({"id": "x"}, data, {"x": {"20261231": 8.0}})
        self.assertEqual(rain, {datetime(2026, 12, 31, 9): 2, datetime(2026, 12, 31, 10): 6, datetime(2026, 12, 31, 11): 0})
        self.assertEqual(s.spread_day(3, [{"rain": 0, "rain_high": 0}] * 3), [1, 1, 1])

    def test_rating(self):
        self.assertAlmostEqual(s.rate(30, 15, 15, 20)["total"], 10)
        self.assertAlmostEqual(s.rate(60, 40, 30, 0)["total"], 10)
        self.assertEqual([s.rate(*x)["total"] for x in ((0, 0, 20, 0), (40, 20, 0, 0), (40, 20, 20, 80))], [0, 0, 0])
        self.assertGreater(s.rate(20, 15, 9, 20)["total"], s.rate(20, 0, 9, 20)["total"])    # Schnee bis ins Tal

    def test_period_rating_sums_days(self):
        days = [{"date": i, "day_new": 6, "day_new_valley": 3, "sun": 3, "gust": g, "snow_wind": 6 * 60} for i, g in enumerate((10, 30, 20, 20, 20, 99))]
        good, short = {"name": "A", "days": days}, {"name": "B", "days": days[:3]}
        x, = s.period_rating([short, good], [0, 1, 2, 3, 4])
        self.assertEqual((x["area"]["name"], x["day_new"], x["day_new_valley"], x["sun"], x["gust"], x["gust_max"]), ("A", 30, 15, 15, 20, 30))
        self.assertEqual((x["snow_gust"], x["rating"]["Wind"]), (60, 5))    # ruhig am Tag, Sturm beim Schneefall

    def test_snowfall_wind(self):
        hours = [{"time": T0 + timedelta(hours=i), "gust": g} for i, g in enumerate((10, 50, 90))]
        snow = [(h["time"], cm) for h, cm in zip(hours, (1, 3, 0))]
        self.assertEqual(s.snowfall_wind(snow, hours, T0.date()), 160)

    def test_web_mercator(self):
        x, y = s.web_mercator({"lon": 8.0, "lat": 46.5})
        self.assertAlmostEqual(x, 890555.93, 1)
        self.assertAlmostEqual(y, 5860840.0, delta=2500)

    def test_region(self):
        f = [{"geometry": {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]},
              "properties": {"regions": [{"name": "A"}],
                             "dangerRatings": [{"mainValue": "low"}, {"mainValue": "high"}]}}]
        self.assertEqual(s.region_of({"lon": 1, "lat": 1}, f), ("A", (4, "gross")))
        self.assertEqual(s.region_of({"lon": 3, "lat": 1}, f), (None, None))


if __name__ == "__main__":
    unittest.main()
