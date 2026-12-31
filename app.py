"""MediTrack in-house API.

POST /schedule   turns an instruction into a list of reminder times
POST /adherence  calculates adherence statistics from dose records
GET  /           a small page for testing both in a browser
"""
import re
from datetime import date, datetime, timedelta

from flask import Flask, jsonify, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1_000_000  # refuse very large requests

WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twelve": 12, "fourteen": 14,
}
NUM = r"(\d+|" + "|".join(WORDS) + r")"

# Reminder times for each number of doses per day
DAILY_TIMES = {
    1: ["08:00"],
    2: ["08:00", "20:00"],
    3: ["08:00", "13:00", "20:00"],
    4: ["08:00", "12:00", "16:00", "20:00"],
}
GRACE = timedelta(minutes=60)  # after this, an unanswered dose is "missed"


def to_int(text):
    return WORDS[text] if text in WORDS else int(text)


def parse_instruction(text):
    """Read an instruction. Raise ValueError instead of guessing."""
    t = " ".join(text.lower().split())
    if not t:
        raise ValueError("Please enter an instruction.")

    if re.search(r"as needed|when needed|if needed|every other|alternate|week(ly)? basis"
                 r"|weekly|(a|per|every) week|every " + NUM + r" (days?|weeks?)", t):
        raise ValueError("Only daily medicines are supported.")

    # How often
    per_day = None
    m = re.search(NUM + r" ?(?:times|x) ?(?:a day|per day|daily|every day|each day)", t)
    if m:
        per_day = to_int(m.group(1))
    elif re.search(r"\bonce\b", t):
        per_day = 1
    elif re.search(r"\btwice\b", t):
        per_day = 2
    elif re.search(r"\bthrice\b", t):
        per_day = 3

    hours = None
    m = re.search(r"every " + NUM + r" ?(?:hours?|hrs?)\b", t)
    if m:
        hours = to_int(m.group(1))
        if hours not in (4, 6, 8, 12, 24):
            raise ValueError("Use every 4, 6, 8, 12 or 24 hours.")

    if per_day is None and hours is None:
        raise ValueError("Say how often, for example: 3 times a day.")
    if per_day is not None and hours is not None and per_day * hours != 24:
        raise ValueError("The times per day and the hours do not match.")
    if hours is None and per_day not in DAILY_TIMES:
        raise ValueError("Use 1 to 4 times a day.")

    # How long
    m = re.search(NUM + r" (day|week)s?\b", t)
    if not m:
        raise ValueError("Say how long, for example: for 5 days.")
    days = to_int(m.group(1)) * (7 if m.group(2) == "week" else 1)
    if not 1 <= days <= 90:
        raise ValueError("Use 1 to 90 days.")

    # Extra note
    note = ""
    m = re.search(r"\b(before|after|with) (?:meals?|food|eating)\b", t)
    if m:
        note = m.group(1).capitalize() + " meals"
    bedtime = bool(re.search(r"bedtime|before bed|before sleep|at night", t))
    if bedtime:
        if per_day != 1:
            raise ValueError("Bedtime only works with once a day.")
        note = "At bedtime"

    return per_day, hours, days, note, bedtime


def read_amount(text):
    """Find the amount for each dose, such as 5 ml or 2 tablets."""
    t = " ".join(text.lower().split())
    # Skip a strength such as 120 mg/5 ml
    m = re.search(r"(?<![/\d.])(?<!/ )(\d+(?:\.\d+)?) ?ml\b", t)
    if m:
        amount = float(m.group(1))
        return (amount, "ml") if 0 < amount <= 100 else (None, None)
    # Insulin. "10u" is not accepted, because it is easy to misread as 100.
    m = re.search(r"(?<![/\d.])(\d+(?:\.5)?) ?units?\b(?! ?/)", t)
    if m:
        amount = float(m.group(1))
        return (amount, "unit") if 0 < amount <= 100 else (None, None)
    m = re.search(r"\b" + NUM + r" (tablet|capsule)s?\b", t)
    if m and 1 <= to_int(m.group(1)) <= 10:
        return to_int(m.group(1)), m.group(2)
    return None, None


def check_times(times):
    """Check times chosen in the app, such as ["08:00", "13:30"]."""
    if not isinstance(times, list) or not 1 <= len(times) <= 6:
        raise ValueError("Choose 1 to 6 reminder times.")
    for t in times:
        if not isinstance(t, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
            raise ValueError("Reminder times must look like 08:00.")
    if len(set(times)) != len(times):
        raise ValueError("Two reminder times are the same.")
    return sorted(times)


def check_days(days):
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 90:
        raise ValueError("Use 1 to 90 days.")
    return days


def make_reminders(slots, total, start, not_before):
    """List the next `total` reminders. Times that already passed are not
    used, and the course continues until every dose is included."""
    reminders = []
    day = start
    while len(reminders) < total:
        for slot in slots:
            t = datetime.fromisoformat(f"{day}T{slot}")
            if t >= not_before and len(reminders) < total:
                reminders.append(t)
        day += timedelta(days=1)
    return reminders


def build_schedule(data):
    start = data.get("start_date")
    start = date.fromisoformat(start) if start else date.today()
    not_before = datetime.combine(start, datetime.min.time())
    note = ""
    amount = unit = None

    if data.get("times") is not None:
        # The user chose the times in the app
        slots = check_times(data["times"])
        days = check_days(data.get("days"))
        count = "Once" if len(slots) == 1 else f"{len(slots)} times"
        text = f"{count} a day for {days} day{'' if days == 1 else 's'}"
    else:
        # The user typed the instruction from the medicine label
        text = str(data.get("instruction", ""))
        per_day, hours, days, note, bedtime = parse_instruction(text)
        amount, unit = read_amount(text)
        if hours:
            slots = sorted(f"{(8 + h) % 24:02}:00" for h in range(0, 24, hours))
            not_before = not_before.replace(hour=8)
        else:
            slots = ["22:00"] if bedtime else DAILY_TIMES[per_day]

    if data.get("start_after"):
        not_before = max(not_before, datetime.fromisoformat(data["start_after"]))
        start = max(start, not_before.date())

    reminders = make_reminders(slots, days * len(slots), start, not_before)
    return {
        "instruction": text,
        "note": note,
        "amount": amount,
        "unit": unit,
        "days": days,
        "times": slots,
        "total_doses": len(reminders),
        "reminders": [x.isoformat(timespec="minutes") for x in reminders],
    }


def calculate_adherence(doses, now):
    counts = {"taken": 0, "skipped": 0, "missed": 0, "upcoming": 0}
    finished = []
    by_day = {}
    for dose in sorted(doses, key=lambda d: datetime.fromisoformat(d["time"])):
        status = dose["status"].lower()
        if status not in ("taken", "skipped", "pending", "snoozed"):
            raise ValueError("Unknown status: " + dose["status"])
        if status in ("pending", "snoozed"):
            due = datetime.fromisoformat(dose["time"])
            status = "missed" if now > due + GRACE else "upcoming"
        counts[status] += 1
        if status != "upcoming":
            finished.append(status)
            by_day.setdefault(dose["time"][:10], []).append(status)

    streak = 0
    for status in reversed(finished):
        if status != "taken":
            break
        streak += 1

    # Days in a row with every dose taken
    streak_days = 0
    for day in sorted(by_day, reverse=True):
        if any(status != "taken" for status in by_day[day]):
            break
        streak_days += 1

    percent = round(100 * counts["taken"] / len(finished), 1) if finished else None
    return {**counts, "adherence_percent": percent, "streak_doses": streak,
            "streak_days": streak_days}


@app.post("/schedule")
def schedule():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Send JSON data."), 400
    try:
        return jsonify(build_schedule(data))
    except (ValueError, TypeError) as e:
        return jsonify(error=str(e)), 400


@app.post("/adherence")
def adherence():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("doses"), list):
        return jsonify(error="Send JSON data with a list called doses."), 400
    try:
        # The app sends the phone's time, because an online server uses
        # another time zone.
        sent = data.get("now")
        now = datetime.fromisoformat(sent) if sent else datetime.now()
        return jsonify(calculate_adherence(data["doses"], now))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        return jsonify(error="Invalid dose record: " + str(e)), 400


@app.get("/")
def home():
    return """<!doctype html><meta charset="utf-8"><title>MediTrack API</title>
<style>body{font:16px sans-serif;max-width:640px;margin:40px auto;padding:0 16px}
input{width:100%;padding:10px;box-sizing:border-box}button{margin:12px 8px 12px 0;padding:10px 16px}
pre{background:#eef5f4;padding:16px;white-space:pre-wrap}</style>
<h1>MediTrack API is running</h1>
<label>Instruction<input id="i" value="3 times a day after meals for 5 days"></label>
<button onclick="send('/schedule',{instruction:i.value})">Generate schedule</button>
<button onclick="send('/adherence',{doses:sample})">Test adherence (12 of 15 taken)</button>
<pre id="out">The result will appear here.</pre>
<script>
const i=document.getElementById('i'),out=document.getElementById('out');
const sample=[...Array(15)].map((_,n)=>({
  time:'2026-01-'+String(n+1).padStart(2,'0')+'T08:00',
  status:[2,5,8].includes(n)?'Skipped':'Taken'}));
async function send(url,body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)});
  out.textContent=JSON.stringify(await r.json(),null,2);
}
</script>"""


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
