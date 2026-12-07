# oura-workout-alert
Links to your Oura ring and your weekly fitness goals to alert you after each workout reminding you how far you are against your goal.

<img width="320" height="695" alt="demo" src="https://github.com/user-attachments/assets/fc9e8484-71b7-495a-8bc6-326d381c1845" />


**architecture**

<img width="774" height="676" alt="Screenshot 2569-10-19 at 23 34 16" src="https://github.com/user-attachments/assets/7954254d-3599-425a-93f1-e1a66c36d154" />


## Settings (goals.json)

- **timezone**: your timezone, so "this week" matches your calendar.
- **reminders**: when to get a nudge. `midweek` lists the goals you haven't hit yet (skipped if you're all done). `recap` sends your week's tally. Set either to `null` to turn it off.
- **goals**: each goal has a `name`, `times_per_week`, and two ways to match a workout:
  - `activities`: Oura's exact activity names, e.g. `"strength_training"`. When a workout doesn't match any goal, its ping tells you the name Oura used, so you can copy it here.
  - `matches`: words to look for. A word in the label you gave the workout in Oura wins first, then exact `activities`, then words in Oura's activity name.

## Secrets (GitHub → Settings → Secrets and variables → Actions)

- `OURA_CLIENT_ID`, `OURA_CLIENT_SECRET`, `OURA_REFRESH_TOKEN` (from `get_token.py`), `NTFY_TOPIC`.
- `STATE_KEY` (optional): a long random password used to encrypt the saved Oura login. Without it, the key is derived from `OURA_CLIENT_SECRET`.

If the Oura login stops working you'll get one ping telling you to run `get_token.py` again, and another when it's back.
