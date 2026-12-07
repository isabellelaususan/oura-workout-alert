"""
Checks Oura for new workouts and sends a phone notification for each one,
with your progress against the weekly goals in goals.json.

GitHub runs this every 15 minutes (see .github/workflows/check.yml).
It needs these secrets: OURA_CLIENT_ID, OURA_CLIENT_SECRET,
OURA_REFRESH_TOKEN, NTFY_TOPIC. STATE_KEY is optional (see load_state).
"""

import base64
import datetime as dt
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from cryptography.fernet import Fernet, InvalidToken

TOKEN_URL = "https://api.ouraring.com/oauth/token"
WORKOUT_URL = "https://api.ouraring.com/v2/usercollection/workout"
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
GOALS_FILE = os.environ.get("GOALS_FILE", "goals.json")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
DAYS_TO_LOOK_BACK = 2  # catches workouts that sync late
HTTP_TIMEOUT = 30  # seconds; a hung request would otherwise block every later run


class LoginBroken(Exception):
    """None of the saved Oura logins work any more."""


def state_cipher():
    """The saved state holds your Oura login, and GitHub's cache of a public repo
    isn't private, so it's always stored encrypted. The key comes from the
    STATE_KEY secret if you add one, otherwise from OURA_CLIENT_SECRET."""
    secret = os.environ.get("STATE_KEY") or os.environ["OURA_CLIENT_SECRET"]
    digest = hashlib.sha256(b"oura-workout-alert state v1:" + secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def load_state():
    try:
        with open(STATE_FILE, "rb") as f:
            raw = f.read().strip()
    except FileNotFoundError:
        return {}
    if not raw:
        return {}
    if raw.startswith(b"{"):
        print("Found unencrypted state from an older version; it will be encrypted now")
        return json.loads(raw)
    try:
        return json.loads(state_cipher().decrypt(raw))
    except InvalidToken:
        # The key secret changed. Start fresh; the OURA_REFRESH_TOKEN secret is the fallback.
        print("Couldn't decrypt saved state (did STATE_KEY or OURA_CLIENT_SECRET change?). Starting fresh.")
        return {}


def save_state(state):
    data = state_cipher().encrypt(json.dumps(state).encode())
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, STATE_FILE)  # never leave a half-written file behind


def post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def get_access_token(state):
    """Reuse the saved access token, or swap the refresh token for a new one."""
    # A new OURA_REFRESH_TOKEN secret means you logged in again (e.g. with a
    # different account), so forget the old saved login and use the new one.
    secret_id = hashlib.sha256(os.environ["OURA_REFRESH_TOKEN"].encode()).hexdigest()
    if state.get("secret_id") != secret_id:
        for key in ("access_token", "expires_at", "refresh_token"):
            state.pop(key, None)
        state["secret_id"] = secret_id

    if state.get("access_token") and state.get("expires_at", 0) > time.time() + 60:
        return state["access_token"]

    # Oura may hand out a new refresh token each time, so we keep the latest one
    # in state. The GitHub secret is the fallback for the very first run.
    candidates = [state.get("refresh_token"), os.environ["OURA_REFRESH_TOKEN"]]
    for refresh_token in dict.fromkeys(t for t in candidates if t):
        try:
            tokens = post_form(TOKEN_URL, {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": os.environ["OURA_CLIENT_ID"],
                "client_secret": os.environ["OURA_CLIENT_SECRET"],
            })
        except urllib.error.HTTPError as err:
            print(f"Refresh token rejected ({err.code}), trying the next one")
            continue
        state["access_token"] = tokens["access_token"]
        state["expires_at"] = time.time() + tokens.get("expires_in", 3600)
        state["refresh_token"] = tokens.get("refresh_token", refresh_token)
        print(f"Refreshed Oura login. Permissions granted: {tokens.get('scope', 'not stated')}")
        save_state(state)  # save right away so a new refresh token is never lost
        return state["access_token"]

    raise LoginBroken("No working refresh token. Run get_token.py again and update "
                      "the OURA_REFRESH_TOKEN secret.")


def load_settings():
    with open(GOALS_FILE) as f:
        settings = json.load(f)
    # Use your timezone so "today" and "this week" match your calendar
    os.environ["TZ"] = settings.get("timezone", "UTC")
    time.tzset()
    return settings


def week_start(day=None):
    day = day or dt.date.today()
    return day - dt.timedelta(days=day.weekday())  # Monday


def fetch_workouts(access_token, start=None):
    today = dt.date.today()
    start = start or min(week_start(), today - dt.timedelta(days=DAYS_TO_LOOK_BACK))
    end = today + dt.timedelta(days=1)
    params = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    data = []
    while True:  # Oura pages its results; follow next_token until done
        req = urllib.request.Request(f"{WORKOUT_URL}?{urllib.parse.urlencode(params)}",
                                     headers={"Authorization": f"Bearer {access_token}"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            page = json.load(resp)
        data.extend(page.get("data", []))
        if not page.get("next_token"):
            break
        params["next_token"] = page["next_token"]
    print(f"Asked Oura for workouts from {start} to {end} ({dt.datetime.now():%H:%M} local): got {len(data)}")
    return data


def describe(workout):
    """Turn one Oura workout into a short message, e.g. 'Running · 42 min · 386 kcal'."""
    start = dt.datetime.fromisoformat(workout["start_datetime"])
    end = dt.datetime.fromisoformat(workout["end_datetime"])
    minutes = round((end - start).total_seconds() / 60)

    title = (workout.get("label") or workout.get("activity") or "Workout")
    title = title.replace("_", " ").title()

    parts = [f"{minutes} min"]
    if workout.get("calories"):
        parts.append(f"{round(workout['calories'])} kcal")
    if workout.get("distance"):
        parts.append(f"{workout['distance'] / 1000:.1f} km")
    if workout.get("intensity"):
        parts.append(workout["intensity"])
    return title, " · ".join(parts)


def normalize(name):
    """'strength_training', 'strengthTraining' and 'Strength Training' all become
    'strength training'."""
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name or "")
    return " ".join(re.split(r"[\s_\-]+", name.lower())).strip()


def matching_goal(workout, goals):
    """Which goal does this workout count toward? Checked in this order:
    1. a word from a goal's "matches" in the label you gave the workout in Oura
    2. Oura's activity name listed exactly in a goal's "activities"
    3. a word from a goal's "matches" anywhere in Oura's activity name
    """
    label = normalize(workout.get("label"))
    activity = normalize(workout.get("activity"))
    if label:
        for goal in goals:
            if any(normalize(word) in label for word in goal.get("matches", [])):
                return goal
    for goal in goals:
        if activity and activity in {normalize(a) for a in goal.get("activities", [])}:
            return goal
    for goal in goals:
        if any(normalize(word) in activity for word in goal.get("matches", [])):
            return goal
    return None


def goal_counts(workouts, goals, day=None):
    """How many workouts count toward each goal in the week of `day` (default: this week)."""
    monday = week_start(day)
    sunday = monday + dt.timedelta(days=6)
    counts = {goal["name"]: 0 for goal in goals}
    for workout in workouts:
        goal = matching_goal(workout, goals)
        if goal and monday.isoformat() <= workout["day"] <= sunday.isoformat():
            counts[goal["name"]] += 1
    return counts


def weekly_progress(workouts, goals, day=None):
    """The progress lines for the week of `day` (default: this week)."""
    monday = week_start(day)
    counts = goal_counts(workouts, goals, day)
    done, lines = 0, []
    for goal in goals:
        target = goal.get("times_per_week", 1)
        count = counts[goal["name"]]
        if count >= target:
            done += 1
            lines.append(f"✅ {goal['name']}")
        else:
            extra = f" ({count}/{target})" if target > 1 else ""
            lines.append(f"⬜ {goal['name']}{extra}")

    week = "this week" if monday == week_start() else f"week of {monday:%b %-d}"
    if done == len(goals):
        summary = f"🎉 All {done} goals done {week}!"
    else:
        summary = f"{week[0].upper() + week[1:]}: {done} of {len(goals)} goals done"
    return summary + "\n" + "\n".join(lines)


def started(workout):
    """Start time as a real datetime, so workouts in different timezones sort right."""
    return dt.datetime.fromisoformat(workout["start_datetime"])


def notify(title, message, tags=("muscle",), priority=3):
    payload = {"topic": os.environ["NTFY_TOPIC"], "title": title,
               "message": message, "tags": list(tags), "priority": priority}
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=HTTP_TIMEOUT).close()
    print(f"Sent: {title} | {message}")


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def reminder_due(name, settings, state, now):
    """Is this week's reminder (e.g. "recap") due now and not yet sent?"""
    rule = (settings.get("reminders") or {}).get(name)
    if not rule:
        return False  # turned off in goals.json
    day = WEEKDAYS.index(rule["day"].lower())
    at = dt.time.fromisoformat(rule["time"])
    this_week = week_start(now.date()).isoformat()
    already_sent = state.get("reminders_sent", {}).get(name) == this_week
    # Sent on the first check at or after the set time, any time later that day
    return not already_sent and now.weekday() == day and now.time() >= at


def send_reminders(workouts, goals, settings, state):
    now = dt.datetime.now()
    this_week = week_start(now.date()).isoformat()
    sent = state.setdefault("reminders_sent", {})

    if reminder_due("midweek", settings, state, now):
        counts = goal_counts(workouts, goals)
        todo = [g["name"] for g in goals if counts[g["name"]] < g.get("times_per_week", 1)]
        if todo:  # nothing to nudge about if every goal is already done
            notify(f"Midweek check-in: {len(todo)} to go",
                   "Still to do this week: " + ", ".join(todo) + "\n\n"
                   + weekly_progress(workouts, goals), tags=["alarm_clock"])
        sent["midweek"] = this_week
        save_state(state)

    if reminder_due("recap", settings, state, now):
        notify("Your week in workouts", weekly_progress(workouts, goals),
               tags=["calendar"])
        sent["recap"] = this_week
        save_state(state)


def login(state):
    """Get an access token, and ping you once when the Oura login breaks or comes back."""
    try:
        token = get_access_token(state)
    except LoginBroken as err:
        if not state.get("login_broken"):
            notify("Oura login stopped working ⚠️",
                   "Workout alerts are paused. On your computer, run get_token.py again "
                   "and paste the new token into the OURA_REFRESH_TOKEN secret on GitHub.",
                   tags=["warning"], priority=4)
            state["login_broken"] = True
            save_state(state)
        raise SystemExit(str(err))
    if state.pop("login_broken", None):
        notify("Oura login is working again ✅", "Workout alerts are back on.",
               tags=["white_check_mark"])
        save_state(state)
    return token


def main():
    settings = load_settings()
    goals = settings["goals"]
    state = load_state()
    access_token = login(state)
    try:
        workouts = fetch_workouts(access_token)
    except urllib.error.HTTPError as err:
        if err.code != 401:
            raise
        # The saved access token was revoked early; get a fresh one and retry once.
        print("Saved Oura login was rejected, refreshing it")
        state.pop("access_token", None)
        workouts = fetch_workouts(login(state))

    first_run = "seen" not in state
    seen = state.setdefault("seen", {})  # workout id -> day, so we never ping twice

    if first_run:
        # Don't spam old workouts the first time; just say hello.
        notify("Oura pinger connected ✅", weekly_progress(workouts, goals))
    else:
        new = sorted((w for w in workouts if w["id"] not in seen), key=started)
        for workout in new:
            title, stats = describe(workout)
            goal = matching_goal(workout, goals)
            if goal:
                title = f"{goal['name']} ✅  ({title})"
            else:
                stats += f"\n(Not linked to a goal. Oura called it \"{workout.get('activity')}\")"
            # Progress only counts workouts up to this one, in that workout's own
            # week (a Sunday workout that syncs on Monday shows last week's tally)
            so_far = [w for w in workouts if started(w) <= started(workout)]
            day = dt.date.fromisoformat(workout["day"])
            notify(title, stats + "\n\n" + weekly_progress(so_far, goals, day))
            # Remember it right away, so a failure on the next ping never repeats this one
            seen[workout["id"]] = workout["day"]
            save_state(state)

    seen.update({w["id"]: w["day"] for w in workouts})
    cutoff = (min(week_start(), dt.date.today() - dt.timedelta(days=DAYS_TO_LOOK_BACK))
              - dt.timedelta(days=1)).isoformat()
    state["seen"] = {i: day for i, day in seen.items() if day >= cutoff}  # keep it small
    save_state(state)
    send_reminders(workouts, goals, settings, state)
    print(f"Checked {len(workouts)} workouts.")


if __name__ == "__main__":
    main()
