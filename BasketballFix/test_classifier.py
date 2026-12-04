"""Offline tests: python -m unittest -v (from BasketballFix/)."""
import datetime as dt
import random
import unittest

import classifier as C

UTC = dt.timezone.utc


def act(start_local, minutes, hr=None, max_hr=None, steps=None, kcal=None, name="Richmond Other", key="other", offset_h=8):
    s = dt.datetime.fromisoformat(start_local)
    return {
        "activityId": random.randint(1, 10**9),
        "activityName": name,
        "activityType": {"typeKey": key},
        "startTimeLocal": s.strftime("%Y-%m-%d %H:%M:%S"),
        "startTimeGMT": (s + dt.timedelta(hours=offset_h)).strftime("%Y-%m-%d %H:%M:%S"),
        "duration": minutes * 60,
        "averageHR": hr,
        "maxHR": max_hr,
        "steps": steps,
        "calories": kcal,
    }


def history():
    """Tim-like weeks: basketball Tue/Thu nights, badminton Sat morning, bouldering Sun afternoon."""
    rnd = random.Random(1)
    out = []
    day0 = dt.date(2026, 9, 1)  # a Tuesday
    for w in range(10):
        base = day0 + dt.timedelta(weeks=w)
        j = lambda x, p: x * (1 + rnd.uniform(-p, p))
        for off in (0, 2):  # Tue, Thu 20:00 basketball
            d = base + dt.timedelta(days=off)
            m = j(90, 0.15)
            out.append(act(f"{d} 20:{rnd.randint(0,20):02d}", m, j(148, .05), j(182, .03), int(m * j(85, .15)), int(m * j(11, .1)), key="basketball"))
        d = base + dt.timedelta(days=4)  # Sat 10:00 badminton
        m = j(100, 0.15)
        out.append(act(f"{d} 10:{rnd.randint(0,20):02d}", m, j(138, .05), j(172, .03), int(m * j(62, .15)), int(m * j(9, .1)), key="badminton"))
        d = base + dt.timedelta(days=5)  # Sun 14:00 bouldering
        m = j(110, 0.15)
        out.append(act(f"{d} 14:{rnd.randint(0,30):02d}", m, j(112, .06), j(160, .04), int(m * j(9, .3)), int(m * j(6, .1)), key="bouldering"))
    return out


def knn_from(acts):
    return C.KNN([(C.features(a), C.sport_for_garmin_key(a["activityType"]["typeKey"])) for a in acts])


class Classify(unittest.TestCase):
    def setUp(self):
        self.knn = knn_from(history())
        self.s = C.Settings()

    def test_history_basketball(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11)  # Thu night
        d = C.decide(a, self.knn, [], self.s)
        self.assertEqual(d.sport, "basketball", d.reason)
        self.assertTrue(d.reason.startswith("history"))

    def test_history_badminton(self):
        a = act("2026-11-28 10:10", 95, 137, 170, 95 * 60, 95 * 9)  # Sat morning
        self.assertEqual(C.decide(a, self.knn, [], self.s).sport, "badminton")

    def test_history_bouldering(self):
        a = act("2026-11-29 14:20", 120, 110, 158, 120 * 8, 120 * 6)  # Sun afternoon
        self.assertEqual(C.decide(a, self.knn, [], self.s).sport, "bouldering")

    def test_bouldering_on_a_weeknight_still_bouldering(self):
        # Physiology should beat the time slot: low steps, low HR at basketball time.
        a = act("2026-11-26 20:00", 110, 111, 157, 110 * 8, 110 * 6)
        d = C.decide(a, self.knn, [], self.s)
        self.assertNotEqual(d.sport, "basketball", d.reason)

    def test_name_wins(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11, name="Badminton with Sally")
        d = C.decide(a, self.knn, [], self.s)
        self.assertEqual((d.sport, d.reason), ("badminton", "activity name"))

    def test_calendar_beats_history(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11)
        s = dt.datetime(2026, 11, 27, 4, 0, tzinfo=UTC)  # 20:00 PST
        d = C.decide(a, self.knn, [(s, s + dt.timedelta(hours=2), "Climbing gym w/ Jay")], self.s)
        self.assertEqual(d.sport, "bouldering", d.reason)
        self.assertNotIn("Jay", d.reason)  # titles never reach the public log

    def test_calendar_ignores_unrelated_and_far_events(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11)
        far = dt.datetime(2026, 11, 26, 18, 0, tzinfo=UTC)
        near = dt.datetime(2026, 11, 27, 4, 0, tzinfo=UTC)
        ev = [(far, far + dt.timedelta(hours=1), "Badminton"), (near, near + dt.timedelta(hours=2), "Dinner")]
        self.assertEqual(C.calendar_sport(a, ev), (None, ""))

    def test_cold_start_fallback_active(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11)
        d = C.decide(a, C.KNN([]), [], self.s)
        self.assertEqual(d.sport, "basketball")
        self.assertIn("fallback", d.reason)

    def test_cold_start_still_session_stays_other(self):
        a = act("2026-11-29 14:20", 120, 110, 158, 120 * 8, 120 * 6)
        d = C.decide(a, C.KNN([]), [], self.s)
        self.assertIsNone(d.sport, d.reason)

    def test_fallback_none(self):
        a = act("2026-11-26 20:05", 85, 150, 183, 85 * 88, 85 * 11)
        d = C.decide(a, C.KNN([]), [], C.Settings(fallback=None))
        self.assertIsNone(d.sport)

    def test_outlier_not_forced_into_a_class(self):
        # 4 am, 3 hours, HR 95: nothing like the history -> not trusted.
        a = act("2026-11-25 04:00", 180, 95, 120, 180 * 40, 180 * 4)
        d = C.decide(a, self.knn, [], C.Settings(fallback=None))
        self.assertIsNone(d.sport, d.reason)

    def test_missing_hr_still_works(self):
        a = act("2026-11-28 10:10", 95, None, None, 95 * 60, 95 * 9)
        self.assertEqual(C.decide(a, self.knn, [], self.s).sport, "badminton")


class Names(unittest.TestCase):
    def test_rename(self):
        self.assertEqual(C.renamed("Richmond Other", "Basketball"), "Richmond Basketball")
        self.assertEqual(C.renamed("Other", "Bouldering"), "Bouldering")
        self.assertEqual(C.renamed("Late run", "Basketball"), "Late run")

    def test_keywords(self):
        self.assertEqual(C.sport_from_text("週六 羽球"), "badminton")
        self.assertEqual(C.sport_from_text("Pickup hoops"), "basketball")
        self.assertEqual(C.sport_from_text("Leg day"), "strength")
        self.assertIsNone(C.sport_from_text("Dinner"))


if __name__ == "__main__":
    unittest.main()
