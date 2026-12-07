"""Runs check_workouts.py against a fake Oura and a fake ntfy. No real accounts needed."""

import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import check_workouts as cw  # noqa: E402

GOALS = [
    {"name": "Weights", "times_per_week": 1, "activities": ["strength_training"], "matches": ["weight"]},
    {"name": "Spin", "times_per_week": 1, "matches": ["spin", "cycling"]},
    {"name": "Pilates/Lagree", "times_per_week": 1, "matches": ["pilates", "lagree"]},
]


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def workout(id_, day, activity, hour=8, label=None, tz="+07:00"):
    return {"id": id_, "day": day.isoformat(), "activity": activity, "label": label,
            "start_datetime": f"{day}T{hour:02d}:00:00{tz}",
            "end_datetime": f"{day}T{hour:02d}:45:00{tz}",
            "calories": 300, "distance": None, "intensity": "hard"}


NEW_REFRESH = "new-refresh-token-1234567890"


class FakeServers:
    """Stands in for urllib.request.urlopen: Oura login, Oura workouts (2 pages), ntfy."""

    def __init__(self):
        self.workouts, self.sent = [], []
        self.login_ok, self.ntfy_fail_at = True, None
        self.ntfy_calls = 0

    def __call__(self, req, timeout=None):
        assert timeout, "every request needs a timeout"
        url = req.full_url
        if "oauth" in url:
            if not self.login_ok:
                raise urllib.error.HTTPError(url, 400, "bad token", {}, None)
            return io.BytesIO(json.dumps({"access_token": "a", "expires_in": 3600,
                                          "refresh_token": NEW_REFRESH}).encode())
        if "workout" in url:
            if "next_token" not in url:
                body = {"data": self.workouts[:1], "next_token": "page2"}
            else:
                body = {"data": self.workouts[1:], "next_token": None}
            return io.BytesIO(json.dumps(body).encode())
        self.ntfy_calls += 1
        if self.ntfy_calls == self.ntfy_fail_at:
            raise urllib.error.URLError("ntfy down")
        self.sent.append(json.loads(req.data))
        return io.BytesIO(b"")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state_file = os.path.join(self.dir.name, "state.json")
        goals_file = os.path.join(self.dir.name, "goals.json")
        self.settings = {"timezone": "Asia/Bangkok", "goals": GOALS, "reminders": {}}
        with open(goals_file, "w") as f:
            json.dump(self.settings, f)
        self.env = mock.patch.dict(os.environ, {
            "OURA_CLIENT_ID": "id", "OURA_CLIENT_SECRET": "client-secret",
            "OURA_REFRESH_TOKEN": "r1", "NTFY_TOPIC": "topic"})
        self.env.start()
        self.files = mock.patch.multiple(cw, STATE_FILE=self.state_file, GOALS_FILE=goals_file)
        self.files.start()
        self.fake = FakeServers()
        self.net = mock.patch.object(cw.urllib.request, "urlopen", self.fake)
        self.net.start()
        cw.load_settings()
        self.today = dt.date.today()
        self.monday = cw.week_start()

    def tearDown(self):
        self.net.stop(); self.files.stop(); self.env.stop(); self.dir.cleanup()

    def titles(self):
        return [m["title"] for m in self.fake.sent]


class TestPings(Base):
    def test_first_run_says_hello_then_pings_new_workouts(self):
        self.fake.workouts = [workout("a", self.today, "strength_training")]
        cw.main()
        self.assertEqual(self.titles(), ["Oura pinger connected ✅"])
        self.fake.workouts.append(workout("b", self.today, "cycling", hour=9))
        cw.main()
        self.assertEqual(self.titles()[-1], "Spin ✅  (Cycling)")
        cw.main()  # nothing new: no extra ping
        self.assertEqual(len(self.fake.sent), 2)

    def test_failed_ping_does_not_resend_earlier_ones(self):
        self.fake.workouts = [workout("a", self.today, "strength_training", hour=7)]
        cw.main()
        self.fake.workouts += [workout("b", self.today, "cycling", hour=8),
                               workout("c", self.today, "pilates", hour=9)]
        self.fake.ntfy_fail_at = self.fake.ntfy_calls + 2
        with self.assertRaises(urllib.error.URLError):
            cw.main()
        cw.main()
        self.assertEqual(self.titles()[1:], ["Spin ✅  (Cycling)", "Pilates/Lagree ✅  (Pilates)"])

    def test_late_synced_workout_uses_its_own_week(self):
        sunday = self.monday - dt.timedelta(days=1)
        text = cw.weekly_progress([workout("a", sunday, "cycling")], GOALS, sunday)
        self.assertTrue(text.startswith("Week of "))
        self.assertIn("✅ Spin", text)

    def test_sorts_by_real_time_across_timezones(self):
        early = workout("x", self.today, "cycling", hour=9, tz="+09:00")   # 00:00 UTC
        late = workout("y", self.today, "cycling", hour=8, tz="+07:00")    # 01:00 UTC
        self.assertLess(cw.started(early), cw.started(late))


class TestEncryption(Base):
    def test_state_is_encrypted_on_disk(self):
        self.fake.workouts = [workout("a", self.today, "cycling")]
        cw.main()
        raw = read_bytes(self.state_file)
        self.assertNotIn(NEW_REFRESH.encode(), raw)
        self.assertNotIn(b"refresh_token", raw)
        self.assertEqual(cw.load_state()["refresh_token"], NEW_REFRESH)

    def test_old_plaintext_state_is_migrated(self):
        with open(self.state_file, "w") as f:
            json.dump({"refresh_token": "old", "seen": {}}, f)
        self.assertEqual(cw.load_state()["refresh_token"], "old")
        cw.main()
        self.assertFalse(read_bytes(self.state_file).startswith(b"{"))

    def test_wrong_key_starts_fresh(self):
        cw.save_state({"refresh_token": "x"})
        with mock.patch.dict(os.environ, {"STATE_KEY": "a-different-key"}):
            self.assertEqual(cw.load_state(), {})


class TestLoginAlert(Base):
    def test_alerts_once_when_login_breaks_and_once_when_fixed(self):
        self.fake.workouts = [workout("a", self.today, "cycling")]
        cw.main()
        self.fake.login_ok = False
        state = cw.load_state(); state.pop("access_token"); cw.save_state(state)
        for _ in range(3):
            with self.assertRaises(SystemExit):
                cw.main()
        self.assertEqual(self.titles().count("Oura login stopped working ⚠️"), 1)
        self.fake.login_ok = True
        cw.main(); cw.main()
        self.assertEqual(self.titles().count("Oura login is working again ✅"), 1)


class TestReminders(Base):
    def at(self, weekday, hour):
        return dt.datetime.combine(self.monday + dt.timedelta(days=weekday), dt.time(hour))

    def test_due_only_after_time_on_the_day_and_once_a_week(self):
        settings = {"reminders": {"recap": {"day": "Sunday", "time": "20:00"}}}
        state = {}
        self.assertFalse(cw.reminder_due("recap", settings, state, self.at(6, 19)))
        self.assertTrue(cw.reminder_due("recap", settings, state, self.at(6, 21)))
        self.assertFalse(cw.reminder_due("recap", settings, state, self.at(5, 21)))
        state["reminders_sent"] = {"recap": self.monday.isoformat()}
        self.assertFalse(cw.reminder_due("recap", settings, state, self.at(6, 21)))
        self.assertFalse(cw.reminder_due("midweek", settings, {}, self.at(2, 21)))  # turned off

    def test_midweek_lists_goals_still_to_do_and_recap_sends_once(self):
        settings = {"reminders": {"midweek": {"day": "Wednesday", "time": "18:00"},
                                  "recap": {"day": "Sunday", "time": "20:00"}}}
        workouts = [workout("a", self.monday, "cycling")]
        state = {}
        with mock.patch.object(cw.dt, "datetime", wraps=dt.datetime) as fake_dt:
            fake_dt.now.return_value = self.at(2, 18)
            cw.send_reminders(workouts, GOALS, settings, state)
            cw.send_reminders(workouts, GOALS, settings, state)
            fake_dt.now.return_value = self.at(6, 20)
            cw.send_reminders(workouts, GOALS, settings, state)
        self.assertEqual(self.titles(), ["Midweek check-in: 2 to go", "Your week in workouts"])
        self.assertIn("Weights, Pilates/Lagree", self.fake.sent[0]["message"])


class TestMatching(unittest.TestCase):
    def test_exact_activity_names(self):
        self.assertEqual(cw.matching_goal({"activity": "strengthTraining"}, GOALS)["name"], "Weights")
        self.assertEqual(cw.matching_goal({"activity": "strength_training"}, GOALS)["name"], "Weights")

    def test_your_label_wins_over_oura_activity(self):
        w = {"activity": "strength_training", "label": "Lagree class"}
        self.assertEqual(cw.matching_goal(w, GOALS)["name"], "Pilates/Lagree")

    def test_unmatched(self):
        self.assertIsNone(cw.matching_goal({"activity": "walking"}, GOALS))


if __name__ == "__main__":
    unittest.main()
