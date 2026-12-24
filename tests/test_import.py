"""Offline tests for plan_import.py: python tests/test_import.py
Made-up plans only. The AI is faked, including one that makes every kind of mistake, so nothing is sent anywhere."""
import json
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")
import plan_import as p  # noqa: E402

failed = 0


def check(name, ok, info=""):
    global failed
    failed += not ok
    print(("PASS  " if ok else "FAIL  ") + name + (f"   {info}" if not ok else ""))


CURRENT = {"version": 2, "name": "Old", "start": "2027-03-01", "races": [], "paces": {"easy": [380, 400]}, "cadence_target": [165, 170],
           "phases": [{"n": 1, "short": "B1", "name": "Block 1 · Base", "from": "2027-03-01", "to": "2027-05-30", "first_week": 1}],
           "gym": [{"from": "2027-03-01", "to": "2027-05-30", "days": {"Mon": "Old gym"}}], "notes": [],
           "sessions": [{"d": "2027-03-10", "type": "easy", "title": "Easy run", "km": 5}, {"d": "2027-04-07", "type": "easy", "title": "Easy run", "km": 5}]}


def run(md, ai=None):
    """The whole importer, as the GitHub job runs it. ai: a function(prompt, schema) -> answer, or None for no AI."""
    asked = []

    def fake(model, prompt, schema, **kw):
        asked.append(prompt)
        if "rows" in schema["properties"]:
            return ai(prompt, schema)
        raise RuntimeError("not under test")
    tmp = Path(tempfile.mkdtemp())
    (tmp / "plan.md").write_text(md, encoding="utf-8")
    (tmp / "plan.json").write_text(json.dumps(CURRENT), encoding="utf-8")
    p.ask_ai, p.pick_nvidia_model, p.nvidia_key = fake, lambda m: m, lambda: "test"
    p.PLAN_FILE, p.PREVIEW_FILE, p.CI_OUT, p.CI_ID = tmp / "plan.json", tmp / "data" / "p.html", str(tmp / "r.json"), "t"
    sys.argv = ["plan_import.py", str(tmp / "plan.md"), "--no-open", "--nvidia"] + ([] if ai else ["--no-ai"])
    out, sys.stdout = sys.stdout, open(tmp / "log.txt", "w", encoding="utf-8")
    try:
        p.main()
    finally:
        sys.stdout.close()
        sys.stdout = out
    r = json.loads((tmp / "r.json").read_text(encoding="utf-8"))
    r["asked"] = asked
    return r


def new_days(r):
    return {s["d"]: s for s in r["plan"]["sessions"] if s["d"] >= "2027-04-01"}


HEAD = "# Test plan\n\nMar 1, 2027\n\n"

# ---------------------------------------------------------------- 1. the standard schedule table
TABLE = """## Dashboard schedule

| Date | Type | Run | Km | Min | Gym |
| --- | --- | --- | --- | --- | --- |
| 2027-04-05 | easy | 5 km easy | 5 | | Legs A |
| 2027-04-06 | intervals | 6 × 300 m @ 50 s, 3 min | 6 | | |
| 2027-04-07 | rest | | | | Push |
| 2027-04-10 | long | 2 h run-walk | | 120 | |
| 2027-04-12 | rest | | | | Legs A |
| 2027-04-13 | tempo | 2 km + 4 km @ 5:25–5:30 + 1 km | 7 | | |
| 2027-04-17 | race | 800 m, goal 2:15, stretch 2:12 | 3 | | |
| 2027-04-24 | race | Spring 6 Hours, goal 50 km, fallback 42.2 km | 50 | 360 | |
"""
r = run(HEAD + "Any words here, laid out in any way.\n\n" + TABLE, ai=lambda *a: 1 / 0)
d = new_days(r)
check("table: every run is read", r["ok"] and sorted(d) == ["2027-04-05", "2027-04-06", "2027-04-10", "2027-04-13", "2027-04-17", "2027-04-24"], sorted(d))
check("table: no AI is asked", r["asked"] == [] and r["source"] == "schedule" and not r["ai_sessions"] and not r["unread"], r["unread"])
check("table: km and minutes are used as written", d["2027-04-06"]["km"] == 6 and d["2027-04-10"]["min"] == 120 and d["2027-04-10"]["km"] > 12)
check("table: pace comes from the words", d["2027-04-13"].get("pace") == [325, 330])
check("table: races", [(x["name"], x.get("goal"), x.get("goal_km"), x.get("fallback_km")) for x in r["plan"]["races"]] ==
      [("800 m", "2:15", None, None), ("Spring 6 Hours", None, 50, 42.2)], r["plan"]["races"])
g = r["plan"]["gym"]
check("table: gym days replace the old ones exactly", [x["days"] for x in g] == [{"Mon": "Old gym"}, {"Mon": "Legs A", "Wed": "Push"}, {"Mon": "Legs A"}] and
      g[0]["to"] == "2027-04-04", g)
check("table: earlier days are kept", r["plan"]["sessions"][0]["d"] == "2027-03-10")
ph = sorted(r["plan"]["phases"], key=lambda x: x["from"])
check("table: blocks don't overlap", all(a["to"] < b["from"] for a, b in zip(ph, ph[1:])) and ph[-1]["to"] == "2027-04-24", ph)

r = run(HEAD + "## Block 1: Spring 6 Hours, 5 Apr – 24 Apr\n\nRun on a 400 m track.\n\n" + TABLE.replace("5 km easy | 5 |", "6 × 80 m strides | 2.5 |"))
check("table: race details its section adds, no false alarm on strides", r["plan"]["races"][1].get("lap_m") == 400 and not any(k == "attn" for k, _ in r["flags"]), (r["plan"]["races"], r["flags"]))

bad = TABLE.replace("| 2027-04-06 | intervals |", "| 2027-04-31 | intervals |").replace("| tempo |", "| fartleky |").replace("| 5 km easy | 5 |", "| 5 km easy | five |")
r = run(HEAD + bad)
check("table: every bad row is listed as not read", len(r["unread"]) == 3 and len(new_days(r)) == 3, r["unread"])
r = run(HEAD + TABLE.replace("5 km easy | 5 |", "5 km easy | 15 |"))
check("table: words and Km that disagree are flagged", any("Km column says 15" in t for _, t in r["flags"]))
r = run(HEAD + "## Block 1: Base, 5 Apr – 24 Apr\n\n| Date | Run |\n| --- | --- |\n| Mon 5 Apr | 5 km easy |\n| Thu 8 Apr | 6 km easy |\n| Tue 13 Apr | 14 km easy |\n\n" + TABLE)
check("table: a run missing from it is caught", any("8 Apr" in u["what"] for u in r["unread"]), r["unread"])
check("table: distances that disagree are flagged", any("differ by more than 3 km" in t and "13 Apr" in t for _, t in r["flags"]))

# ---------------------------------------------------------------- 2. familiar tables under any heading, read by code
r = run(HEAD + "## Build phase, 5 Apr – 18 Apr\n\n| Week | Mon | Tue speed | Sat long |\n| --- | --- | --- | --- |\n| 5–11 Apr | 5 km easy | 6 × 400 m @ 90 s | 12 km |\n| Apr 12 – 18 | 5 km easy | rest | 14 km |\n")
check("no Block headings: code still reads it", len(new_days(r)) == 5 and not r["unread"], (sorted(new_days(r)), r["unread"]))
r = run(HEAD + "## Build\n\n| Day | 5–11 April | 12–18 April |\n| --- | --- | --- |\n| Monday | 5 km easy | rest |\n| Tuesday | 6 × 400 m @ 90 s | 5 km easy |\n| Saturday | Long run 12 km | Long run 14 km |\n")
check("weeks across the top: code reads it", sorted(new_days(r)) == ["2027-04-05", "2027-04-06", "2027-04-10", "2027-04-13", "2027-04-17"], sorted(new_days(r)))

# ---------------------------------------------------------------- 3. unfamiliar layouts: the AI points, code checks
ODD = HEAD + """## Spring block

| When | Quality work | Weekend | Total |
| --- | --- | --- | --- |
| 5–11 April | Tuesday: 6 × 400 m @ 90 s; Thursday: 6 km easy | 12 km long run on Sunday | 21 |
| 12–18 April | Tuesday: 5 km easy | 14 km long run on Sunday | 19 |

## Diet

| When | What |
| --- | --- |
| 5–11 April | SECRET 500 g rice |
"""
RIGHT = {1: [("2027-04-06", "6 × 400 m @ 90 s", "intervals"), ("2027-04-08", "6 km easy", "easy"), ("2027-04-11", "12 km long run", "long")],
         2: [("2027-04-13", "5 km easy", "easy"), ("2027-04-18", "14 km long run", "long")]}


def answer(rows, kind="runs"):
    return lambda *a: {"rows": [{"row": n, "is": kind, "runs": [dict(zip(("date", "text", "type"), x)) for x in xs]} for n, xs in rows.items()]}


def changed(row, i, new):
    rows = {n: list(xs) for n, xs in RIGHT.items()}
    if new is None:
        del rows[row][i]
    else:
        rows[row][i] = new
    return answer(rows)


r = run(ODD, answer(RIGHT))
o = {s["d"]: s for s in r["ai_sessions"]}
check("AI: all five runs are offered", r["ok"] and len(o) == 5 and not r["unread"], (sorted(o), r["unread"]))
check("AI: none of them is in the plan yet", not new_days(r))
check("AI: distance worked out by code", o["2027-04-08"]["km"] == 6 and o["2027-04-06"]["km"] == 2.4, o["2027-04-06"])
check("AI: diet isn't sent", r["asked"] and not any("SECRET" in q for q in r["asked"]))
check("AI: existing run on an offered week is shown as removed", [s["d"] for s in r["changes"]["removed"]] == ["2027-04-07"], r["changes"]["removed"])
for name, ans, text in [
        ("words that aren't in the plan", changed(1, 1, ("2027-04-08", "8 km easy", "easy")), "6 km easy"),
        ("a date outside the row", changed(1, 1, ("2027-04-15", "6 km easy", "easy")), "6 km easy"),
        ("the wrong weekday", changed(1, 1, ("2027-04-07", "6 km easy", "easy")), "6 km easy"),
        ("a nonsense date", changed(1, 1, ("soon", "6 km easy", "easy")), "6 km easy"),
        ("a run left out", changed(1, 1, None), "6 km easy"),
        ("a run left out of the weekend", changed(2, 1, None), "14 km long run")]:
    r = run(ODD, ans)
    check(f"AI mistake caught: {name}", len(r["ai_sessions"]) == 4 and any(text in u["what"] for u in r["unread"]), r["unread"])
r = run(ODD, answer({1: RIGHT[1]}))
check("AI mistake caught: a whole row skipped", len(r["ai_sessions"]) == 3 and any("12–18 April" in u["what"] for u in r["unread"]), r["unread"])
r = run(ODD, lambda *a: {"rows": [{"row": 1, "is": "rest", "runs": []}, answer(RIGHT)()["rows"][1]]})
check("AI mistake caught: a training row called rest", len(r["ai_sessions"]) == 2 and any("rest" in u["why"] for u in r["unread"]), r["unread"])
r = run(ODD, lambda *a: {"rows": "??"})
check("AI answers rubbish: plan refused, with help", not r["ok"] and r.get("help") == "schedule", r.get("error"))
r = run(ODD.replace("| 21 |", "| 45 |"), answer(RIGHT))
check("AI: weekly total that doesn't add up is flagged", any("45 km" in c for c in r["ai_sessions"][0]["concerns"]))
r = run(ODD.replace("Tuesday: 5 km easy", "5 km easy"), answer(RIGHT))
check("AI: a day it had to choose is flagged", any("doesn't name the day" in c for s in r["ai_sessions"] for c in s["concerns"]))
r = run(ODD)
check("no AI: refused, nothing guessed", not r["ok"] and "nothing was changed" in r["error"])

r = run(ODD.replace("## Spring block", "## Block 1: Base, 1 Apr – 4 Apr\n\n| Date | Run |\n| --- | --- |\n| Fri 2 Apr | 5 km easy |\n\n## Spring block"))
check("half familiar, no AI: the rest still loads and the gap is listed", r["ok"] and list(new_days(r)) == ["2027-04-02"] and len(r["unread"]) == 2, r.get("unread"))

BULLETS = HEAD + "## Week 1 (5–11 April)\n\n- Monday: 5 km easy\n- Tuesday: rest\n- Sunday: 12 km long run\n\n## Gym\n\n- Monday: 3 × 10 squats\n"
r = run(BULLETS, lambda *a: {"rows": [{"row": 1, "is": "runs", "runs": [{"date": "2027-04-05", "text": "5 km easy", "type": "easy"}]},
                                      {"row": 2, "is": "runs", "runs": [{"date": "2027-04-11", "text": "12 km long run", "type": "long"}]}]})
check("a plan written as bullets, no tables", [s["d"] for s in r.get("ai_sessions", [])] == ["2027-04-05", "2027-04-11"] and "squats" not in r["asked"][0], r)

EXTRA = HEAD + "## Block 1: Base, 5 Apr – 18 Apr\n\n| Week | Tue speed | Thu | Weekend |\n| --- | --- | --- | --- |\n| 5–11 Apr | 6 × 400 m @ 90 s | 6 km easy | Sun 12 km long run |\n| 12–18 Apr | 5 km easy | rest | Sun 14 km long run |\n"
r = run(EXTRA)
check("a column code can't place isn't dropped silently", len(new_days(r)) == 3 and len(r["unread"]) == 2, r["unread"])
r = run(EXTRA, answer({1: [("2027-04-11", "12 km long run", "long")], 2: [("2027-04-18", "14 km long run", "long")]}))
check("... and the AI can offer it", [s["d"] for s in r["ai_sessions"]] == ["2027-04-11", "2027-04-18"] and not r["unread"], r["unread"])

LOOSE = HEAD + """## Spring

| When | Easy stuff | Weekend | Volume |
| --- | --- | --- | --- |
| Week of April 5th | Mon and Thu 5 km easy | 12 km long run on Sunday | 22 |
| Week of April 12th | fartlek, 40 min with 10 x 1 min fast, Tues | Race! 10 km on Sat 17 April, goal 52:00 | 17 |

- Mon 19 April: 10 miles, easy
"""
r = run(LOOSE, answer({1: [("2027-04-05", "5 km easy", "easy"), ("2027-04-08", "5 km easy", "easy"), ("2027-04-11", "12 km long run", "long")],
                       2: [("2027-04-13", "fartlek, 40 min with 10 x 1 min fast", "intervals"), ("2027-04-17", "Race! 10 km on Sat 17 April, goal 52:00", "race")],
                       3: [("2027-04-19", "19 April: 10 miles, easy", "easy")]}))
o = {s["d"]: s for s in r["ai_sessions"]}
check("loose wording: all six runs", len(o) == 6 and not r["unread"], (sorted(o), r["unread"]))
check("loose wording: miles, minutes and race", o["2027-04-19"]["km"] == 16.1 and o["2027-04-19"]["title"] == "10 miles, easy" and o["2027-04-13"].get("min") == 40 and
      o["2027-04-17"].get("race", {}).get("goal") == "52:00" and o["2027-04-17"]["title"] == "10 km race", o)
check("loose wording: nothing to worry about", not any(s["concerns"] for s in r["ai_sessions"] if s["type"] != "long"), [s["concerns"] for s in r["ai_sessions"]])

r = run(LOOSE, answer({1: [("2027-04-05", "5 km easy", "easy"), ("2027-04-08", "5 km easy", "easy"), ("2027-04-11", "12 km long run", "long")],
                       2: [("2027-04-13", "fartlek, 40 min with 10 x 1 min fast", "intervals"), ("2027-04-17", "10 km", "race")],
                       3: [("2027-04-19", "19 April: 10 miles, easy", "easy")]}))
o = {s["d"]: s for s in r["ai_sessions"]}
check("race goal is found even if the AI copies only the distance", o["2027-04-17"].get("race", {}).get("goal") == "52:00" and not r["unread"], (o["2027-04-17"], r["unread"]))

# ---------------------------------------------------------------- 4. dates written in other ways
for text, want in [("2027-04-06", ("2027-04-06",) * 2), ("Tue 6 April", ("2027-04-06",) * 2), ("Tuesday, Apr 6th", ("2027-04-06",) * 2), ("6–12 Apr", ("2027-04-06", "2027-04-12")),
                   ("Apr 6 – 12", ("2027-04-06", "2027-04-12")), ("28 Mar – 3 Apr", ("2027-03-28", "2027-04-03")), ("28 Dec 2027 – 3 Jan 2028", ("2027-12-28", "2028-01-03")),
                   ("Week 2 · Apr 6", ("2027-04-06",) * 2), ("w/c 5 April", ("2027-04-05",) * 2), ("Week 6–12 Apr", ("2027-04-06", "2027-04-12")), ("Week 3 (12–18 April)", ("2027-04-12", "2027-04-18")), ("31 Feb", None), ("Marathon 42 km", None), ("6 × 300 m", None), ("12 km", None), ("Week 3", None)]:
    got = p.loose_dates(text, p.YearTracker(date(2027, 3, 1)))
    check(f"date: {text}", (got and tuple(x.isoformat() for x in got)) == want, got)

print("\nAll passed." if not failed else f"\n{failed} FAILED")
sys.exit(bool(failed))
