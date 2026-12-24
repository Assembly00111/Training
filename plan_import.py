"""Import a training plan written in Markdown into plan.json.

  python plan_import.py "<plan>.md"            read, check, preview, then ask to save
  python plan_import.py "<plan>.md" --no-ai    skip the second (AI) reader

How it stays reliable:
  1. Code reads the plan's tables. Whatever it reads is exact; anything it can't
     read is reported, never guessed.
  2. A local AI model (Ollama, qwen3 by default) reads each week again on its
     own. Where the two readers disagree, the preview flags it.
  3. Rule checks run on the result: the plan's own weekly totals, one session
     per day, dates inside their week, races where the text says, and so on.
  4. A plan that ends with a schedule table (Date | Type | Run | Km | Min | Gym) is
     read from that table alone. Other unfamiliar layouts go to the AI, whose
     findings are checked by code and only added if you accept them.
  5. Nothing is saved until you look at the preview and type "y".
Standard library only. The plan never leaves this computer except as the final
plan.json saved to your GitHub repository.
"""
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PLAN_FILE = ROOT / "plan.json"
PREVIEW_FILE = ROOT / "data" / "plan_preview.html"
BACKUP_DIR = ROOT / "data" / "plan_backups"
OLLAMA = "http://127.0.0.1:11434"

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
DAY_RE = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
EASY_PACE_MIN = 6.5      # min/km, used only to turn "10 min easy" into a distance
RACE_PACE_MIN = 5.5
WARMUP_KM_PHASE2 = 3.0   # Phase 2 speed sessions: 10 min jog + drills + strides + cool-down


# ---------------------------------------------------------------- utilities
def clean(s):
    """Strip Markdown emphasis, escapes and extra spaces from a cell."""
    s = re.sub(r"\*\*|__|`", "", s or "")
    s = s.replace("\\~", "~").replace("\\|", "|").replace("\\", "")
    return re.sub(r"\s+", " ", s).strip()


def parse_day_month(text, year_hint):
    """Find 'Nov 24' or '24 Nov' in text -> (month, day) or None."""
    m = re.search(r"\b([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2})\b", text)
    if m and m.group(1).lower() in MONTHS:
        return MONTHS[m.group(1).lower()], int(m.group(2))
    m = re.search(r"\b(\d{1,2})\s+([A-Z][a-z]{2})[a-z]*\b", text)
    if m and m.group(2).lower() in MONTHS:
        return MONTHS[m.group(2).lower()], int(m.group(1))
    return None


class YearTracker:
    """Gives dates a year, rolling over when months go backwards (Dec -> Jan)."""
    def __init__(self, start):
        self.last = start

    def date(self, month, day):
        y = self.last.year
        d = date(y, month, day)
        if d < self.last - timedelta(days=60):
            d = date(y + 1, month, day)
        self.last = max(self.last, d)
        return d


def monday(d):
    return d - timedelta(days=d.weekday())


def pace_of(term):
    m = re.search(r"@\s*(\d{1,2}):(\d{2})\b", term)
    if m:
        return int(m.group(1)) + int(m.group(2)) / 60
    if "race pace" in term:
        return RACE_PACE_MIN
    return EASY_PACE_MIN


def split_top(s, sep="+"):
    out, depth, cur = [], 0, ""
    for ch in s:
        depth += ch == "("
        depth -= ch == ")"
        if ch == sep and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return [p.strip() for p in out if p.strip()]


def term_km(term):
    t = term.strip()
    m = re.match(r"^(\d+)\s*x\s*\((.*)\)", t)
    if m:
        inner = sum_km(m.group(2))
        return int(m.group(1)) * inner if inner else None
    m = re.match(r"^(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*(km|m)\b", t)
    if m:
        return int(m.group(1)) * float(m.group(2)) * (1 if m.group(3) == "km" else 0.001)
    m = re.match(r"^(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*min\b", t)
    if m:
        return int(m.group(1)) * float(m.group(2)) / pace_of(t)
    m = re.match(r"^(\d+)\s*x\s*(\d{3,4})\b", t)
    if m:
        return int(m.group(1)) * int(m.group(2)) / 1000
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(km|m)\b", t)
    if m:
        return float(m.group(1)) * (1 if m.group(2) == "km" else 0.001)
    m = re.match(r"^(\d{3,4})\s*@", t)
    if m:
        return int(m.group(1)) / 1000
    m = re.match(r"^(\d+(?:\.\d+)?)\s*min\b", t)
    if m:
        return float(m.group(1)) / pace_of(t)
    return None


def sum_km(s):
    parts = [term_km(p) for p in split_top(s)]
    known = [p for p in parts if p is not None]
    return sum(known) if known else None


def estimate_km(text):
    """Distance of the running described in a cell, e.g. '2 km + 5 km @ 5:35 + 1 km' -> 8."""
    t = clean(text).lower().replace("×", "x").replace("−", "-")
    t = re.sub(r"^[a-z][a-z \-]{0,30}:\s*", "", t)  # drop a leading label such as "checkpoint:"
    t = re.sub(r"\(([^()]*)\)", lambda m: m.group(0) if "+" in m.group(1) else "", t)  # drop '(5:02)', keep grouped reps
    head = split_top(t, ",")[0] if t else ""
    km = sum_km(head)
    return round(km, 1) if km else None


# ---------------------------------------------------------------- Markdown structure
def sections(md):
    """[(level, heading, start_index)] for every heading."""
    return [(len(m.group(1)), m.group(2).strip(), m.start()) for m in re.finditer(r"^(#{1,6})\s+(.+)$", md, re.M)]


def heading_at(secs, pos, level=2):
    h = ""
    for lv, text, start in secs:
        if start > pos:
            break
        if lv <= level:
            h = text
    return h


def tables(md):
    """Every Markdown table: {'header': [...], 'rows': [[...]], 'pos': index}."""
    out, lines, pos = [], md.split("\n"), 0
    i = 0
    offsets = []
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{3,}", lines[i + 1]):
            cells = lambda ln: [c.strip() for c in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
            header = [clean(c) for c in cells(lines[i])]
            rows, j = [], i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                rows.append(cells(lines[j]))
                j += 1
            out.append({"header": header, "rows": rows, "pos": offsets[i]})
            i = j
        else:
            i += 1
    return out


def column_day(h):
    m = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)", h.lower())
    return m.group(1).title() if m else None


def column_hint(h):
    h = h.lower()
    if "long" in h:
        return "long"
    if "tempo" in h:
        return "tempo"
    if re.search(r"interval|speed|specific|track|reps?\b", h):
        return "intervals"
    if "easy" in h:
        return "easy"
    return None


def classify(cell, hint):
    t = clean(cell).lower()
    if re.search(r"\brace\b", t) and "race pace" not in t:
        return "race"
    if hint == "long":
        return "long"
    if re.search(r"\beasy\b", t) and not re.search(r"@|×|\bx\s*\d|\d\s*x\b", t):
        return "easy"
    if hint:
        return hint
    return "intervals" if re.search(r"@|×", t) else "easy"


# ---------------------------------------------------------------- code reader
def read_plan(md):
    secs = sections(md)
    issues, notes_rules = [], []
    m = re.search(r"\b([A-Z][a-z]{2}) (\d{1,2}), (\d{4})\b", md[:600])
    start = date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))) if m else date.today()
    years = YearTracker(start)

    # prose rules that change sessions
    optional_rules = []  # (phase heading, week_from, week_to, {days})
    for mm in re.finditer(rf"Weeks? (\d+)\s*[–-]\s*(\d+)[^:\n]*:\**\s*({DAY_RE}(?:\s*,\s*{DAY_RE})*(?:,?\s+and\s+{DAY_RE})?)\s+(?:are|is)\s+optional", md):
        optional_rules.append((heading_at(secs, mm.start()), int(mm.group(1)), int(mm.group(2)), set(re.findall(DAY_RE, mm.group(3)))))
    layout_rules = {}  # phase heading -> [(day, km)]
    for mm in re.finditer(r"Weekly layout:([^\n]+)", md):
        items = re.findall(rf"({DAY_RE}) easy (\d+(?:\.\d+)?) ?km", mm.group(1))
        if items:
            layout_rules[heading_at(secs, mm.start())] = [(d, float(k)) for d, k in items]
    extra_rules = []  # (phase heading, day, week_from, week_to, text)
    for mm in re.finditer(rf"Add (\d+\s*[×x]\s*\d+\s*m [a-z ]+?) at the end of ({DAY_RE})[a-z]* in weeks (\d+)\s*[–-]\s*(\d+)", md):
        extra_rules.append((heading_at(secs, mm.start()), mm.group(2), int(mm.group(3)), int(mm.group(4)), clean(mm.group(1))))
    race_around = None
    mm = re.search(r"race (?:around|on) (\d{1,2}) ([A-Z][a-z]+)", md)
    if mm and mm.group(2)[:3].lower() in MONTHS:
        race_around = (MONTHS[mm.group(2)[:3].lower()], int(mm.group(1)))

    weeks, sessions = [], []
    phase_no = 0
    consumed, skipped = set(), {}
    for ti, tb in enumerate(tables(md)):
        hdr = tb["header"]
        week_col = next((i for i, h in enumerate(hdr) if re.match(r"^week\b", h, re.I)), None)
        day_cols = [(i, column_day(h), column_hint(h)) for i, h in enumerate(hdr) if column_day(h)]
        if week_col is None or len(day_cols) < 2:
            continue
        consumed.add(ti)
        heading = heading_at(secs, tb["pos"])
        hm = re.search(r"Phase\s*(\d+)", heading)
        phase_no = int(hm.group(1)) if hm else phase_no + 1
        total_col = next((i for i, h in enumerate(hdr) if re.match(r"^total", h, re.I)), None)
        for r_i, row in enumerate(tb["rows"]):
            label = clean(row[week_col]) if week_col < len(row) else ""
            wkm = re.match(r"^\s*(?:week\s*)?(\d+)", label, re.I)
            dm = parse_day_month(label, start.year)
            rng = parse_range_dates(label, YearTracker(start))
            if rng and dm:                                   # "6–12 Apr": the week starts on the 6th, and the 6 isn't a week number
                dm = (rng[0].month, rng[0].day)
                if not re.match(r"^\s*(?:week\s*)?\d+\s*[·:(]", label, re.I):
                    wkm = re.match(r"(\d+)", str(r_i + 1))
            if not wkm or not dm:
                issues.append(("error", f"{heading}: couldn't read the week label '{label}' (row {r_i + 1}). That row was skipped."))
                skipped.setdefault(ti, []).append(r_i)
                continue
            wk = int(wkm.group(1))
            wk_start = monday(years.date(*dm))
            row_sessions = []
            for col, day, hint in day_cols:
                cell = row[col] if col < len(row) else ""
                text = clean(cell)
                if not text or re.fullmatch(r"[—–\-]+|rest\.?|off", text, re.I):
                    continue
                kind = classify(cell, hint)
                recovery = "recovery" in label.lower()
                if recovery and kind != "race":
                    kind = "easy"  # a recovery week is all easy running
                d = wk_start + timedelta(days=DAYS.index(day))
                if kind == "race":
                    rd = parse_day_month(text, start.year)
                    named_day = re.search(DAY_RE, text)
                    if rd:
                        d = years.date(*rd)
                    elif named_day:
                        d = wk_start + timedelta(days=DAYS.index(named_day.group(0)))
                    elif race_around and wk_start <= date(wk_start.year, *race_around) <= wk_start + timedelta(days=6):
                        d = date(wk_start.year, *race_around)
                    elif race_around and wk_start <= date(wk_start.year + 1, *race_around) <= wk_start + timedelta(days=6):
                        d = date(wk_start.year + 1, *race_around)
                s = {"d": d.isoformat(), "ph": phase_no, "wk": wk, "type": kind, "title": text, "day": DAYS[d.weekday()],
                     "km": estimate_km(text), "_bold": re.findall(r"\*\*([^*]+)\*\*", cell), "_src": "table"}
                if re.search(r"\(skip if|optional", text, re.I):
                    s["optional"] = True
                # a bare distance ("4 km", "10 km easy") reads better as a named run
                if kind in ("easy", "long") and re.fullmatch(r"\d+(?:\.\d+)?\s*km(?: easy)?", text, re.I):
                    s["title"] = ("Easy run" if kind == "easy" else "Long run" + (", easy" if "easy" in text.lower() else "")) + (" (recovery)" if recovery else "")
                row_sessions.append(s)
            # prose rules
            for d_name, km in layout_rules.get(heading, []):
                if "recovery" in label.lower() or any(s["day"] == d_name for s in row_sessions):
                    continue
                d = wk_start + timedelta(days=DAYS.index(d_name))
                row_sessions.append({"d": d.isoformat(), "ph": phase_no, "wk": wk, "type": "easy", "title": "Easy run",
                                     "day": d_name, "km": km, "_bold": [], "_src": "layout"})
            for h, d_name, w0, w1, extra in extra_rules:
                if h == heading and w0 <= wk <= w1:
                    for s in row_sessions:
                        if s["day"] == d_name and s["type"] == "intervals":
                            s["title"] += f" + {extra}"
                            s["_extra_km"] = estimate_km(extra) or 0
            for h, w0, w1, days in optional_rules:
                if h == heading and w0 <= wk <= w1:
                    for s in row_sessions:
                        if s["day"] in days:
                            s["optional"] = True
            # weekly total check (the plan's own "Total" column)
            total = None
            if total_col is not None and total_col < len(row):
                tm = re.search(r"(\d+(?:\.\d+)?)\s*km", clean(row[total_col]))
                total = float(tm.group(1)) if tm else None
            weeks.append({"phase": phase_no, "wk": wk, "label": label, "start": wk_start, "heading": heading,
                          "header": hdr, "row": [clean(c) for c in row], "sessions": row_sessions, "total": total})
            sessions += row_sessions

    # finish sessions: easy in Phase 2+ uses the Phase 2 easy pace, distances, keys
    half_goal = re.search(r"Goal for ([A-Z][a-z]{2,8} \d{1,2})", md)
    for s in sessions:
        if s["type"] == "easy" and s["ph"] >= 2:
            s["type"] = "easy2"
        if s["type"] == "race":
            is_half = s["ph"] == 1 or "half" in heading_for_phase(weeks, s["ph"]).lower()
            s["km"] = 21.1 if is_half else round(0.8 + WARMUP_KM_PHASE2, 1)
            s["key"] = "Half marathon" if is_half else ("800 m race" if "800" in heading_for_phase(weeks, s["ph"]) else "Race")
            s["title"] = "Half marathon race" if is_half else ("800 m race" + (" (date to confirm)" if race_around else ""))
        else:
            if s["km"] is None:
                issues.append(("warn", f"{s['d']}: couldn't work out the distance of '{s['title']}'. Set to 0 km; fix it in Edit plan."))
                s["km"] = 0
            if s["type"] == "intervals" and s["ph"] >= 2:
                s["km"] = round(s["km"] + WARMUP_KM_PHASE2 + s.get("_extra_km", 0), 1)
            for b in s["_bold"]:
                b = clean(b).split(",")[0].rstrip(":").strip()
                if b and not re.fullmatch(r"race.*", b, re.I):
                    s["key"] = b if len(b) > 12 else f"{b} {TYPE_WORD.get(s['type'], '')}".strip()
    return {"start": start, "weeks": weeks, "sessions": sessions, "issues": issues, "consumed": consumed, "skipped": skipped}


TYPE_WORD = {"tempo": "tempo", "long": "long run", "intervals": "session", "easy": "run", "easy2": "run"}


def heading_for_phase(weeks, ph):
    return next((w["heading"] for w in weeks if w["phase"] == ph), "")


def read_settings(md):
    """Goals, checkpoint, paces, cadence target and coach notes, read by code."""
    out, found = {}, {}
    m = re.search(r"Goal for ([A-Z][a-z]{2,8} \d{1,2}):\s*\**\s*(\d:\d{2}(?::\d{2})?)", md)
    if m:
        g = m.group(2)
        out["half_goal"] = g if g.count(":") == 2 else g + ":00"
    m = re.search(r"\*\*Goal:\s*(\d:\d{2})[^*\n]*?stretch\s*(\d:\d{2})", md)
    if m:
        out["goal_800"], out["stretch_800"] = m.group(1), m.group(2)
    m = re.search(r"[Cc]heckpoint (passed|failed|not passed) on (\d{1,2} [A-Z][a-z]{2,8}|[A-Z][a-z]{2,8} \d{1,2})", md)
    if m:
        out["checkpoint"] = "passed" if m.group(1) == "passed" else "failed"
        out["checkpoint_date"] = m.group(2)
    m = re.search(r"[Aa]im for (\d{3})\s*[–-]\s*(\d{3})", md)
    if m:
        out["cadence"] = [int(m.group(1)), int(m.group(2))]
    paces = {}
    for tb in tables(md):
        hdr = [h.lower() for h in tb["header"]]
        if hdr and hdr[0].startswith("session") and len(hdr) >= 3:
            for row in tb["rows"]:
                name = clean(row[0]).lower()
                key = "easy" if name.startswith("easy") else "long" if name.startswith("long") else "tempo" if name.startswith("tempo") else None
                r1, r2 = (parse_range(row[1]) if len(row) > 1 else None), (parse_range(row[2]) if len(row) > 2 else None)
                if key and r1 and r2:
                    paces[key] = {"p200": r1, "p155": r2}
        elif hdr and hdr[0].startswith("rep"):
            for row in tb["rows"]:
                if clean(row[0]).lower().startswith("easy") and len(row) > 1 and parse_range(row[1]):
                    r = parse_range(row[1])
                    paces["easy2"] = {"p200": r, "p155": parse_range(row[2]) if len(row) > 2 and parse_range(row[2]) else r}
    out["paces"] = paces
    notes = []
    for mm in re.finditer(r"^\*\*([^*\n]{0,60}?\b(?:result|review)\b[^*\n]{0,40}?):?\*\*:?\s*(.+)$", md, re.M | re.I):
        notes.append(f"{clean(mm.group(1)).rstrip(':')} · {clean(mm.group(2))}")
    out["notes"] = notes
    return out


def parse_range(cell):
    m = re.search(r"(\d{1,2}):(\d{2})\s*[–-]\s*(\d{1,2}):(\d{2})", clean(cell))
    if not m:
        return None
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    return sorted([a, b])


# ---------------------------------------------------------------- block plans (newer layout)
# Plans written as "## Block N: name, 19 Dec – 5 Jan" sections, with any of:
#   a Timeline table (Block | Dates | ...), day-by-day tables (Date | Run | Strength),
#   week tables with weekday columns (Week | Tue speed | Thu specific | Sat long),
#   and week tables with a "Mid-week" cell that lists several days (Tue 5 km easy, Wed 6 km easy).
# Everything is read into plan format v2 (races, blocks, per-session paces and minutes).
WALK_PACE_MIN = 7 + 10 / 60     # run-walk average, used only if the plan doesn't give one
REC_PACE_MIN = 7.0              # recovery jogs and walks between reps
REST_RE = r"^(?:rest|off|travel|nothing)\b|^[—–\-]+$"
STRIDES_RE = r"(?:\s*(?:\+|\bwith\b|\band\b)\s*)?(?:\d+\s*x\s*)?(?:\d+\s*(?:min|m|s)\s*)?\b(?:strides|pickups|accelerations)\b"
MEASURE_RE = r"\d\s*(?:km|m|min|h|hours?|s)\b|\d\s*x\s*[\d(]"
OPTIONAL_RE = r"\boptional\b|\bskip if\b|\belse rest\b|\brest instead\b|\bif (?:legs|you|your)\b"
# a first-column cell holding a real date ("Sat 19 Dec", "6–10 Jan", "Week 2 · Nov 16"): a dated schedule row.
# (Weekday names alone, as in a weekly template table, aren't dates: no days can be lost from such a table.)
DATE_FIRST_RE = (rf"^\s*(?:{DAY_RE}\w*\.?\s+)?\d{{1,2}}\s+[A-Z][a-z]{{2}}\b"
                 rf"|^\s*(?:(?:week\s*)?\d+\s*·\s*)?\d{{1,2}}(?:\s+[A-Z][a-z]{{2}})?\s*[–-]\s*\d{{1,2}}\s+[A-Z][a-z]{{2}}"
                 rf"|^\s*(?:week\s*)?\d+\s*·\s*[A-Z][a-z]{{2}}\s+\d{{1,2}}\b")


def norm(text):
    return clean(text).lower().replace("×", "x").replace("−", "-")


def is_break_row(hdr, row, week_col):
    """True when every cell of a week row says there's no training (exams, holidays) and any total is 0 or blank."""
    said = False
    for i, h in enumerate(hdr):
        if i == week_col:
            continue
        t = norm(row[i]) if i < len(row) else ""
        if re.match(r"^(?:total|~?\s*km\b)", h, re.I):
            if t and not re.fullmatch(r"~?\s*0(?:\.0+)?(?:\s*km)?|[—–-]+", t):
                return False
            continue
        if not t or re.fullmatch(r"[—–-]+|rest\.?|off\.?", t):
            continue
        if not re.match(r"no (?:training|running|runs)\b", t) or re.search(MEASURE_RE, t) or \
                re.search(r"\b(?:easy|jog|tempo|intervals?|strides|long|race|then|until|except|optional|only)\b", t):
            return False
        said = True
    return said


def is_block_plan(md):
    tbs = tables(md)
    return bool(re.search(r"^#{1,4}\s*Block\s+\d+\b", md, re.M)) or any(date_table_cols(t) for t in tbs) or \
        any(any(re.search(r"mid-?week", h, re.I) for h in t["header"]) for t in tbs) or \
        (not re.search(r"^#{1,4}\s*Phase\s+\d+\b", md, re.M) and any(readable_schedule(t, date(2000, 1, 1)) for t in tbs))


def readable_schedule(tb, start):
    """A day-by-day or week table whose rows carry their own dates, and which isn't a log of past results."""
    hdr = tb["header"]
    if schedule_cols(tb) or any(re.search(r"result|actual|achieved|avg|average", h, re.I) for h in hdr):
        return False
    days = [h for h in hdr[1:] if column_day(h) or re.search(r"mid-?week", h, re.I)]
    if not (date_table_cols(tb) or (re.match(r"^week\b", hdr[0] if hdr else "", re.I) and len(days) >= 2)):
        return False
    years = YearTracker(start)
    dated = sum(1 for r in tb["rows"] if r and loose_dates(r[0], years))
    return dated >= max(1, (len(tb["rows"]) + 1) // 2)


def date_table_cols(tb):
    """(run column, strength column or None) for a day-by-day table, else None."""
    h = [x.lower() for x in tb["header"]]
    if not h or h[0] not in ("date", "day"):
        return None
    run = next((i for i, x in enumerate(h) if i and re.search(r"\brun\b|session", x)), None)
    if run is None:
        return None
    return run, next((i for i, x in enumerate(h) if i and re.search(r"strength|gym", x)), None)


def dur_min(t):
    """'2 h 30 run-walk' -> 150, '1 h easy' -> 60, '45 min easy' -> 45. None unless the text starts with a time."""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(?:h|hrs?|hours?)\b(?:\s*(\d{1,2})\b(?!\s*(?:km|m\b|x)))?", t)
    if m:
        return round(float(m.group(1)) * 60 + int(m.group(2) or 0))
    m = re.match(r"^(\d+)\s*min\b", t)
    return int(m.group(1)) if m else None


def pace_range(t):
    """'@ 6:15–6:30' -> [375, 390]; '@ 6:00' -> [355, 365]. Only per-km paces (3:00–9:59), never rep times."""
    m = re.search(r"@\s*([3-9]):([0-5]\d)(?:\s*[–-]\s*([3-9]):([0-5]\d))?(?!\s*(?:s\b|/400|/lap))", t)
    if not m:
        return None
    a = int(m.group(1)) * 60 + int(m.group(2))
    return sorted([a, int(m.group(3)) * 60 + int(m.group(4))]) if m.group(3) else [a - 5, a + 5]


def block_kind(text, hint, tempo_hi):
    """Type of the run a cell describes; None for rest; 'note' for text that isn't a run at all."""
    t = norm(text)
    if not t or re.search(REST_RE, t):
        return None
    if re.match(r"race\b(?!\s*(?:pace|rehearsal|fuel|slot|kit|strategy|warm))", t):
        return "race"
    core = re.sub(STRIDES_RE, "", t).strip(" +,;")
    if not re.search(MEASURE_RE, core):
        return "easy" if core != t and not core else "note"     # strides on their own are an easy run
    if hint == "long" or re.match(r"long\b", core) or "run-walk" in core:
        return "long"
    if re.search(r"\d\s*x\s*[\d(]|\b\d{2,4}\s*m\s*@|time trial", core):
        return "intervals"
    if re.search(r"\beasy\b|\bjog\b|\brecovery\b", core):
        return "easy"
    p = pace_range(core)
    if p:
        whole = not re.search(r"\+|\bwith\b", core)           # one pace for the whole run, or a faster section inside it
        return "tempo" if not whole or p[0] <= tempo_hi + 5 else "steady"
    return hint if hint in ("tempo", "intervals") else "easy"


def lead_trim(term):
    """'long run 12 km @ 6:15' -> '12 km @ 6:15' (drop words in front of the first number)."""
    return re.sub(r"^[a-z][a-z \-]*?(?=\d)", "", term.strip())


def interval_km(t):
    """Reps plus the recoveries between them, plus any warm-up or extras written in the cell."""
    parts = split_top(t, ",")
    km = reps = 0
    for term in split_top(parts[0], "+"):
        k = term_km(lead_trim(term)) or 0
        km += k
        m = re.match(r"^\s*(\d+)\s*x", lead_trim(term))
        if m:
            reps += int(m.group(1))
        elif re.match(r"^\s*\d{2,4}\s*m\b", lead_trim(term)):
            reps += 1
    rec = None
    for part in parts[1:]:
        sub = split_top(part, "+")
        m = re.match(r"^(\d+(?:\.\d+)?)\s*(km|m|min|s)\b", sub[0])
        if m and rec is None:
            v, u = float(m.group(1)), m.group(2)
            rec = v if u == "km" else v / 1000 if u == "m" else v / REC_PACE_MIN if u == "min" else v / 60 / REC_PACE_MIN
            sub = sub[1:]
        for extra in sub:
            km += term_km(lead_trim(extra)) or 0
    return km + max(reps - 1, 0) * (rec or 0)


def block_km(text, kind, warm, walk_pace, easy_pace):
    """(km, minutes or None) for one run. Time-based runs get km from the pace they'll be run at."""
    t = norm(text).split(";")[0]
    t = re.sub(r"\(([^()]*)\)", lambda m: m.group(0) if re.search(r"\+|@", m.group(1)) else "", t)
    mins = dur_min(t)
    if mins:
        pace = walk_pace if re.search(r"run-walk|rehearsal|race pace", t) else easy_pace
        return round(mins / pace, 1), mins
    core = re.sub(STRIDES_RE, "", t).strip(" +,;")
    if kind == "easy" and not core:                       # strides only: warm-up jog plus the strides
        return round((term_km(t.strip()) or 0) + warm, 1), None
    if kind == "intervals":
        km = interval_km(t)
        if not re.match(r"^\s*\d+(?:\.\d+)?\s*km\s*\+", t):  # the cell doesn't list its own warm-up
            km += warm
        return (round(km, 1) if km else None), None
    head = split_top(t, ",")[0]
    parts = [term_km(lead_trim(p)) for p in split_top(head, "+")]
    known = [p for p in parts if p is not None]
    return (round(sum(known), 1) if known else None), None


def bold_key(raw):
    for b in re.findall(r"\*\*([^*]+)\*\*", raw or ""):
        b = clean(b)
        if b and not re.match(r"race\b", b, re.I):
            return re.split(r",|:|;|\s+(?:on|with|at|in)\s+", b)[0].strip()
    return None


def section_span(md, secs, pos):
    """Start and end of the level-2 section that contains pos."""
    start, end = 0, len(md)
    for lv, _, s in secs:
        if lv <= 2:
            if s <= pos:
                start = s
            elif s > pos:
                end = s
                break
    return start, end


def parse_range_dates(text, years):
    """'19 Dec – 5 Jan' or '6–10 Jan' -> (from, to) dates, else None."""
    m = re.search(r"(\d{1,2})(?:\s+([A-Z][a-z]{2})[a-z]*)?\s*[–-]\s*(\d{1,2})\s+([A-Z][a-z]{2})", text)
    if not m or m.group(4).lower() not in MONTHS or (m.group(2) and m.group(2).lower() not in MONTHS):
        return None
    a = years.date(MONTHS[(m.group(2) or m.group(4)).lower()], int(m.group(1)))
    b = years.date(MONTHS[m.group(4).lower()], int(m.group(3)))
    return (a, b) if a <= b else None


def race_from_name(name, section):
    """A v2 race from a block name like '800 m' or 'Tuffman 6 Hours' and the goal lines of its section."""
    r = {"name": name}
    sec = clean(section)
    h = re.search(r"(\d+(?:\.\d+)?)\s*-?\s*(?:hours?|hrs?|h)\b", name, re.I)
    if h:
        r.update(kind="timed", hours=float(h.group(1)) if "." in h.group(1) else int(h.group(1)))
        g = re.search(r"Goal:?\s*(\d+(?:\.\d+)?)\s*km", sec)
        if g:
            r["goal_km"] = float(g.group(1)) if "." in g.group(1) else int(g.group(1))
        f = re.search(r"fallback([^.\n;]*?)(\d+(?:\.\d+)?)\s*km", sec, re.I)
        if f:
            v = float(f.group(2))
            r["fallback_km"] = 42.195 if "marathon" in f.group(1).lower() and abs(v - 42.2) < 0.06 else v
        lap = re.search(r"(\d{3})\s*m track", sec)
        if lap:
            r["lap_m"] = int(lap.group(1))
        return r
    km = 21.0975 if re.search(r"half marathon", name, re.I) else 42.195 if re.search(r"marathon", name, re.I) else None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(km|k|m)\b", name, re.I)
    if km is None and m:
        km = float(m.group(1)) * (0.001 if m.group(2).lower() == "m" else 1)
    if km is None:
        return None
    r.update(kind="distance", km=round(km, 4))
    g = re.search(r"Goal:?\s*(\d{1,2}:\d{2}(?::\d{2})?)", sec)
    if g:
        r["goal"] = g.group(1)
    s = re.search(r"stretch:?\s*(\d{1,2}:\d{2}(?::\d{2})?)", sec, re.I)
    if s:
        r["stretch"] = s.group(1)
    return r


def read_block_plan(md):
    secs = sections(md)
    issues = []
    m = re.search(r"\b([A-Z][a-z]{2}) (\d{1,2}), (\d{4})\b", md[:600])
    start = date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))) if m else date.today()
    tbs = tables(md)
    consumed, skipped, dropped_cols, breaks = set(), {}, {}, []

    # paces: a "Session | Pace" table
    paces = {}
    for i, tb in enumerate(tbs):
        h = [x.lower() for x in tb["header"]]
        if len(h) >= 2 and h[0].startswith("session") and h[1].startswith("pace"):
            consumed.add(i)
            for row in tb["rows"]:
                name = clean(row[0]).lower()
                key = "easy" if name.startswith("easy") else "long" if name.startswith("long") else "tempo" if name.startswith("tempo") else None
                r = parse_range(row[1]) if key and len(row) > 1 else None
                if r:
                    paces[key] = r
    tempo_hi = paces.get("tempo", [0, 330])[1]
    easy_pace = sum(paces["easy"]) / 120 if "easy" in paces else EASY_PACE_MIN
    wm = re.search(r"averages? (?:about |around )?(\d{1,2}):(\d{2})\s*/\s*km", md)
    walk_pace = int(wm.group(1)) + int(wm.group(2)) / 60 if wm else WALK_PACE_MIN
    gw = re.search(r"Warm-up before every run:[^.\n]*?(\d+)\s*min (?:easy )?jog", md)
    glob_warm = int(gw.group(1)) / easy_pace if gw else 0.0

    # blocks: the Timeline table, then each "Block N" heading
    blocks = {}
    for i, tb in enumerate(tbs):
        h = [x.lower() for x in tb["header"]]
        dcol = next((j for j, x in enumerate(h) if x.startswith("date")), None)
        if h and h[0].startswith("block") and dcol is not None:
            consumed.add(i)
            years = YearTracker(start)
            for row in tb["rows"]:
                bm = re.match(r"^\s*(\d+)\s*[·:.\-–]?\s*(.*)$", clean(row[0]))
                rng = parse_range_dates(clean(row[dcol]), years) if dcol < len(row) else None
                if bm and rng:
                    blocks[int(bm.group(1))] = {"n": int(bm.group(1)), "label": bm.group(2).strip(), "from": rng[0], "to": rng[1], "src": "timeline"}
    years = YearTracker(start)
    for lv, text, pos in secs:
        bm = re.match(r"^Block\s+(\d+)\s*[:·\-–]?\s*(.*?)(?:,\s*(\d{1,2}\s+[A-Z][a-z]{2}[a-z]*\s*[–-]\s*\d{1,2}\s+[A-Z][a-z]{2}[a-z]*))?\s*$", clean(text))
        if lv != 2 or not bm:
            continue
        n = int(bm.group(1))
        b = blocks.setdefault(n, {"n": n, "label": bm.group(2).strip(), "src": "heading"})
        b["heading"], b["title"] = text, bm.group(2).strip()
        b["span"] = section_span(md, secs, pos)
        rng = parse_range_dates(bm.group(3), years) if bm.group(3) else None
        if rng and "from" in b and (rng[0], rng[1]) != (b["from"], b["to"]):
            issues.append(("attn", f"Block {n}: the Timeline says {b['from']:%d %b}–{b['to']:%d %b}, its heading says "
                                   f"{rng[0]:%d %b}–{rng[1]:%d %b}. The Timeline dates are used."))
        elif rng:
            b["from"], b["to"] = rng
    if not any("span" in b for b in blocks.values()):      # no "Block N" headings: each section with a dated schedule is a block
        blocks = {}
        for tb in tbs:
            if not readable_schedule(tb, start):
                continue
            span = section_span(md, secs, tb["pos"])
            if any(b["span"] == span for b in blocks.values()):
                continue
            text = heading_at(secs, tb["pos"])
            title = re.sub(r"[\s,:·(–-]*(?:\d{1,2}\s+)?" + MONTH_WORD + r".*$", "", clean(text)).strip() or clean(text) or "Training plan"
            blocks[len(blocks) + 1] = {"n": len(blocks) + 1, "label": title, "title": title, "heading": text, "span": span, "src": "table"}

    weeks, sessions, gym_days = [], [], {}
    years = YearTracker(start)

    def block_of(pos):
        return next((b for b in blocks.values() if "span" in b and b["span"][0] <= pos < b["span"][1]), None)

    def warm_for(b):
        sec = md[b["span"][0]:b["span"][1]]
        m = re.search(r"Before every (?:speed|interval|track)[^:\n]*:\s*(\d+)\s*min jog", sec, re.I)
        return int(m.group(1)) / easy_pace + 0.5 if m else glob_warm

    def make(b, wk, d, raw, hint, recovery, src, name, alt_day=None):
        text = clean(raw)
        kind = block_kind(text, hint, tempo_hi)
        if kind is None:
            return None
        if kind == "note":
            issues.append(("attn", f"{name}: '{text}' reads like a note, not a run, so no run was added for it. Check this week against the plan."))
            return None
        if recovery and kind not in ("race", "long"):
            kind = "easy"
        s = {"d": d.isoformat(), "ph": b["n"], "wk": wk, "type": kind, "day": DAYS[d.weekday()], "_bold": [], "_src": src, "_raw": text}
        t = norm(text)
        if kind == "race":
            s["_race_block"] = b["n"]
            s["title"] = text
        else:
            km, mins = block_km(text, kind, warm_for(b), walk_pace, easy_pace)
            if km is None:
                issues.append(("warn", f"{name}: couldn't work out the distance of '{text}'. Set to 0 km; fix it in Edit plan."))
                km = 0
            s["km"] = km
            if mins:
                s["min"] = mins
            title = re.sub(r"^\d+(?:\.\d+)?\s*km(?: easy)?(?=$|\s*\+)", "Easy run" if kind == "easy" else "Long run", text, flags=re.I) \
                if kind in ("easy", "long") else text
            s["title"] = title + (" (recovery week)" if recovery and title in ("Easy run", "Long run") else "")
            if kind in ("easy", "long", "steady", "tempo"):
                p = [round(walk_pace * 60) - 10, round(walk_pace * 60) + 10] if re.search(r"run-walk|rehearsal|race pace", t) else pace_range(t)
                if p:
                    s["pace"] = p
        if re.search(OPTIONAL_RE, t):
            s["optional"] = True
        key = bold_key(raw)
        if key and kind != "race":
            s["key"] = key
        if alt_day:
            s["_alt_day"] = alt_day
        return s

    for ti, tb in enumerate(tbs):
        b = block_of(tb["pos"])
        if b is None:
            continue
        hdr = tb["header"]
        cols = date_table_cols(tb)
        if cols:                                            # day-by-day table
            consumed.add(ti)
            run_col, gym_col = cols
            by_week = {}
            for r_i, row in enumerate(tb["rows"]):
                c0 = clean(row[0])
                dm = re.match(rf"^({DAY_RE})?\w*\.?\s*(\d{{1,2}})\s+([A-Z][a-z]{{2}})", c0)
                ld = None if dm and dm.group(3).lower() in MONTHS and not re.search(r"\b20\d\d\b", c0) else loose_dates(c0, years)
                if ld and ld[0] == ld[1]:
                    wd = weekdays_in(c0)
                    dm = re.match(r"(\w{3})? ?(\d+) (\w{3})", f"{wd[0] if wd else ''} {ld[0].day} {ld[0]:%b}".strip())
                if not dm or dm.group(3).lower() not in MONTHS:
                    issues.append(("error", f"Block {b['n']}: couldn't read the date '{c0}' (row {r_i + 1}). That row was skipped."))
                    skipped.setdefault(ti, []).append(r_i)
                    continue
                d = years.date(MONTHS[dm.group(3).lower()], int(dm.group(2)))
                if dm.group(1) and DAYS[d.weekday()] != dm.group(1):
                    issues.append(("attn", f"Block {b['n']}: the plan says '{c0}', but {d:%d %b %Y} is a {d:%A}. The date is used."))
                wk = 1 + (monday(d) - monday(b.get("from", d))).days // 7
                w = by_week.setdefault(monday(d), {"phase": b["n"], "wk": wk, "start": monday(d), "heading": b["heading"],
                                                   "cells": [], "sessions": [], "total": None, "days": [], "v2": True})
                w["days"].append((DAYS[d.weekday()], d))
                text = clean(row[run_col]) if run_col < len(row) else ""
                w["cells"].append((f"{DAYS[d.weekday()]} {d.day} {d:%b}", text))
                name = f"Block {b['n']} week {wk} ({c0})"
                s = make(b, wk, d, row[run_col] if run_col < len(row) else "", None, False, "table", name)
                if s:
                    w["sessions"].append(s)
                if gym_col is not None and gym_col < len(row):
                    g = clean(row[gym_col])
                    if g and not re.fullmatch(r"[—–\-]+|none|rest", g, re.I):
                        gym_days[d] = g
            for ws, w in sorted(by_week.items()):
                first, last = w["days"][0][1], w["days"][-1][1]
                w["label"] = f"{first:%d %b}–{last:%d %b}" if first != last else f"{first:%d %b}"
                w["name"] = f"Block {b['n']} week {w['wk']} ({w['label']})"
                w["partial"] = len(w["days"]) < 7
                weeks.append(w)
                sessions += w["sessions"]
            continue

        week_col = next((i for i, h in enumerate(hdr) if re.match(r"^week\b", h, re.I)), None)
        mid_col = next((i for i, h in enumerate(hdr) if re.search(r"mid-?week", h, re.I)), None)
        day_cols = [(i, column_day(h), column_hint(h)) for i, h in enumerate(hdr) if column_day(h) and i not in (week_col, mid_col)]
        if week_col is None or (mid_col is None and len(day_cols) < 2):
            continue
        consumed.add(ti)
        total_col = next((i for i, h in enumerate(hdr) if re.match(r"^(?:total|~?\s*km\b)", h, re.I)), None)
        dropped_cols[ti] = [i for i, h in enumerate(hdr) if i not in (week_col, mid_col, total_col) and not column_day(h)
                            and not re.search(SKIP_COL_RE + "|" + FUEL_COL_RE + r"|note|comment", h, re.I)]
        sec = md[b["span"][0]:b["span"][1]]
        layout = []                                          # (day, km easy) from "Weekly layout: Mon Legs A + 5 km easy · ..."
        for lm in re.finditer(r"Weekly layout:([^\n]+)", sec):
            for item in re.split(r"\s*·\s*", clean(lm.group(1))):
                im = re.match(rf"^({DAY_RE})\w*\s+(.*)$", item)
                km = re.search(r"(\d+(?:\.\d+)?)\s*km easy|easy (\d+(?:\.\d+)?)\s*km", im.group(2)) if im else None
                if km:
                    layout.append((im.group(1), float(km.group(1) or km.group(2))))
        for r_i, row in enumerate(tb["rows"]):
            label = clean(row[week_col]) if week_col < len(row) else ""
            lm = re.match(r"^\s*(?:week\s*)?(\d+)\s*·\s*(.*)$", label, re.I)
            wk = int(lm.group(1)) if lm else r_i + 1
            rng = parse_range_dates(lm.group(2) if lm else label, years) or loose_dates(label, years)
            if rng and rng[0] == rng[1]:                     # "Week 2 · Nov 16", "w/c 16 Nov": the week starting then
                rng = (rng[0], rng[0] + timedelta(days=6))
            if not rng:
                issues.append(("error", f"Block {b['n']}: couldn't read the dates in the week label '{label}' (row {r_i + 1}). That row was skipped."))
                skipped.setdefault(ti, []).append(r_i)
                continue
            w_from, w_to = rng
            recovery = "recovery" in label.lower()
            name = f"Block {b['n']} week {wk} ({label})"
            ws = monday(w_from)
            in_week = {DAYS[(w_from + timedelta(days=k)).weekday()]: w_from + timedelta(days=k) for k in range((w_to - w_from).days + 1)}
            w = {"phase": b["n"], "wk": wk, "label": label, "name": name, "start": ws, "heading": b["heading"], "v2": True,
                 "cells": [(h, clean(c)) for h, c in zip(hdr, row) if not re.match(r"^(week|total|~?\s*km\b)", h, re.I)],
                 "sessions": [], "total": None, "days": sorted(((dn, dd) for dn, dd in in_week.items()), key=lambda x: x[1]),
                 "partial": (w_to - w_from).days < 6}
            if (w_to - w_from).days > 6 and is_break_row(hdr, row, week_col):
                issues.append(("warn", f"{name}: a break of {(w_to - w_from).days + 1} days with no training, so nothing was added for it."))
                breaks.append((w_from, w_to))
                continue
            if (w_to - w_from).days > 6:
                issues.append(("error", f"{name}: the week label covers more than 7 days. That row was skipped."))
                skipped.setdefault(ti, []).append(r_i)
                continue
            items = []                                       # (day, raw text, column hint)
            if mid_col is not None and mid_col < len(row):
                for part in re.split(rf",\s*(?=(?:\*\*)?{DAY_RE}\w*\b)", row[mid_col]):
                    pm = re.match(rf"^\s*(?:\*\*)?({DAY_RE})\w*(?:\s*[–-]\s*({DAY_RE})\w*)?\s+(.*)$", part, re.S)
                    if not pm:
                        if clean(part) and not re.search(REST_RE, norm(part)):
                            issues.append(("attn", f"{name}: couldn't tell which day '{clean(part)}' is on, so it was skipped."))
                        continue
                    if pm.group(2):                          # "Thu–Fri rest/travel"
                        if block_kind(pm.group(3), None, tempo_hi) is not None:
                            issues.append(("attn", f"{name}: '{clean(part)}' covers several days, so it was skipped."))
                        continue
                    items.append((pm.group(1), ("**" if part.lstrip().startswith("**") else "") + pm.group(3), None))
            for col, day, hint in day_cols:
                if col < len(row):
                    items.append((day, row[col], hint))
            for day, raw, hint in items:
                text = clean(raw)
                d = in_week.get(day)
                alt = None
                if block_kind(text, hint, tempo_hi) == "race":
                    rd = parse_day_month(text, start.year)
                    nd = re.search(rf"\b({DAY_RE})\w*\.?\s+(\d{{1,2}})\b(?!\s*(?:km|m\b|min|x|:))", text)
                    if rd:
                        d = years.date(*rd)
                    elif nd:
                        hit = [x for x in in_week.values() if x.day == int(nd.group(2))]
                        if not hit:
                            d = None                         # the day number isn't in this week: don't guess
                        else:
                            d = hit[0]
                            if DAYS[d.weekday()] != nd.group(1):
                                alt = nd.group(1)
                                issues.append(("attn", f"{name}: the race cell says '{nd.group(1)} {nd.group(2)}', but {d:%d %b %Y} is a {d:%A}. "
                                                       f"The race is set to {d:%a %d %b}; change it in Edit plan if it's the {nd.group(1)}."))
                    if d is None or not (w_from <= d <= w_to):
                        issues.append(("attn", f"{name}: couldn't place the race '{text}' inside this week. It was skipped; add it in Edit plan."))
                        continue
                if d is None:                                # the column's day isn't inside this week's dates
                    k = block_kind(text, hint, tempo_hi)
                    if k == "note":
                        issues.append(("attn", f"{name}: '{text}' reads like a note, not a run, so no run was added for it. Check this week against the plan."))
                    elif k is not None:
                        issues.append(("attn", f"{name}: '{text}' is on {day}, which isn't inside {label}. It was skipped."))
                    continue
                s = make(b, wk, d, raw, hint, recovery, "table", name, alt)
                if s:
                    w["sessions"].append(s)
            if not recovery:
                for day, km in layout:
                    d = in_week.get(day)
                    if d and not any(s["day"] == day for s in w["sessions"]):
                        w["sessions"].append({"d": d.isoformat(), "ph": b["n"], "wk": wk, "type": "easy", "title": "Easy run", "day": day,
                                              "km": km, "_bold": [], "_src": "layout", "_raw": f"Weekly layout: {day} {km:g} km easy"})
            if total_col is not None and total_col < len(row):
                tm = re.search(r"(\d+(?:\.\d+)?)", clean(row[total_col]))
                w["total"] = float(tm.group(1)) if tm else None
            w["sessions"].sort(key=lambda s: s["d"])
            weeks.append(w)
            sessions += w["sessions"]

    # races: one per block with a race session, named after the block
    races = []
    for s in sessions:
        if s["type"] != "race":
            continue
        b = blocks[s["_race_block"]]
        r = race_from_name(b.get("title") or b.get("label", ""), md[b["span"][0]:b["span"][1]])
        if r is None:                 # no race card without a distance or length; the session stays, flagged
            issues.append(("attn", f"{s['d']}: couldn't tell the distance or length of the race in {b.get('heading', 'Block %d' % b['n'])}, "
                                   "so it isn't in the races list. Add it under Races in Edit plan."))
            s["title"] = s["key"] = (b.get("title") or f"Block {b['n']}") + ("" if re.search(r"race", b.get("title") or "", re.I) else " race")
            s["km"] = 0
            continue
        r["date"] = s["d"]
        races.append(r)
        s["title"] = r["name"] + (" race" if r["kind"] == "distance" and not re.search(r"race|marathon", r["name"], re.I) else "")
        s["key"] = s["title"]
        if r["kind"] == "timed":
            s["km"] = r.get("goal_km") or 0
            s["min"] = round(r["hours"] * 60)
        else:
            s["km"] = round(r["km"] + warm_for(b), 1)
    for b in blocks.values():
        if "from" not in b:
            ds = [s["d"] for s in sessions if s["ph"] == b["n"]]
            if ds:
                b["from"], b["to"] = date.fromisoformat(min(ds)), date.fromisoformat(max(ds))
    return {"start": start, "weeks": weeks, "sessions": sessions, "issues": issues, "v2": True, "blocks": blocks,
            "races": races, "paces": paces, "gym_days": gym_days, "consumed": consumed, "walk_pace": walk_pace,
            "skipped": skipped, "dropped_cols": dropped_cols, "breaks": breaks, "glob_warm": glob_warm}


# ---------------------------------------------------------------- the standard schedule table (any plan, no guessing)
# A plan can end with one table, | Date | Type | Run | Km | Min | Gym |, one row per day. When it's there, sessions
# come only from it, so the rest of the plan can be laid out in any way. Optional extra columns: Pace, Key, Optional.
SCHEDULE_TYPES = {"easy": "easy", "recovery": "easy", "long": "long", "steady": "steady", "tempo": "tempo", "threshold": "tempo",
                  "intervals": "intervals", "interval": "intervals", "speed": "intervals", "race": "race"}
SESSION_WORD = {"easy": "Easy run", "long": "Long run", "steady": "Steady run", "tempo": "Tempo", "intervals": "Speed session", "race": "Race"}
BLANK_RE = r"\s*(?:[—–-]+|none|n/a)?\s*"
MONTH_WORD = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)(?:uary|ruary|ch|il|e|y|ust|t|tember|ober|ember)?(?![a-z])\.?"
WEEKDAY_RE = r"\b(mon|tue|wed|thu|fri|sat|sun)(?:day|s|sday|nesday|r|rs|rsday|urday)?\b"


def weekdays_in(text):
    return [m.title() for m in re.findall(WEEKDAY_RE, text or "", re.I)]


def loose_dates(text, years, anywhere=False):
    """(first, last) dates named at the start of the text (or anywhere in it), in any common way of writing them:
    '2027-01-06', '6–12 Jan', 'Jan 6 – 12', '28 Dec – 3 Jan', 'Mon 6 January 2027', 'Week 2 · Nov 16'. None if there are none."""
    t = clean(text)
    if not anywhere:
        t = re.sub(r"^(?:w/c|w/b|week (?:of|beginning|commencing|starting))\b\s*", "", t, flags=re.I)
        t = re.sub(r"^(?:week|wk|day)\s*(?:\d+(?!\d|\s*[–-]\s*\d|\s+" + MONTH_WORD + r"))?[\s·:.,()–-]*|^\d+\s*·\s*", "", t, flags=re.I)
        t = re.sub(r"^" + WEEKDAY_RE + r"[\s,.]*", "", t, flags=re.I)
    find = re.search if anywhere else re.match
    sep = r"\s*(?:–|—|-|to|until)\s*(?:" + WEEKDAY_RE.replace("(mon", "(?:mon") + r"[\s,]*)?"
    try:
        m = find(r"(\d{4})-(\d{2})-(\d{2})(?:" + sep + r"(\d{4})-(\d{2})-(\d{2}))?", t)
        if m:
            a = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            b = date(int(m.group(4)), int(m.group(5)), int(m.group(6))) if m.group(4) else a
            years.last = max(years.last, b)
            return (a, b) if a <= b else None

        def make_date(mon, day, year):
            mo = MONTHS[mon[:3].lower()]
            if year:
                d = date(int(year), mo, int(day))
                years.last = max(years.last, d)
                return d
            return years.date(mo, int(day))
        num, yr = r"(\d{1,2})(?:st|nd|rd|th)?(?![\d:.])", r"(?:,?\s+(20\d\d))?"
        m = find(num + r"(?:\s+" + MONTH_WORD + yr + r")?" + sep + num + r"\s+" + MONTH_WORD + yr, t)
        if m:
            d1, m1, y1, d2, m2, y2 = m.groups()
            a, b = make_date(m1 or m2, d1, y1), make_date(m2, d2, y2)
            return (a, b) if a <= b else None
        m = find(MONTH_WORD + r"\s+" + num + sep + r"(?:" + MONTH_WORD + r"\s+)?" + num + r"(?!\s*(?:km|k\b|m\b|min|x))" + yr, t)
        if m:
            m1, d1, m2, d2, y2 = m.groups()
            a, b = make_date(m1, d1, None if m2 else y2), make_date(m2 or m1, d2, y2)
            return (a, b) if a <= b else None
        m = find(num + r"\s+" + MONTH_WORD + yr, t)
        if m:
            d = make_date(m.group(2), m.group(1), m.group(3))
            return d, d
        m = find(MONTH_WORD + r"\s+" + num + yr, t)
        if m:
            d = make_date(m.group(1), m.group(2), m.group(3))
            return d, d
    except ValueError:       # 31 Feb and the like
        return None
    return None


def schedule_cols(tb):
    """{'date': i, 'type': i, 'run': i, ...} for a standard schedule table, else None."""
    h = [re.sub(r"[^a-z]", "", x.lower()) for x in tb["header"]]
    if not {"date", "type", "run"} <= set(h):
        return None
    return {x: i for i, x in enumerate(h) if x in ("date", "type", "run", "km", "min", "gym", "pace", "key", "optional")}


def session_from(text, kind, ctx):
    """(km, minutes, pace range, notes) worked out by code from a run's own words."""
    t = norm(text)
    t = re.sub(r"(\d+(?:\.\d+)?)\s*(?:miles?|mi)\b", lambda m: f"{float(m.group(1)) * 1.609344:.1f} km", t)
    km, mins = block_km(t, kind, ctx["warm"], ctx["walk"], ctx["easy"])
    if km is None:                                           # "fartlek, 40 min with ...", "long, 14 km ...": start at the first number
        km, mins = block_km(re.sub(r"^\D+(?=\d)", "", t), kind, ctx["warm"], ctx["walk"], ctx["easy"])
    pace = None
    if kind in ("easy", "long", "steady", "tempo"):
        w = round(ctx["walk"] * 60)
        pace = [w - 10, w + 10] if re.search(r"run-walk|rehearsal|race pace", t) else pace_range(t)
    return km, mins, pace


def reader_context(read):
    p = (read or {}).get("paces", {})
    return {"easy": sum(p["easy"]) / 120 if "easy" in p else EASY_PACE_MIN, "walk": (read or {}).get("walk_pace") or WALK_PACE_MIN,
            "warm": (read or {}).get("glob_warm") or 0.0, "tempo_hi": p.get("tempo", [0, 330])[1]}


def race_from_text(text, block=None, md=""):
    """Race details from the race's own words ('800 m, goal 2:15, stretch 2:12'), else from its block's heading."""
    t = clean(text)
    t = re.sub(r"^(?:race\b)?[\s:,!·–-]*", "", t, flags=re.I)
    name = re.split(r"\s*[,;:(!]|\s+[–—-]\s+|\s+goal\b|\s+on\s+(?=\w+ \d|" + WEEKDAY_RE.replace("(mon", "(?:mon") + ")", t, flags=re.I)[0].strip()
    name = re.sub(r"\s+race$", "", name, flags=re.I)
    r = race_from_name(name, re.sub(r"\bgoal\b:?", "Goal", t, flags=re.I)) if name else None
    if block and block.get("title") and "span" in block:
        b = race_from_name(block["title"], md[block["span"][0]:block["span"][1]])
        if r is None:
            r = b
        elif b and all(b.get(k) == r.get(k) for k in ("name", "kind")):      # the same race: its section fills in what the row leaves out
            r = {**b, **r}
    return r


def cell_number(text):
    """'12', '~12.5', '12 km' -> number; blank -> None; anything else -> ValueError."""
    t = clean(text)
    if re.fullmatch(BLANK_RE, t, re.I):
        return None
    m = re.fullmatch(r"[~≈]?\s*(\d+(?:\.\d+)?)\s*(?:km|mins?|minutes)?", t, re.I)
    if not m:
        raise ValueError(t)
    return float(m.group(1))


def exact_gym_blocks(gym_days, first, last):
    """Gym days -> gym blocks, one per run of identical weeks, so a skipped day is never shown."""
    weeks = {}
    for d, g in gym_days.items():
        weeks.setdefault(monday(d), {})[DAYS[d.weekday()]] = g
    out = []
    for ws in sorted(weeks):
        a, b = max(ws, first), min(ws + timedelta(days=6), last)
        days = {dn: weeks[ws][dn] for dn in DAYS if dn in weeks[ws]}
        if out and out[-1]["days"] == days and date.fromisoformat(out[-1]["to"]) == a - timedelta(days=1):
            out[-1]["to"] = b.isoformat()
        else:
            out.append({"from": a.isoformat(), "to": b.isoformat(), "days": days})
    return out


def date_list(ds):
    ds = sorted(ds)
    return ", ".join(f"{d.day} {d:%b}" for d in ds[:12]) + (f" and {len(ds) - 12} more" if len(ds) > 12 else "")


def blank_out(md, tbs):
    """The plan with these tables blanked, keeping every other character where it was."""
    lines, pos, out = md.split("\n"), 0, []
    starts = {tb["pos"]: len(tb["rows"]) + 2 for tb in tbs}
    left = 0
    for ln in lines:
        left = starts.get(pos, left)
        out.append(" " * len(ln) if left > 0 else ln)
        left -= 1
        pos += len(ln) + 1
    return "\n".join(out)


def read_schedule(md):
    """Read the standard schedule table(s). None if the plan has none."""
    tbs = [(tb, schedule_cols(tb)) for tb in tables(md)]
    tbs = [(tb, c) for tb, c in tbs if c]
    if not tbs:
        return None
    rest = blank_out(md, [tb for tb, _ in tbs])
    try:                                                   # blocks, paces and race details still come from the plan's text
        base = read_block_plan(rest)
    except Exception:
        base = {"start": date.today(), "blocks": {}, "paces": {}, "sessions": [], "races": [], "walk_pace": WALK_PACE_MIN}
    ctx = reader_context(base)
    ctx["warm"] = 0.0
    issues, unread, sessions, races, gym_days, seen = [], [], [], [], {}, []
    has_gym = any("gym" in c for _, c in tbs)
    years = YearTracker(base["start"])
    blocks = {n: dict(b) for n, b in base["blocks"].items() if "from" in b}

    for tb, c in tbs:
        for r_i, row in enumerate(tb["rows"]):
            get = lambda k: clean(row[c[k]]) if k in c and c[k] < len(row) else ""
            c0 = get("date")
            line = " | ".join(clean(x) for x in row)[:160]

            def bad(why):
                unread.append({"where": f"Schedule table, row {r_i + 1}", "what": line, "why": why})
            if not any(clean(x) for x in row):
                continue
            rng = loose_dates(c0, years)
            if rng is None or rng[0] != rng[1]:
                bad(f"'{c0}' isn't one date (use 2027-01-12)")
                continue
            d = rng[0]
            wd = weekdays_in(c0)
            if wd and wd[0] != DAYS[d.weekday()]:
                issues.append(("attn", f"{d:%d %b %Y}: the schedule table calls it a {wd[0]}, but it's a {d:%A}. The date is used."))
            seen.append(d)
            gym = get("gym")
            if gym and not re.fullmatch(BLANK_RE + r"|rest|off|no", gym, re.I):
                gym_days[d] = gym
            typ, text = get("type").lower(), get("run")
            no_run = re.fullmatch(BLANK_RE, text, re.I) or re.search(REST_RE, norm(text))
            if typ in ("rest", "off", "gym", "travel") or re.fullmatch(BLANK_RE, typ):
                if not no_run and re.search(MEASURE_RE, norm(text)):
                    bad(f"the Type is '{typ or 'blank'}' but the Run column describes a run")
                continue
            kind = SCHEDULE_TYPES.get(re.sub(r"\s*(?:run|session)$", "", typ))
            if kind is None:
                bad(f"'{typ}' isn't a run type (easy, long, steady, tempo, intervals, race or rest)")
                continue
            try:
                km, mins = cell_number(get("km")), cell_number(get("min"))
            except ValueError as e:
                bad(f"'{e}' isn't a plain number")
                continue
            title = SESSION_WORD[kind] if no_run else text
            est, est_min, pace = session_from(title, kind, ctx)
            name = f"{d:%a} {d.day} {d:%b}"
            if mins is None and km is None:
                km, mins = est, est_min
                if km is None:
                    issues.append(("attn", f"{name}: no distance or time is given for '{title}'. Set to 0 km; fix it in Edit plan."))
                    km = 0
                else:
                    issues.append(("warn", f"{name}: Km and Min are blank, so the distance ({km:g} km) was worked out from '{title}'."))
            elif km is None:
                km = round(mins / (ctx["walk"] if re.search(r"run-walk|rehearsal|race pace", norm(title)) else ctx["easy"]), 1)
            elif est and not est_min and kind in ("easy", "long", "steady") and re.match(r"^\D*\d+(?:\.\d+)?\s*km\b", norm(title)) and abs(est - km) > 1:
                issues.append(("attn", f"{name}: the Run column says '{title}' but the Km column says {km:g}. The Km column is used."))
            s = {"d": d.isoformat(), "type": kind, "title": title, "km": km, "day": DAYS[d.weekday()], "_src": "table", "_bold": []}
            if mins:
                s["min"] = round(mins)
            pace = parse_range(get("pace")) or pace
            if pace and kind in ("easy", "long", "steady", "tempo"):
                s["pace"] = pace
            if re.fullmatch(r"yes|y|x|✓|optional", get("optional"), re.I) or re.search(OPTIONAL_RE, norm(text)):
                s["optional"] = True
            key = get("key") if not re.fullmatch(BLANK_RE, get("key"), re.I) else bold_key(row[c["run"]] if c["run"] < len(row) else "")
            if key and kind != "race":
                s["key"] = key
            if kind == "race":
                b = next((b for b in blocks.values() if b["from"] <= d <= b["to"]), None)
                r = race_from_text(text, b, md)
                if r is None:
                    issues.append(("attn", f"{name}: couldn't tell the distance or length of the race '{title}', so it isn't in the races list. "
                                           "Add it under Races in Edit plan."))
                    s["key"] = title
                else:
                    r["date"] = d.isoformat()
                    races.append(r)
                    s["title"] = s["key"] = r["name"] + (" race" if r["kind"] == "distance" and not re.search(r"race|marathon", r["name"], re.I) else "")
                    if r["kind"] == "timed":
                        s["min"] = round(r["hours"] * 60)
                        s["km"] = r.get("goal_km") or km
                    elif not km:
                        s["km"] = round(r["km"], 1)
            sessions.append(s)

    if not sessions:
        return {"start": base["start"], "weeks": [], "sessions": [], "issues": issues, "unread": unread, "v2": True, "source": "schedule",
                "blocks": blocks, "races": [], "paces": base["paces"], "gym_days": {}, "walk_pace": ctx["walk"], "consumed": set()}
    first, last = min(seen), max(seen)

    # blocks: the plan's own, trimmed to the table's dates; one plain block if it has none
    blocks = {n: b for n, b in blocks.items() if b["to"] >= first and b["from"] <= last}
    for b in blocks.values():
        b["from"], b["to"] = max(b["from"], first), min(b["to"], last)
    if not blocks:
        blocks = {1: {"n": 1, "label": "Training plan", "from": first, "to": last}}
    order = sorted(blocks.values(), key=lambda b: b["from"])
    order[0]["from"], order[-1]["to"] = first, last
    weeks = {}
    for s in sorted(sessions, key=lambda s: s["d"]):
        d = date.fromisoformat(s["d"])
        s["ph"] = next((b["n"] for b in order if b["from"] <= d <= b["to"]), order[0]["n"])
        ws = monday(d)
        s["wk"] = (ws - monday(first)).days // 7 + 1
        w = weeks.setdefault(ws, {"phase": s["ph"], "wk": s["wk"], "label": f"{ws.day} {ws:%b}", "name": f"Week of {ws.day} {ws:%b}", "start": ws,
                                  "sessions": [], "total": None, "partial": ws < first or ws + timedelta(days=6) > last})
        w["sessions"].append(s)

    # does the rest of the plan agree with the table?
    have = {}
    for s in sessions:
        have.setdefault(s["d"], []).append(s)
    other = {}
    for s in base["sessions"]:
        other.setdefault(s["d"], []).append(s)
    missing = [date.fromisoformat(x) for x in other if x not in have]
    if missing:
        unread.append({"where": "Schedule table", "what": f"No run in the schedule table on: {date_list(missing)}",
                       "why": "the plan's other tables have a run on these days"})
    differ = [date.fromisoformat(x) for x in other if x in have and
              abs(sum(s["km"] or 0 for s in other[x]) - sum(s["km"] or 0 for s in have[x])) > 3]
    if differ:
        issues.append(("attn", f"The schedule table's distances differ by more than 3 km from the plan's other tables on: {date_list(differ)}. "
                               "The schedule table is used."))
    for a, b in zip(sorted(seen), sorted(seen)[1:]):
        if (b - a).days > 10:
            issues.append(("attn", f"The schedule table has no rows between {a.day} {a:%b} and {b.day} {b:%b} {b.year}. Check that nothing is missing."))
    return {"start": base["start"] if base["start"] <= first else first, "weeks": [weeks[k] for k in sorted(weeks)], "sessions": sessions, "issues": issues,
            "unread": unread, "v2": True, "source": "schedule", "blocks": blocks, "races": races, "paces": base["paces"], "gym_days": {},
            "gym_exact": exact_gym_blocks(gym_days, first, last) if has_gym else None, "consumed": set(), "walk_pace": ctx["walk"], "first": first}


# ---------------------------------------------------------------- second reader (local AI)
def ollama_up():
    try:
        with urllib.request.urlopen(OLLAMA + "/api/version", timeout=5) as r:
            return bool(r.read())
    except Exception:
        return False


NVIDIA = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
# Tried in order when the chosen model is down, retired or unknown. Each is probed with one quick request first.
# (Checked against NVIDIA's model list on 19 Dec 2026.)
NVIDIA_FALLBACKS = ["nvidia/nemotron-3.5-super-vl-120b-a12b", "qwen/qwen4-35b-a3b", "nvidia/nemotron-3.5-lightning-30b-a3b"]


class ModelUnavailable(Exception):
    """NVIDIA says this model can't be used right now (degraded, retired or unknown)."""
PRIVACY_NAME = None   # the runner's name, taken from the plan title and swapped out before anything is sent to NVIDIA


def nvidia_key():
    """NVIDIA_API_KEY from the environment or .env.local. Never printed."""
    k = os.environ.get("NVIDIA_API_KEY", "").strip()
    if k:
        return k
    env = ROOT / ".env.local"
    if env.exists():
        for ln in env.read_text(encoding="utf-8").splitlines():
            if ln.strip().startswith("NVIDIA_API_KEY="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def ask_nvidia(model, prompt, schema, timeout=180, attempts=5):
    if PRIVACY_NAME:
        prompt = re.sub(rf"\b{re.escape(PRIVACY_NAME)}\b('s)?", "the runner", prompt, flags=re.I)
    body = {"model": model, "temperature": 0, "max_tokens": 8192,   # thinking models use much of this before they answer
            "messages": [{"role": "system", "content": "Answer with JSON only, matching this JSON schema:\n" + json.dumps(schema)},
                         {"role": "user", "content": prompt}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}}
    req = urllib.request.Request(NVIDIA, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "Authorization": "Bearer " + nvidia_key()})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                choice = json.loads(r.read())["choices"][0]
            if choice.get("finish_reason") == "length":   # cut off mid-answer: don't half-read it
                raise ValueError(f"{model} ran out of room before finishing its answer")
            text = choice["message"]["content"] or ""
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SystemExit("\n\n  NVIDIA refused the key (HTTP %d). Check NVIDIA_API_KEY in .env.local, or run with --local." % e.code)
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if e.code in (404, 410) or (e.code == 400 and re.search(r"DEGRADED|not found|unavailable|deprecated|cannot be invoked", detail, re.I)):
                raise ModelUnavailable(f"{model}: HTTP {e.code} {detail}".strip())
            if e.code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):   # slow queue or dropped connection: try again
            if attempt < attempts - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"\{.*\}", text, re.S)
    return json.loads(m.group(0) if m else text)


def pick_nvidia_model(first):
    """The first model in [first, fallbacks...] that answers a tiny request. None if none do."""
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    for m in [first] + [x for x in NVIDIA_FALLBACKS if x != first]:
        try:
            ask_nvidia(m, 'Reply with {"ok": true}.', schema, timeout=60, attempts=1)
            return m
        except SystemExit:
            raise
        except Exception as e:
            print(f"  NVIDIA model {m} isn't usable right now ({str(e)[:120]}). Trying the next one.")
    return None


def ask_ai(model, prompt, schema, num_ctx=8192, timeout=1800, think=True):
    if model.startswith("nvidia:"):
        return ask_nvidia(model[len("nvidia:"):], prompt, schema)
    body = {"model": model, "prompt": prompt, "format": schema, "stream": False, "think": think,
            "options": {"temperature": 0, "num_ctx": num_ctx}}
    req = urllib.request.Request(OLLAMA + "/api/generate", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(json.loads(r.read())["response"])


def week_schema(days, types=("easy", "long", "tempo", "intervals", "race")):
    return {"type": "object", "properties": {"sessions": {"type": "array", "items": {"type": "object", "properties": {
        "day": {"type": "string", "enum": days},
        "type": {"type": "string", "enum": list(types)},
        "optional": {"type": "boolean"}}, "required": ["day", "type", "optional"]}}}, "required": ["sessions"]}


def phase_prose(md, heading):
    """The sentences of a phase section that change sessions (layout, optional days, extras, race date)."""
    start = md.find(heading)
    if start < 0:
        return ""
    nxt = re.search(r"^## ", md[start + len(heading):], re.M)
    body = md[start:start + len(heading) + (nxt.start() if nxt else len(md))]
    keep = [ln for ln in body.split("\n") if not ln.lstrip().startswith("|") and re.search(r"optional|Weekly layout|Add \d|race around|race on", ln)]
    return "\n".join(clean(k) for k in keep)


WEEK_RULES = """How to read it:
- Each cell that has text, and is not "rest", "off" or a dash, is ONE run on its column's weekday.
- Type: use the column header. "easy" -> easy, "long" -> long, "tempo" -> tempo, "intervals", "speed" or "specific" -> intervals.
  Exception: a cell that just says "N km easy" in a speed/specific column is easy. In a week labelled "recovery", every run is easy.
- A cell that says "Race" is a race. It happens on the weekday the cell names (e.g. "Race - Sun 3 Jan" -> Sun);
  if the cell names no day, use the date the rules give (e.g. "race around 14 March"), otherwise its column's day.
- A "Weekly layout" rule like "Mon easy 5 km" adds an easy run on that day ONLY if this week has no cell for that day
  and the week is not a recovery week. "rest" or "rest or 20 min jog" in the layout adds NOTHING.
- Never add a run on any other day. Never split one cell into several runs.
- optional = true only if a rule makes that weekday optional for this week number, or the cell says skip/optional."""


WEEK_RULES_V2 = """How to read it:
- Each line is a column header and its cell. A header that is a date (e.g. "Sat 19 Dec") is that day. A header that starts
  with a weekday (e.g. "Tue speed", "Sat long", "Sun") is that weekday. A "Mid-week" cell lists several runs, each starting
  with its weekday ("Tue 5 km easy, Wed 6 km easy"): each is one run on that day. "Thu–Fri rest/travel" is no run.
- Only the days listed under "Days in this week" exist. A cell for any other day is not a run this week.
- Rest, a dash, travel, or a note with no distance, time or repetitions is NOT a run.
- Types:
  race: the text starts with "Race". ("race rehearsal", "race pace" and "race fuelling" are not races.)
  long: in a "long" column, a "Long run", or any run-walk.
  intervals: repetitions ("8 × 200 m @ 34 s", "3 × (400 m + 200 m)", "500 m @ 1:24 + 300 m @ 49"), or a time trial.
  easy: says easy or jog, or is a plain distance or time with no pace. Strides, pickups or accelerations added to a run
    don't change its type, and strides on their own are easy.
  tempo: a run with a faster section inside it ("2 km + 4 km @ 5:25 + 1 km", "8 km with 4 km @ 6:00"),
    or a whole run at TEMPO or faster.
  steady: a whole run at one set pace slower than TEMPO ("10 km @ 6:00").
- In a week labelled "recovery", every run is easy except the long run and races.
- A "Weekly layout" rule like "Mon Legs A + 5 km easy" adds an easy run on that day ONLY if this week has no run that day,
  the day is in this week, and the week is not a recovery week. Gym sessions in the layout are not runs.
- optional = true only if the text says so ("optional", "skip if", "else rest", "rest instead if").
- Never add a run on any other day. Never split one run into several."""


def goal_text(section):
    """Only the goal sentence(s) of a block: the bold goal line, else sentences naming a goal, stretch or fallback.
    Links, venues and everything else in the paragraph stay on this computer."""
    body = "\n".join(ln for ln in section.split("\n") if not ln.lstrip().startswith("|"))
    body = re.sub(r"\[([^\]]*)\]\([^)]*\)", "", body)
    bold = [clean(b) for b in re.findall(r"\*\*([^*]+)\*\*", body) if re.search(r"\bgoal", b, re.I)]
    if bold:
        return "\n".join(bold)[:600]
    sents = re.split(r"(?<=[.!?])\s+", clean(body))
    return " ".join(x for x in sents if re.search(r"\b(?:goal|stretch|fallback)\b", x, re.I) and not re.search(r"https?://|www\.", x))[:600]


def block_prose(md, heading):
    """The 'Weekly layout' lines of a block section."""
    start = md.find(heading)
    if start < 0:
        return ""
    nxt = re.search(r"^## ", md[start + len(heading):], re.M)
    body = md[start:start + len(heading) + (nxt.start() if nxt else len(md))]
    return "\n".join(clean(ln) for ln in body.split("\n") if not ln.lstrip().startswith("|") and "Weekly layout" in ln)


def second_reader(md, plan_read, model, progress, think=True):
    weeks = plan_read["weeks"]
    results = []
    if plan_read.get("v2"):
        tempo = plan_read["paces"].get("tempo")
        rules = WEEK_RULES_V2.replace("TEMPO", f"{tempo[0] // 60}:{tempo[0] % 60:02d}–{tempo[1] // 60}:{tempo[1] % 60:02d}/km" if tempo else "tempo pace")
        for i, w in enumerate(weeks):
            progress(i, len(weeks), w["name"][:26])
            listing = "\n".join(f"- {h}: {c or '(empty)'}" for h, c in w["cells"])
            days = "\n".join(f"- {dn} {dd.day} {dd:%b}" for dn, dd in w["days"])
            prompt = (f"You check one week of a running training plan.\n\nWeek: {w['label']}\nDays in this week:\n{days}\n\n"
                      f"This week's cells (column header: cell text):\n{listing}\n\n"
                      f"Rules from the plan's text:\n{block_prose(md, w['heading']) or '(none)'}\n\n{rules}\n\nList this week's runs.")
            try:
                results.append(ask_ai(model, prompt, week_schema([dn for dn, _ in w["days"]], ("easy", "long", "steady", "tempo", "intervals", "race")),
                                      think=think)["sessions"])
            except Exception:
                results.append(None)
        progress(len(weeks), len(weeks), "races and cadence")
        settings = {"races": []}
        try:
            for r in plan_read["races"]:
                b = next(b for b in plan_read["blocks"].values() if b.get("title") and r["name"] == b["title"])
                sec = md[b["span"][0]:b["span"][1]]
                goal = goal_text(sec)
                a = ask_ai(model, f"This is from the section of a running plan about the race '{r['name']}'. Give the goal: either a goal "
                                  "time and stretch time (m:ss or h:mm:ss, empty if none), or, for a race run for a set time, the goal distance "
                                  "and fallback distance in km (0 if none).\n\n" + goal,
                           {"type": "object", "properties": {"goal_time": {"type": "string"}, "stretch_time": {"type": "string"},
                                                             "goal_km": {"type": "number"}, "fallback_km": {"type": "number"}},
                            "required": ["goal_time", "stretch_time", "goal_km", "fallback_km"]}, think=think) if goal else None
                settings["races"].append(a)
            m = re.search(r"[Cc]adence is|[Aa]im for \d", md)
            if m:
                s = md.rfind("\n\n", 0, m.start()) + 2
                e = md.find("\n\n", m.end())
                settings.update(ask_ai(model, "What cadence target range (steps per minute) does this text recommend? Give the low and high numbers.\n\n"
                                       + clean(md[s:e if e > 0 else None])[:900],
                                       {"type": "object", "properties": {"cadence_low": {"type": "integer"}, "cadence_high": {"type": "integer"}},
                                        "required": ["cadence_low", "cadence_high"]}, think=think))
        except Exception:
            settings = None
        return results, settings
    for i, w in enumerate(weeks):
        progress(i, len(weeks), f"Phase {w['phase']} week {w['wk']}")
        prose = phase_prose(md, w["heading"])
        cells = [(h, c) for h, c in zip(w["header"], w["row"]) if not re.match(r"^(week|total)", h, re.I)]
        listing = "\n".join(f"- {h}: {c or '(empty)'}" for h, c in cells)
        days = [d for d in DAYS if re.search(rf"\b{d}", " ".join(h for h, _ in cells) + " " + prose + " " + " ".join(c for _, c in cells))]
        prompt = (f"You check one week of a running training plan.\n\nWeek label: {w['label']} (week number {w['wk']})\n"
                  f"This week's cells (column header: cell text):\n{listing}\n\nRules from the plan's text:\n{prose or '(none)'}\n\n"
                  f"{WEEK_RULES}\n\nList this week's runs.")
        try:
            results.append(ask_ai(model, prompt, week_schema(days or DAYS), think=think)["sessions"])
        except Exception:
            results.append(None)
    progress(len(weeks), len(weeks), "goals and checkpoint")

    def para_with(pattern, limit=900):
        m = re.search(pattern, md)
        if not m:
            return ""
        s = md.rfind("\n\n", 0, m.start()) + 2
        e = md.find("\n\n", m.end())
        return clean(md[s:e if e > 0 else None])[:limit]

    settings = {}
    try:
        txt = para_with(r"Goal for ")
        r = ask_ai(model, "From this paragraph of a running plan, give the CURRENT half-marathon goal time (h:mm:ss) and, if the paragraph says "
                          "the goal will be reviewed or changed later, a short note saying so (else empty).\n\n" + txt,
                   {"type": "object", "properties": {"half_goal": {"type": "string"}, "half_goal_note": {"type": "string"}},
                    "required": ["half_goal", "half_goal_note"]}, think=think) if txt else {}
        settings.update(r)
        txt = para_with(r"\*\*Goal:")
        r = ask_ai(model, "From this sentence of an 800 m training plan, give the 800 m goal time and the stretch goal time, as m:ss.\n\n" + txt,
                   {"type": "object", "properties": {"goal_800": {"type": "string"}, "stretch_800": {"type": "string"}},
                    "required": ["goal_800", "stretch_800"]}, think=think) if txt else {}
        settings.update(r)
        lines = "\n".join(clean(ln) for ln in md.split("\n") if re.search(r"checkpoint", ln, re.I) and not ln.lstrip().startswith("|"))
        r = ask_ai(model, "These lines are from a running plan. Has the checkpoint been run yet, and if so, was it passed or failed? "
                          "Give the date it was run (e.g. 26 Nov) or empty.\n\n" + lines,
                   {"type": "object", "properties": {"checkpoint": {"type": "string", "enum": ["passed", "failed", "not_run"]},
                                                     "checkpoint_date": {"type": "string"}}, "required": ["checkpoint", "checkpoint_date"]},
                   think=think) if lines else {}
        settings.update(r)
        txt = para_with(r"[Cc]adence is|[Aa]im for \d")
        r = ask_ai(model, "What cadence target range (steps per minute) does this text recommend? Give the low and high numbers.\n\n" + txt,
                   {"type": "object", "properties": {"cadence_low": {"type": "integer"}, "cadence_high": {"type": "integer"}},
                    "required": ["cadence_low", "cadence_high"]}, think=think) if txt else {}
        settings.update(r)
    except Exception:
        settings = settings or None
    return results, settings


# ---------------------------------------------------------------- checks
def norm_type(t):
    return "easy" if t in ("easy", "easy2") else t


def compare(plan_read, ai_weeks):
    flags = []
    for w, ai in zip(plan_read["weeks"], ai_weeks):
        name = w.get("name") or f"Phase {w['phase']} week {w['wk']} ({w['label']})"
        if ai is None:
            flags.append(("attn", f"{name}: read by code only. The AI reader didn't answer for this week, so nothing double-checked it."))
            continue
        mine = sorted((s["day"], s["type"]) for s in ai)
        # a race whose cell names a weekday that doesn't match its date (already flagged) may be read on either day
        code = sorted((s["_alt_day"] if s.get("_alt_day") and (s["day"], s["type"]) not in mine and (s["_alt_day"], s["type"]) in mine
                       else s["day"], norm_type(s["type"])) for s in w["sessions"])
        if code != mine:
            only_code = [f"{d} {t}" for d, t in code if (d, t) not in mine]
            only_ai = [f"{d} {t}" for d, t in mine if (d, t) not in code]
            flags.append(("attn", f"{name}: the readers disagree. Code read: {', '.join(only_code) or 'nothing extra'}. "
                                  f"AI read: {', '.join(only_ai) or 'nothing extra'}. The code's version is used; check it against the plan."))
        code_opt = sorted(s["day"] for s in w["sessions"] if s.get("optional"))  # (races are never optional, so _alt_day can't matter here)
        ai_opt = sorted(s["day"] for s in ai if s.get("optional"))
        if code_opt != ai_opt:
            flags.append(("minor", f"{name}: optional days differ. Code: {', '.join(code_opt) or 'none'}; AI: {', '.join(ai_opt) or 'none'}."))
    return flags


FUEL_RE = r"\b(?:carbs?|carbohydrates?|fuel|fuell?ing|fluids?|hydration|nutrition)\b"
TRAINING_COL_RE = r"mid-?week|session|workout|\bruns?\b|\bkm\b|distance|strength|gym"


def is_fuelling_notes(tb, md, plan_read):
    """True for a dated table of eating/drinking notes about long runs that were already read from the schedule.
    Strict on purpose: with any other training column, or a dated row whose long runs weren't read, it's False."""
    cols = tb["header"][1:]
    if not any(re.search(FUEL_RE, h, re.I) for h in cols):
        return False
    for h in cols:
        if re.search(FUEL_RE, h, re.I) or re.search(r"\blong\b", h, re.I):
            continue
        if column_day(h) or column_hint(h) or re.search(TRAINING_COL_RE, h, re.I):
            return False
    longs = [date.fromisoformat(s["d"]) for s in plan_read["sessions"] if s["type"] in ("long", "race")]
    m = re.search(r"\b([A-Z][a-z]{2}) (\d{1,2}), (\d{4})\b", md[:600])
    years = YearTracker(date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))) if m else min(longs, default=date.today()))
    for row in tb["rows"]:
        when = clean(row[0]) if row else ""
        if not re.search(DATE_FIRST_RE, when):
            continue
        rng = parse_range_dates(when, years)
        if rng is None:
            md_ = None if re.search(r"\d\s*[–-]\s*\d", when) else parse_day_month(when, None)
            if md_ is None:
                return False
            rng = (years.date(*md_),) * 2
        need = max(1, ((rng[1] - rng[0]).days + 1) // 7)       # one long run (or race) for each full week
        if sum(1 for d in longs if rng[0] <= d <= rng[1]) < need:
            return False
    return True


# ---------------------------------------------------------------- unfamiliar layouts: the AI points, the code reads
# Anything schedule-like that no reader used becomes a list of rows. The AI only says which words are runs and on which
# day. Code then checks that the words really are in that row and the day really is in its dates, and works out type,
# distance and time itself. What passes is listed for the user to accept; what doesn't is listed as not read.
FUEL_COL_RE = FUEL_RE + r"|\bdrink|\beat\b|\bfood"
SKIP_COL_RE = r"strength|\bgym\b|\bpaces?\b|\bfocus\b|\bkcal\b|protein"
TOTAL_COL_RE = r"^(?:weekly\s+)?(?:total|~?\s*km\b|volume|distance\s*/?\s*w)"
SKIP_SECTION_RE = r"\b(?:diet|nutrition|food|meals?|gym|strength|sleep|injur|health|medical|fuel|kit|rules|paces|race strategy)"
LINK_RE = r"\[([^\]]*)\]\([^)]*\)"
MAX_ROWS_PER_ASK = 6


def tidy(text):
    """Cell or line text as shown and sent: no Markdown, links or web addresses."""
    return re.sub(r"\s+", " ", re.sub(r"https?://\S+|www\.\S+", "", clean(re.sub(LINK_RE, r"\1", text or "")))).strip()


def has_run(text):
    return bool(re.search(MEASURE_RE + r"|\d\s*(?:miles?|mi)\b", norm(text)) or re.match(r"\s*race\b", text or "", re.I))


def days_between(a, b):
    return [a + timedelta(days=i) for i in range((b - a).days + 1)]


def flip_tables(md):
    """A table with weekdays down the side and weeks across the top, rewritten the usual way round (weeks as rows)."""
    out, shift = md, 0
    for tb in tables(md):
        rows = [r for r in tb["rows"] if r and clean(r[0])]
        names = [weekdays_in(clean(r[0])) for r in rows]
        heads = tb["header"][1:]
        weekish = [h for h in heads if re.match(r"\s*(?:week|wk)\s*\d+", h, re.I) or loose_dates(h, YearTracker(date(2000, 1, 1)))]
        if sum(1 for n in names if len(n) == 1) < max(3, len(rows) - 2) or len(weekish) < 2 or len(weekish) != len(heads):
            continue
        lines = ["| Week | " + " | ".join(clean(r[0]) for r in rows) + " |", "| --- |" + " --- |" * len(rows)]
        for i, h in enumerate(heads):
            lines.append(f"| {h} | " + " | ".join(r[i + 1] if i + 1 < len(r) else "" for r in rows) + " |")
        start = tb["pos"] + shift
        end = start
        for _ in range(len(tb["rows"]) + 2):
            nl = out.find("\n", end)
            end = len(out) if nl < 0 else nl + 1
        new = "\n".join(lines) + "\n"
        out = out[:start] + new + out[end:]
        shift += len(new) - (end - start)
    return out


def unread_rows(md, read):
    """Every schedule-like row that no reader used: [{where, pos, label, cells: [(header, text)], days: [dates] or None, total}]."""
    secs, out = sections(md), []
    have = {date.fromisoformat(s["d"]) for s in read["sessions"]}
    skipped, dropped = read.get("skipped", {}), read.get("dropped_cols", {})
    notes = []

    def row_of(tb, ti, r_i, years, only=None):
        row, hdr = tb["rows"][r_i], tb["header"]
        label = tidy(row[0]) if row else ""
        weekly = re.match(r"\s*(?:week|wk)\b", hdr[0] if hdr else "", re.I) or re.match(r"\s*(?:week|wk|w/c)\b", label, re.I)
        rng = loose_dates(label, years)
        if rng and rng[0] == rng[1] and weekly:
            rng = (rng[0], rng[0] + timedelta(days=6))
        cells = [(h, tidy(row[i])) for i, h in enumerate(hdr) if i and i < len(row) and (only is None or i in only)
                 and not re.search(TOTAL_COL_RE, h, re.I) and not re.search(SKIP_COL_RE, h, re.I)]
        if rng is None and not re.match(r"\s*(?:week|wk)?\s*\d+\b", label, re.I) and not weekdays_in(label):
            for h, x in cells:                         # the dates may be in another column ("Week | Dates | ...")
                rng = rng or (loose_dates(x, years) if re.search(r"date|when|day", h, re.I) else None)
        elif rng is None:
            rng = next((r for r in (loose_dates(x, years) for h, x in cells if re.search(r"dates?|when|starts?", h, re.I)) if r), None)
        total = next((re.search(r"\d+(?:\.\d+)?", clean(row[i])) for i, h in enumerate(hdr) if i < len(row) and re.search(TOTAL_COL_RE, h, re.I)), None)
        days = days_between(*rng) if rng and (rng[1] - rng[0]).days <= 62 else None
        return {"where": tidy(heading_at(secs, tb["pos"], 6)) or "the top of the plan", "pos": tb["pos"], "table": ti, "label": label, "cells": cells,
                "days": days, "total": float(total.group(0)) if total and only is None else None}

    for ti, tb in enumerate(tables(md)):
        years = YearTracker(read["start"])
        rows = [row_of(tb, ti, r_i, years) for r_i in range(len(tb["rows"]))]
        if ti in read["consumed"]:
            years = YearTracker(read["start"])
            for r_i in range(len(rows)):
                if r_i in skipped.get(ti, ()):
                    out.append(rows[r_i])
                elif dropped.get(ti):
                    r = row_of(tb, ti, r_i, years, dropped[ti])
                    if any(has_run(x) for _, x in r["cells"]):
                        out.append(r)
            continue
        h0 = (tb["header"] or [""])[0].lower()
        labelled = [r for r in rows if (r["days"] and loose_dates(r["label"], YearTracker(read["start"]))) or
                    (re.match(r"week|wk", h0) and re.match(r"\s*(?:week|wk)?\s*\d+\b", r["label"], re.I)) or re.match(r"\s*(?:week|wk)\s*\d+", r["label"], re.I)]
        if not labelled or (h0 not in ("date", "week", "day", "when", "dates") and len(labelled) < max(2, len(rows) // 2)):
            continue
        if re.search(SKIP_SECTION_RE, heading_at(secs, tb["pos"]), re.I) or not any(has_run(x) for r in rows for _, x in r["cells"]):
            continue
        if is_fuelling_notes(tb, md, read):
            notes.append(("warn", f"The fuelling table under '{heading_at(secs, tb['pos']) or 'the top of the plan'}' was treated as notes, not training days. "
                                  "Its long runs are already in the schedule."))
            continue
        out += [r for r in rows if r["cells"]]

    # days written as lines or bullets instead of a table
    ctx, ctx_label, skip, years, pos = None, "", False, YearTracker(read["start"]), 0
    lines = []
    for ln in md.split("\n"):
        at, pos = pos, pos + len(ln) + 1
        if ln.lstrip().startswith("|") or not ln.strip():
            continue
        hm = re.match(r"^(#{1,6})\s+(.+)$", ln) or re.match(r"^\s*()\*\*([^*]+)\*\*:?\s*$", ln)
        text = tidy(re.sub(r"^\s*(?:[-*+•]|\d+[.)])\s+", "", hm.group(2) if hm else ln))
        if hm:
            if len(hm.group(1)) in (1, 2):
                skip = bool(re.search(SKIP_SECTION_RE, text, re.I))
            rng = loose_dates(text, years, anywhere=True)
            if rng and rng[0] == rng[1]:
                rng = (rng[0], rng[0] + timedelta(days=6))
            ctx, ctx_label = (days_between(*rng) if rng and (rng[1] - rng[0]).days <= 13 else None), text
            continue
        if skip or not has_run(text):
            continue
        rng, wd = loose_dates(text, years), re.match(r"\s*" + WEEKDAY_RE, text, re.I)
        days = days_between(*rng) if rng else None
        if days is None and wd and ctx:
            days = [d for d in ctx if DAYS[d.weekday()] == wd.group(1).title()]
        weekly = re.match(r"\s*(?:week|wk)\s*\d+", text, re.I)
        if (days and len(days) <= 14 and not have & set(days)) or (not have and not out and (wd or weekly)):
            lines.append({"where": tidy(heading_at(secs, at, 6)) or "the top of the plan", "pos": at, "table": None, "label": ctx_label if days is None or not rng else "",
                          "cells": [("line", text)], "days": days, "total": None})
    return out + lines, notes


PICK_RULES = """For each row, say what it is:
- "runs": it plans one or more runs or races. List every one.
- "rest": it plans no running (rest, holiday, exams, travel).
- "notes": it isn't training at all (results of past runs, eating, equipment, advice).
For each run give:
- date: one of that row's allowed dates (YYYY-MM-DD). Use the weekday or date written next to the run or in its column's name.
- text: the exact words of that run, copied character for character from the row. No changes, no additions, no weekday in front.
  Copy the whole run: "2 km + 4 km @ 5:25 + 1 km" is ONE run. Different days are different runs.
- type: easy, long, steady, tempo, intervals or race.
Gym and strength work, walking and rest are not runs. Never invent a run."""

PICK_SCHEMA = {"type": "object", "properties": {"rows": {"type": "array", "items": {"type": "object", "properties": {
    "row": {"type": "integer"}, "is": {"type": "string", "enum": ["runs", "rest", "notes"]},
    "runs": {"type": "array", "items": {"type": "object", "properties": {
        "date": {"type": "string"}, "text": {"type": "string"},
        "type": {"type": "string", "enum": ["easy", "long", "steady", "tempo", "intervals", "race"]}}, "required": ["date", "text", "type"]}}},
    "required": ["row", "is", "runs"]}}}, "required": ["rows"]}


def pick_prompt(rows, start):
    out = []
    for i, r in enumerate(rows):
        allowed = ", ".join(f"{DAYS[d.weekday()]} {d.isoformat()}" for d in r["days"]) if r["days"] else \
            f"none given; work it out if you can, counting from the plan's start on {DAYS[start.weekday()]} {start.isoformat()}"
        out.append(f"Row {i + 1}: {r['label'] or '(no label)'}\n  Under the heading: {r['where']}\n  Allowed dates: {allowed}\n" +
                   "\n".join(f"  [{h}] {x or '(empty)'}" for h, x in r["cells"]))
    return "These rows come from a running training plan. Find the runs in them.\n\n" + "\n\n".join(out) + "\n\n" + PICK_RULES


def squash(text):
    return re.sub(r"\s+", " ", norm(text).replace("–", "-").replace("—", "-").replace("’", "'")).strip(" .,;")


def check_pick(r, ans, read, ctx, blocks, md):
    """Check the AI's reading of one row against the row itself. -> (runs that passed, [(text, why not)])."""
    good, bad = [], []
    if not isinstance(ans, dict):
        return good, [("", "the AI reader didn't answer for this row")]
    taken = [[h, squash(x)] for h, x in r["cells"]]
    runs = ans.get("runs") if isinstance(ans.get("runs"), list) and ans.get("is") == "runs" else []
    for x in runs:
        text = tidy(str(x.get("text", "")))
        want = squash(text)
        cell = next(((i, h, c) for i, (h, c) in enumerate(taken) if want and want in c), None)
        if cell is None:                                     # maybe the same words planned on several days
            cell = next(((i, h, squash(c)) for i, (h, c) in enumerate(r["cells"]) if want and want in squash(c)), None)
        if cell is None or len(want) < 3:
            bad.append((text[:120], "the AI's words aren't in the plan"))
            continue
        i, head, before = cell
        try:
            d = date.fromisoformat(str(x.get("date", "")))
        except ValueError:
            bad.append((text, "the AI gave no usable date"))
            continue
        concerns = []
        if r["days"]:
            if d not in r["days"]:
                bad.append((text, f"the AI put it on {d.isoformat()}, outside this row's dates"))
                continue
        elif not (read["start"] <= d <= read["start"] + timedelta(days=550)):
            bad.append((text, f"the AI put it on {d.isoformat()}, which doesn't fit the plan"))
            continue
        else:
            concerns.append("The plan gives no date for this row; the AI worked it out.")
        lead, _, tail = squash(r["cells"][i][1]).partition(want)
        # the day(s) written right before the run ("Mon and Thu 5 km easy") or right after it ("12 km on Sunday")
        group = re.search(r"((?:" + WEEKDAY_RE.replace("(mon", "(?:mon") + r"[\s,/&+:.-]*(?:and\s+)?)+)$", lead, re.I)
        after = re.match(r"[\s,(]*(?:on\s+)?(" + WEEKDAY_RE.replace("(mon", "(?:mon") + ")", tail, re.I)
        named = (weekdays_in(want) or weekdays_in(head) or (weekdays_in(group.group(1)) if group else []) or (weekdays_in(after.group(1)) if after else []) or
                 weekdays_in(re.split(r"[;,]", lead)[-1])[-1:] or weekdays_in(lead)[-1:] or (weekdays_in(r["label"]) if len(r["days"] or []) != 1 else []))
        own = loose_dates(text, YearTracker(read["start"]), anywhere=True)
        if named and DAYS[d.weekday()] not in named:
            bad.append((text, f"the plan says {' or '.join(named)}, but the AI put it on {d:%a} {d.day} {d:%b}"))
            continue
        if own and own[0] == own[1] and own[0] != d:
            bad.append((text, f"the plan says {own[0].day} {own[0]:%b}, but the AI put it on {d.day} {d:%b}"))
            continue
        if not named and not own and len(r["days"] or [1, 2]) > 1 and r["days"]:
            concerns.append(f"The plan doesn't name the day; the AI chose {DAYS[d.weekday()]}.")
        taken[i][1] = taken[i][1].replace(want, " ", 1)
        kind = block_kind(text, column_hint(head), ctx["tempo_hi"])
        ai_kind = x.get("type") if x.get("type") in ("easy", "long", "steady", "tempo", "intervals", "race") else None
        if kind in (None, "note"):
            if not ai_kind:
                bad.append((text, "it doesn't read like a run"))
                continue
            kind = ai_kind
        elif ai_kind and ai_kind != kind:
            plain = (kind == "easy" and not re.search(r"\b(?:easy|jog|recovery)\b", norm(text))) or \
                (ai_kind == "long" and "long" in squash(r["cells"][i][1])) or (ai_kind == "tempo" and re.search(r"\b(?:tempo|threshold)\b", norm(text)))
            concerns.append(f"Type: code says {kind}, the AI says {ai_kind}. {'The AI’s' if plain else 'The code’s'} is used.")
            kind = ai_kind if plain else kind
        if any(s["d"] == d.isoformat() and (norm_type(s["type"]) == kind or norm(s["title"]) == norm(text)) for s in read["sessions"]):
            continue                                         # already read by code
        if any(s["d"] == d.isoformat() for s in read["sessions"]):
            concerns.append("The schedule already has another run on this day.")
        # the title without a date or weekday in front ("9 May: 10 miles" -> "10 miles")
        title = re.sub(r"^(?:" + WEEKDAY_RE + r"[\s,.]*)?(?:\d{1,2}\s+" + MONTH_WORD + r"|" + MONTH_WORD + r"\s+\d{1,2})?\s*:\s*", "", text, flags=re.I)
        km, mins, pace = session_from(title, kind, ctx)
        s = {"d": d.isoformat(), "type": kind, "title": title.strip(" !,;:") or text, "km": km or 0, "day": DAYS[d.weekday()]}
        if mins:
            s["min"] = mins
        if pace:
            s["pace"] = pace
        if re.search(OPTIONAL_RE, norm(text)):
            s["optional"] = True
        race = None
        if kind == "race":
            b = next((b for b in blocks.values() if "span" in b and b["span"][0] <= r["pos"] < b["span"][1]), None)
            whole = r["cells"][i][1]                         # the goal may sit after the words the AI copied
            at = whole.find(text)
            race = race_from_text(whole[at:] if at >= 0 else text, b, md)
            taken[i][1] = re.sub(r"\brace\b", " ", taken[i][1])
            if race:
                race["date"] = s["d"]
                s["title"] = s["key"] = race["name"] + (" race" if race["kind"] == "distance" and not re.search(r"race|marathon", race["name"], re.I) else "")
                if race["kind"] == "timed":
                    s["min"], s["km"] = round(race["hours"] * 60), race.get("goal_km") or 0
                else:
                    s["km"] = round(race["km"], 1)
            else:
                concerns.append("Couldn't tell the race's distance or length; add it under Races.")
        if not s["km"] and not s.get("min"):
            concerns.append("The plan gives no distance or time, so it's 0 km.")
        s["_pos"], s["_ai"] = r["pos"], {"from": r["cells"][i][1][:200], "where": (r["where"] + (f" · {r['label']}" if r["label"] and r["label"] != r["where"] else ""))[:160],
                                         "concerns": concerns, **({"race": race} if race else {})}
        good.append(s)
    # every run-like part of the row has to be accounted for
    code_days = {s["d"] for s in read["sessions"]}
    covered = bool(r["days"]) and len(r["days"]) == 1 and r["days"][0].isoformat() in code_days
    for (h, raw), (_, left) in zip(r["cells"], taken):
        if covered or re.search(FUEL_COL_RE, h, re.I) or re.search(r"date|when", h, re.I) or not has_run(left):
            continue
        if any(b and squash(b) in left for b, _ in bad):
            continue                                         # already listed, with its reason
        why = {"rest": "the AI read this row as rest", "notes": "the AI read this row as notes, not training"}.get(ans.get("is"), "the AI didn't list it as a run")
        bad.append(((f"{h}: " if h != "line" else "") + (raw[:160] if ans.get("is") != "runs" else left[:160]), why))
    if r["total"] and good:
        week = good + [s for s in read["sessions"] if r["days"] and date.fromisoformat(s["d"]) in r["days"]]
        got = sum(s["km"] for s in week if s["type"] != "race")
        if min(abs(got - r["total"]), abs(sum(s["km"] for s in week) - r["total"])) > max(4, 0.2 * r["total"]):
            for s in good:
                s["_ai"]["concerns"].append(f"This row adds up to {got:.0f} km, but the plan's total says {r['total']:g} km.")
    return good, bad


def read_unfamiliar(md, read, model, progress, think=True):
    """Ask the AI about every unread row. -> (sessions to accept, unread entries, flags)."""
    rows, flags = unread_rows(md, read)
    if not rows:
        return [], [], flags
    ctx, found, unread = reader_context(read), [], []
    blocks = read.get("blocks", {})

    def entry(r, text, why):
        return {"where": r["where"][:120], "what": (f"{r['label'][:80]} · " if r["label"] and r["label"] != r["where"] else "") +
                (text or " · ".join(x for _, x in r["cells"] if x))[:200], "why": why}
    if model is None:
        return [], [entry(r, "", "this layout needs the AI reader, which wasn't available") for r in rows], flags
    groups, answers = [rows[i:i + MAX_ROWS_PER_ASK] for i in range(0, len(rows), MAX_ROWS_PER_ASK)], []
    for gi, g in enumerate(groups):
        progress(gi, len(groups), "unfamiliar parts")
        got = {}
        for _ in range(2):                                   # one more try if the answer is broken or skips rows
            try:
                a = ask_ai(model, pick_prompt(g, read["start"]), PICK_SCHEMA, think=think)
                got = {x["row"]: x for x in a.get("rows", []) if isinstance(x, dict) and isinstance(x.get("row"), int)} | got
            except SystemExit:
                raise
            except Exception:
                pass
            if all(i + 1 in got for i in range(len(g))):
                break
        answers += [(r, got.get(i + 1)) for i, r in enumerate(g)]
    # a table the AI calls notes throughout, whose days the code has already read, really is just notes
    by_table = {}
    for r, a in answers:
        if r["table"] is not None:
            by_table.setdefault(r["table"], []).append((r, a))
    code_days = {date.fromisoformat(s["d"]) for s in read["sessions"]}
    just_notes = {t for t, ras in by_table.items() if all(a and a.get("is") == "notes" for _, a in ras) and
                  all(r["days"] and (code_days & set(r["days"]) or max(r["days"]) < min(code_days, default=date.min)) for r, _ in ras)}
    for t in just_notes:
        flags.append(("warn", f"The table under '{by_table[t][0][0]['where']}' was treated as notes, not training days (the AI reader's view; its days are already in the schedule)."))
    for r, a in answers:
        if r["table"] in just_notes and r["table"] is not None:
            continue
        good, bad = check_pick(r, a, read, ctx, blocks, md)
        found += good
        unread += [entry(r, t, why) for t, why in bad]
    seen, uniq = set(), []
    for s in sorted(found, key=lambda s: s["d"]):
        k = (s["d"], norm(s["title"]))
        if k not in seen:
            seen.add(k)
            uniq.append(s)
    return uniq, unread, flags


def gaps(read, sessions):
    """Stretches of more than 10 days with no runs, unless the plan says they're a break."""
    ds, out = sorted({date.fromisoformat(s["d"]) for s in sessions}), []
    for a, b in zip(ds, ds[1:]):
        if (b - a).days > 10 and not any(x <= b and y >= a for x, y in read.get("breaks", [])):
            out.append({"where": "Schedule", "what": f"Nothing between {a.day} {a:%b} and {b.day} {b:%b} {b.year} ({(b - a).days} days)",
                        "why": "no runs were found there. Check whether the plan has some"})
    return out


SCHEDULE_HELP = ("End the plan with a schedule table (Date | Type | Run | Km | Min | Gym, one row per day) and it can always be read. "
                 "The dashboard's import screen has the wording to copy.")


def rule_checks(plan_read):
    flags = []
    prev_long = None
    for w in plan_read["weeks"]:
        name = w.get("name") or f"Phase {w['phase']} week {w['wk']} ({w['label']})"
        days = [s["day"] for s in w["sessions"]]
        for d in set(days):
            if days.count(d) > 1:
                flags.append(("attn", f"{name}: two sessions on {d}."))
        for s in w["sessions"]:
            sd = date.fromisoformat(s["d"])
            if not (w["start"] <= sd <= w["start"] + timedelta(days=6)):
                flags.append(("attn", f"{name}: '{s['title']}' lands on {s['d']}, outside its week."))
        if w["total"]:
            got = sum(s["km"] for s in w["sessions"] if s["type"] != "race" and s["_src"] == "table")
            if abs(got - w["total"]) > max(4, 0.2 * w["total"]):
                flags.append(("attn", f"{name}: sessions add up to {got:.1f} km but the plan's Total says ~{w['total']:g} km. A session may be missing or misread."))
        longs = [s["km"] for s in w["sessions"] if s["type"] == "long" and not s.get("min")]  # (timed runs build by time)
        if longs:
            if prev_long and max(longs) - prev_long > 3.01:
                flags.append(("minor", f"{name}: long run jumps {max(longs) - prev_long:.0f} km from last week (the plan's rule is 3 km at most)."))
            prev_long = max(longs)
        if "recovery" in w["label"].lower() or any(s["type"] == "race" for s in w["sessions"]):
            prev_long = None  # a fresh build starts after a race or recovery week
        if not any(s["type"] in ("long", "race") for s in w["sessions"]) and "recovery" not in w["label"].lower() and not w.get("partial"):
            flags.append(("minor", f"{name}: no long run or race this week."))
    return flags


def settings_checks(code, ai):
    flags = []
    if ai is None:
        return [("warn", "The AI reader couldn't read the goals and checkpoint, so they're checked by code only.")]
    def norm_t(x):
        parts = re.findall(r"\d+", x or "")
        if len(parts) == 3 and parts[2] == "00":
            parts = parts[:2]
        return ":".join(str(int(p)) if i == 0 else p for i, p in enumerate(parts))

    def same_time(a, b):
        return norm_t(a) == norm_t(b)
    if code.get("half_goal") and not same_time(code["half_goal"], ai.get("half_goal")):
        flags.append(("attn", f"Half-marathon goal: code read {code['half_goal']}, AI read {ai.get('half_goal')}."))
    if not code.get("half_goal") and ai.get("half_goal"):
        flags.append(("attn", f"Half-marathon goal: only the AI found one ({ai['half_goal']}). Not used; set it in Edit plan if it's right."))
    for k in ("goal_800", "stretch_800"):
        if code.get(k) and ai.get(k) and code[k] != ai[k]:
            flags.append(("attn", f"800m {'goal' if k == 'goal_800' else 'stretch goal'}: code read {code[k]}, AI read {ai[k]}."))
    if code.get("checkpoint") and ai.get("checkpoint") and code["checkpoint"] != ai["checkpoint"]:
        flags.append(("attn", f"Checkpoint: code read '{code['checkpoint']}', AI read '{ai['checkpoint']}'."))
    if not code.get("checkpoint") and ai.get("checkpoint") in ("passed", "failed"):
        flags.append(("attn", f"Checkpoint: only the AI found a result ('{ai['checkpoint']}' on {ai.get('checkpoint_date') or '?'}). Not used; set it in Edit plan if it's right."))
    if code.get("cadence") and ai.get("cadence_low") and code["cadence"] != [ai["cadence_low"], ai["cadence_high"]]:
        flags.append(("minor", f"Cadence target: code read {code['cadence']}, AI read {[ai['cadence_low'], ai['cadence_high']]}."))
    return flags


def settings_checks_v2(read, st, ai):
    if ai is None:
        return [("attn", "Read by code only for the race goals and cadence: the AI reader didn't answer those questions.")]
    flags = []

    def nt(x):
        return re.sub(r"^0:|:00$", "", (x or "").strip())
    for r, a in zip(read["races"], ai.get("races", [])):
        if a is None:
            flags.append(("attn", f"{r['name']}: read by code only. The AI reader found no goal line to check."))
            continue
        if r["kind"] == "distance":
            for k, ak, word in (("goal", "goal_time", "goal"), ("stretch", "stretch_time", "stretch goal")):
                if nt(r.get(k)) != nt(a.get(ak)):
                    flags.append(("attn", f"{r['name']} {word}: code read {r.get(k) or 'nothing'}, AI read {a.get(ak) or 'nothing'}."))
        else:
            for k, word in (("goal_km", "goal distance"), ("fallback_km", "fallback distance")):
                if abs((r.get(k) or 0) - (a.get(k) or 0)) > 0.06:
                    flags.append(("attn", f"{r['name']} {word}: code read {r.get(k) or 'nothing'} km, AI read {a.get(k) or 'nothing'} km."))
    if st.get("cadence") and ai.get("cadence_low") and st["cadence"] != [ai["cadence_low"], ai["cadence_high"]]:
        flags.append(("minor", f"Cadence target: code read {st['cadence']}, AI read {[ai['cadence_low'], ai['cadence_high']]}."))
    return flags


def gym_blocks(gym_days):
    """Gym days read from a day-by-day table -> gym blocks (one per run of weeks with the same weekday labels)."""
    out = []
    for d in sorted(gym_days):
        wd = DAYS[d.weekday()]
        last = out[-1] if out else None
        if last and (d - date.fromisoformat(last["to"])).days <= 7 and last["days"].get(wd, gym_days[d]) == gym_days[d]:
            last["days"][wd], last["to"] = gym_days[d], d.isoformat()
        else:
            out.append({"from": d.isoformat(), "to": d.isoformat(), "days": {wd: gym_days[d]}})
    return out


def build_plan_v2(current, read, st, flags):
    """Plan format v2. Whatever the current plan has before the first imported day is kept as history."""
    cur = json.loads(json.dumps(current)) if current else {}
    blocks = sorted(read["blocks"].values(), key=lambda b: b["n"])
    firsts = [b["from"] for b in blocks if "from" in b] + [date.fromisoformat(s["d"]) for s in read["sessions"]]
    new_from = min(firsts) if read.get("source") != "schedule" else read["first"]
    cut = (new_from - timedelta(days=1)).isoformat()
    nf = new_from.isoformat()
    hist = [s for s in cur.get("sessions", []) if s["d"] < nf]
    for s in hist:
        if s.get("type") == "easy2":
            s["type"] = "easy"
    phases = []
    for p in cur.get("phases", []):
        if p["from"] < nf:
            p["to"] = min(p["to"], cut)
            phases.append(p)
    n0 = max([p.get("n", 0) for p in phases] + [0])
    if read.get("source") == "schedule" and phases and blocks and "from" in blocks[0]:
        b, last = blocks[0], max(phases, key=lambda p: p["to"])   # the table starts partway through a block the plan already has
        if last["to"] == cut and last["name"].split("·")[-1].strip() == (b.get("label") or b.get("title") or ""):
            last["to"] = b["to"].isoformat()
            blocks = blocks[1:]
    for i, b in enumerate(blocks):
        if "from" not in b:
            flags.append(("attn", f"Block {b['n']}: no dates and no sessions were found for it, so it was left out."))
            continue
        phases.append({"n": n0 + i + 1, "short": f"B{b['n']}", "name": f"Block {b['n']} · {b.get('label') or b.get('title') or ''}".rstrip(" ·"),
                       "from": b["from"].isoformat(), "to": b["to"].isoformat(), "first_week": 1})
    # races: keep earlier ones as history; keep a note or status the current plan has for a race with the same name
    old_races = {r.get("name"): r for r in cur.get("races", [])}
    races = [r for r in cur.get("races", []) if (r.get("date") or "") < nf]
    for r in read["races"]:
        o = old_races.get(r["name"], {})
        races.append({**r, **{k: o[k] for k in ("note", "status") if k in o}})
    # (an older plan's paces are {"p200": .., "p155": ..}; only plain [low, high] ranges carry over)
    paces = {**{k: v for k, v in cur.get("paces", {}).items() if isinstance(v, list)}, **read["paces"]}
    if not read["paces"]:
        flags.append(("warn", "No paces table (Session | Pace) was found, so the current paces were kept."))
    # gym: prose rules aren't read, so the current gym days are kept wherever the plan already has them
    gym = cur.get("gym", [])
    read_gym = gym_blocks(read["gym_days"])
    covered = lambda d: any(g["from"] <= d <= g["to"] for g in gym)
    added = [g for g in read_gym if not covered(g["from"]) and not covered(g["to"])]
    if read.get("gym_exact") is not None:                    # the schedule table's Gym column: exact, so it replaces the old days
        gym, added = [{**g, "to": min(g["to"], cut)} for g in gym if g["from"] < nf], read["gym_exact"]
        flags.append(("warn", "Gym days come from the schedule table's Gym column."))
    elif gym:
        flags.append(("warn", "Gym days are kept as they are in the current plan; the importer doesn't read gym days written as prose. "
                              "Check them in Edit plan."))
    else:
        flags.append(("warn", "Gym days were read only from the day-by-day tables' Strength column" + (" (none found)" if not added else "") +
                              ". Gym days written as prose weren't read; add them in Edit plan."))
    gym = sorted(gym + added, key=lambda g: g["from"])
    notes = st.get("notes") or cur.get("notes", [])
    if not st.get("notes") and cur.get("notes"):
        flags.append(("warn", "The plan has no coach-notes lines the importer reads, so the current notes were kept."))
    sessions = []
    old_by_key = {(s["d"], norm_type(s["type"])): s for s in cur.get("sessions", [])}
    for s in sorted(read["sessions"], key=lambda s: s["d"]):
        out = {"d": s["d"], "type": s["type"], "title": s["title"], "km": s["km"]}
        for k in ("min", "pace", "optional"):
            if s.get(k):
                out[k] = s[k]
        key = s.get("key") or old_by_key.get((s["d"], s["type"]), {}).get("key")
        if key:
            out["key"] = key
        sessions.append(out)
    return {"version": 2, "name": cur.get("name") or "Training plan", "start": cur.get("start") if hist else read["start"].isoformat(),
            "races": races, "paces": paces, "cadence_target": st.get("cadence") or cur.get("cadence_target") or [165, 170],
            "phases": phases, "gym": gym, "notes": notes, "sessions": hist + sessions}


# ---------------------------------------------------------------- build the new plan
def build_plan(current, read, st, ai_settings):
    if current and "races" in current:   # newer plan format: start fresh, keep only what this importer doesn't read
        new = {k: json.loads(json.dumps(current[k])) for k in ("name", "gym", "cadence_target") if k in current}
    else:
        new = json.loads(json.dumps(current)) if current else {}
    start = read["start"]
    sessions = []
    cur_by_key = {(s["d"], norm_type(s["type"])): s for s in (current or {}).get("sessions", [])}
    for s in sorted(read["sessions"], key=lambda s: s["d"]):
        if date.fromisoformat(s["d"]) < start:
            continue
        out = {"d": s["d"], "type": s["type"], "title": s["title"], "km": s["km"]}
        if s.get("optional"):
            out["optional"] = True
        old = cur_by_key.get((s["d"], norm_type(s["type"])))
        key = s.get("key") or (old or {}).get("key")
        if key:
            out["key"] = key
        sessions.append(out)
    new["sessions"] = sessions
    new["start"] = start.isoformat()
    years = YearTracker(start)
    races = [s for s in sessions if s["type"] == "race"]
    goals = new.setdefault("goals", {})
    half = goals.setdefault("half", {})
    if st.get("half_goal"):
        half["goal"] = st["half_goal"]
    half.pop("a_goal", None)
    if races:
        half["date"] = races[0]["d"]
    note = (ai_settings or {}).get("half_goal_note", "").strip()
    if note:
        half["note"] = note
    e8 = goals.setdefault("800", {})
    if st.get("goal_800"):
        e8["goal"], e8["stretch"] = st["goal_800"], st["stretch_800"]
    if len(races) > 1:
        e8["date"] = races[-1]["d"]
    if st.get("checkpoint"):
        new["checkpoint_passed"] = st["checkpoint"] == "passed"
        dm = parse_day_month(st.get("checkpoint_date", ""), start.year)
        new["fast_from"] = years.date(*dm).isoformat() if dm and st["checkpoint"] == "passed" else None
    if st.get("cadence"):
        new["cadence_target"] = st["cadence"]
    if st.get("paces"):
        new.setdefault("paces", {}).update(st["paces"])
    new["notes"] = st.get("notes", [])
    # phases from the tables
    phases = []
    for ph in sorted({w["phase"] for w in read["weeks"]}):
        ws = [w for w in read["weeks"] if w["phase"] == ph]
        last = max((s["d"] for s in sessions if any(s["d"] == x["d"] for w in ws for x in w["sessions"])), default=None)
        old = next((p for p in (current or {}).get("phases", []) if p.get("n") == ph), {})
        phases.append({"n": ph, "name": old.get("name") or re.sub(r":.*", "", ws[0]["heading"]).strip(),
                       "from": min(w["start"] for w in ws).isoformat(), "to": last or (max(w["start"] for w in ws) + timedelta(days=6)).isoformat(),
                       "first_week": min(w["wk"] for w in ws)})
    if phases:
        new["phases"] = phases
    order = ["name", "start", "checkpoint_passed", "fast_from", "goals", "paces", "cadence_target", "phases", "gym", "notes", "sessions"]
    return {k: new[k] for k in order if k in new} | {k: v for k, v in new.items() if k not in order}


def place_in_blocks(read, ai_sessions):
    """Make sure the plan has a block around every AI-read session, so its dates and history cut-off come out right."""
    blocks = read["blocks"]
    outside = []
    for s in ai_sessions:
        d = date.fromisoformat(s["d"])
        if any("from" in b and b["from"] <= d <= b["to"] for b in blocks.values()):
            continue
        b = next((b for b in blocks.values() if "span" in b and b["span"][0] <= s["_pos"] < b["span"][1]), None)
        if b is None or any(o is not b and "from" in o and not (o["to"] < min(d, b.get("from", d)) or o["from"] > max(d, b.get("to", d))) for o in blocks.values()):
            outside.append(d)
            continue
        b["from"], b["to"] = min(d, b.get("from", d)), max(d, b.get("to", d))
    for d in sorted(outside):
        before = [b for b in blocks.values() if "to" in b and b["to"] < d]
        after = [b for b in blocks.values() if "from" in b and b["from"] > d]
        if before:
            max(before, key=lambda b: b["to"])["to"] = d
        elif after:
            min(after, key=lambda b: b["from"])["from"] = d
        else:
            n = max(blocks, default=0) + 1
            blocks[n] = {"n": n, "label": "Training plan", "from": d, "to": d}
    for n in [n for n, b in blocks.items() if "from" not in b and ai_sessions and not any(s["ph"] == n for s in read["sessions"])]:
        del blocks[n]


def add_accepted(plan, offer):
    """Put accepted AI-read sessions into the plan, without the review details."""
    for o in offer:
        s = {k: v for k, v in o.items() if k in ("d", "type", "title", "km", "min", "pace", "optional", "key")}
        plan["sessions"].append(s)
        if o.get("race") and "races" in plan and not any(r.get("date") == o["race"]["date"] for r in plan["races"]):
            plan["races"].append(o["race"])
    plan["sessions"].sort(key=lambda s: s["d"])


def diff_plans(old, new):
    ch = {"added": [], "removed": [], "changed": [], "settings": []}
    o = {(s["d"], norm_type(s["type"])): s for s in (old or {}).get("sessions", [])}
    n = {(s["d"], norm_type(s["type"])): s for s in new["sessions"]}
    for k in sorted(set(o) | set(n)):
        if k not in o:
            ch["added"].append(n[k])
        elif k not in n:
            ch["removed"].append(o[k])
        else:
            diffs = [f for f in ("title", "km", "optional", "key") + (("min", "pace") if new.get("version") == 2 else ())
                     if o[k].get(f) != n[k].get(f)]
            if diffs:
                ch["changed"].append((o[k], n[k], diffs))
    def show(v):
        return json.dumps(v, ensure_ascii=False)
    paths = [("races",), ("paces",), ("cadence_target",), ("phases",), ("gym",), ("notes",), ("start",)] if new.get("version") == 2 else \
        [("goals", "half", "goal"), ("goals", "half", "date"), ("goals", "half", "note"), ("goals", "800", "goal"),
         ("goals", "800", "stretch"), ("goals", "800", "date"), ("checkpoint_passed",), ("fast_from",), ("cadence_target",), ("paces",), ("notes",), ("start",), ("phases",)]
    for path in paths:
        a, b = old or {}, new
        for p in path:
            a = a.get(p) if isinstance(a, dict) else None
            b = b.get(p) if isinstance(b, dict) else None
        if a != b:
            ch["settings"].append((" › ".join(path), show(a), show(b)))
    return ch


# ---------------------------------------------------------------- preview page
def preview_html(src, new, ch, flags, ai_used, model, offer=(), unread=()):
    e = html.escape
    more = ""
    if offer:
        more += "<h2>Read by AI: check these against your plan</h2><div class=\"card\"><ul>" + "".join(
            f"<li>{e(o['d'])} · {e(o['type'])} · <b>{e(o['title'])}</b> · {o['km']:g} km<br><span class=\"sub\">Plan says: “{e(o['from'])}” ({e(o['where'])})"
            + "".join(f"<br>⚠ {e(c)}" for c in o["concerns"]) + "</span></li>" for o in offer) + "</ul></div>"
    if unread:
        more += "<h2>Not read: these won't be in the plan</h2><div class=\"card\"><ul>" + "".join(
            f"<li><b>{e(u['where'])}</b>: {e(u['what'])} <span class=\"sub\">({e(u['why'])})</span></li>" for u in unread) + "</ul></div>"
    sev = {"error": ("Couldn't read", "#e66767"), "attn": ("Check this", "#fab219"), "warn": ("Note", "#8b8a85"), "minor": ("Minor", "#8b8a85")}
    flag_rows = "".join(f'<li><b style="color:{sev[k][1]}">{sev[k][0]}:</b> {e(t)}</li>' for k, t in flags) or '<li style="color:#2fbf4f">No problems found. Both readers agree and every check passed.</li>'
    sess = lambda s: f"{e(s['d'])} · {e(s['type'])} · {e(s['title'])} · {s['km']:g} km{' · optional' if s.get('optional') else ''}{' · ★ ' + e(s['key']) if s.get('key') else ''}"
    changed = "".join(f"<li>{e(a['d'])}: " + "; ".join(f"{e(f)}: <s>{e(str(a.get(f, '')))}</s> → <b>{e(str(b.get(f, '')))}</b>" for f in fs) + "</li>" for a, b, fs in ch["changed"])
    settings = "".join(f"<li><b>{e(p)}</b>: <s>{e(a)}</s> → {e(b)}</li>" for p, a, b in ch["settings"])
    n_attn = sum(1 for k, _ in flags if k in ("attn", "error"))
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Plan import preview</title>
<style>body{{background:#08090b;color:#f0efec;font:14px/1.5 system-ui,Segoe UI,sans-serif;max-width:980px;margin:0 auto;padding:24px 16px}}
h1{{font-size:24px;margin:0}} h2{{font-size:16px;margin:28px 0 8px}} .card{{background:#121317;border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:14px 18px;margin-top:12px}}
li{{margin:4px 0}} s{{color:#8b8a85}} .sub{{color:#8b8a85;font-size:13px}} .big{{font-size:22px;font-weight:700}} .row{{display:flex;gap:12px;flex-wrap:wrap}} .row .card{{flex:1;min-width:150px}}</style></head><body>
<h1>Plan import preview</h1><div class="sub">From {e(src)} · second reader: {e(model) if ai_used else 'off'} · nothing is saved yet</div>
<div class="row"><div class="card"><div class="sub">Sessions in new plan</div><div class="big">{len(new['sessions'])}</div></div>
<div class="card"><div class="sub">Added / removed / changed</div><div class="big">{len(ch['added'])} / {len(ch['removed'])} / {len(ch['changed'])}</div></div>
<div class="card"><div class="sub">Needs your attention</div><div class="big" style="color:{'#fab219' if n_attn else '#2fbf4f'}">{n_attn}</div></div></div>
<h2>Checks</h2><div class="card"><ul>{flag_rows}</ul></div>
{more}<h2>Goals and settings that change</h2><div class="card"><ul>{settings or '<li class="sub">No changes</li>'}</ul></div>
<h2>Sessions added</h2><div class="card"><ul>{''.join(f'<li>{sess(s)}</li>' for s in ch['added']) or '<li class="sub">None</li>'}</ul></div>
<h2>Sessions removed</h2><div class="card"><ul>{''.join(f'<li>{sess(s)}</li>' for s in ch['removed']) or '<li class="sub">None</li>'}</ul></div>
<h2>Sessions changed</h2><div class="card"><ul>{changed or '<li class="sub">None</li>'}</ul></div>
<p class="sub">Go back to the black window and type y to save this plan, or n to cancel. You can still fine-tune anything afterwards with Edit plan on the dashboard.</p>
</body></html>"""


# ---------------------------------------------------------------- main
def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def bar(i, n, label):
    filled = int(24 * i / max(n, 1))
    sys.stdout.write(f"\r  Second reader   [{'#' * filled}{'.' * (24 - filled)}] {label:<26}")
    sys.stdout.flush()


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print("Drag your plan's .md file onto import_plan.bat, or run: python plan_import.py <plan.md>")
        sys.exit(1)
    src = Path(args[0])
    md = src.read_text(encoding="utf-8")
    cfg = {}
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    model = cfg.get("import_model", "qwen3:8b")
    global PRIVACY_NAME
    t = re.search(r"^#\s*([A-Z][\w-]+)['’]s\b", md, re.M)
    PRIVACY_NAME = t.group(1) if t else None

    # Which second reader: --local / --nvidia, else ask (when a key is set), else config "import_ai".
    backend = "nvidia" if "--nvidia" in sys.argv else "local" if "--local" in sys.argv else None
    has_key = bool(nvidia_key())
    if backend is None:
        backend = cfg.get("import_ai", "local")
        if has_key and sys.stdin.isatty() and "--dry-run" not in sys.argv:
            print("\nWhich AI should double-check the plan?")
            print("  1  Local qwen3 on this laptop: private, about an hour")
            print("  2  NVIDIA (cloud, free): a minute or two; sends the plan's week tables and goal lines, not your name or diet")
            pick = input(f"Type 1 or 2 (Enter = {'2' if backend == 'nvidia' else '1'}): ").strip()
            backend = "nvidia" if pick == "2" else "local" if pick == "1" else backend
    if backend == "nvidia":
        model = "nvidia:" + cfg.get("import_nvidia_model", NVIDIA_DEFAULT_MODEL)

    print(f"\nImporting {src.name}\n")
    pulled = git("pull", "--ff-only", "-q") if not CI_OUT else None
    if pulled is not None and pulled.returncode != 0:
        print("  (Couldn't fetch the latest plan from GitHub; comparing with the plan on this computer.)")
    current = json.loads(PLAN_FILE.read_text(encoding="utf-8")) if PLAN_FILE.exists() else None

    read, v2 = read_schedule(md), True
    by_table = read is not None
    if by_table:
        print(f"  Schedule table  found {len(read['sessions'])} sessions. The rest of the plan's layout doesn't matter.")
    else:
        md = flip_tables(md)
        v2 = is_block_plan(md)
        read = read_block_plan(md) if v2 else read_plan(md)
        if not v2 and not read["sessions"]:
            read, v2 = read_block_plan(md), True
        print(f"  Code reader     found {len(read['weeks'])} weeks and {len(read['sessions'])} sessions"
              + (f", {len(read['blocks'])} blocks and {len(read['races'])} race(s)" if v2 else ""))
    st = read_settings(md)
    flags = list(read["issues"])
    unread = list(read.get("unread", []))
    ai_sessions = []
    ai_used = False
    ai_settings = None
    ai_checked = ai_total = 0
    reader = None                                            # the AI that reads unfamiliar parts, once one has answered
    if by_table:
        pass                                                 # nothing to work out, so no AI is asked and nothing is sent anywhere
    elif "--no-ai" in sys.argv:
        flags.append(("warn", "Second reader switched off (--no-ai): only the code reader and rule checks were used."))
    elif backend == "nvidia" and not has_key:
        flags.append(("attn", "NVIDIA was chosen but NVIDIA_API_KEY isn't set (in .env.local, or as a secret on GitHub), so there was no second reader."))
        print("  Second reader   No NVIDIA key in .env.local. Continuing with code and rule checks only.")
    elif backend == "local" and not ollama_up():
        flags.append(("attn", "Ollama isn't running, so there was no second reader. Start Ollama and import again for the full check."))
        print("  Second reader   Ollama isn't running. Continuing with code and rule checks only.")
    else:
        if model.startswith("nvidia:"):
            ok = pick_nvidia_model(model[len("nvidia:"):])
            if ok is None:
                flags.append(("attn", "Read by code only: none of the NVIDIA models answered (they may be down). Nothing double-checked this plan."))
                model = None
            else:
                model = "nvidia:" + ok
        reader = model
        if model and read["weeks"]:
            t0 = time.time()
            ai_weeks, ai_settings = second_reader(md, read, model, bar, think=cfg.get("import_think", True))
            print(f"\n  Second reader   done in {time.time() - t0:.0f}s")
            flags += compare(read, ai_weeks)
            flags += settings_checks_v2(read, st, ai_settings) if v2 else settings_checks(st, ai_settings)
            ai_total, ai_checked = len(ai_weeks), sum(1 for w in ai_weeks if w is not None)
            ai_used = ai_checked > 0
            if ai_settings is None and not v2:      # (settings_checks_v2 flags this itself)
                flags.append(("attn", "Read by code only for the goals and checkpoint: the AI reader didn't answer those questions."))
    if not by_table:
        ai_sessions, more, notes = read_unfamiliar(md, read, reader, bar, think=cfg.get("import_think", True))
        if ai_sessions or more:
            print(f"\n  Unfamiliar parts  {len(ai_sessions)} session(s) read by the AI for you to accept, {len(more)} part(s) not read")
        # rows the readers skipped are covered above, either as sessions to accept or as parts that weren't read
        flags = [f for f in flags if not (f[0] == "error" and f[1].endswith("That row was skipped."))] + notes
        unread += more + gaps(read, read["sessions"] + ai_sessions)
        ai_used = ai_used or bool(ai_sessions)
    if not read["sessions"] and not ai_sessions:
        msg = "No runs could be read from this plan, so nothing was changed. " + \
              (f"{unread[0]['where']}: {unread[0]['why']}. " if unread else "") + SCHEDULE_HELP
        print("\n  " + msg)
        if CI_OUT:
            ci_write({"ok": False, "error": msg, "help": "schedule"})
            return                     # (an exit here would be caught below and its message replaced)
        sys.exit(2)
    flags += rule_checks(read)

    if v2:
        place_in_blocks(read, ai_sessions)
    new = build_plan_v2(current, read, st, flags) if v2 else build_plan(current, read, st, ai_settings)
    ch = diff_plans(current, new)
    ai_days = {s["d"] for s in ai_sessions}
    ch["removed"] = [s for s in ch["removed"] if s["d"] not in ai_days]      # these days get an AI-read session instead
    offer = [{**{k: v for k, v in s.items() if not k.startswith("_") and k != "day"}, **s["_ai"]} for s in ai_sessions]
    order = {"error": 0, "attn": 1, "warn": 2, "minor": 3}
    flags.sort(key=lambda f: order[f[0]])
    PREVIEW_FILE.parent.mkdir(exist_ok=True)
    PREVIEW_FILE.write_text(preview_html(src.name, new, ch, flags, ai_used, model or "none", offer, unread), encoding="utf-8")
    n_attn = sum(1 for k, _ in flags if k in ("attn", "error"))
    print(f"\n  Result          {len(new['sessions'])} sessions · {len(ch['added'])} added, {len(ch['removed'])} removed, {len(ch['changed'])} changed · "
          f"{len(ch['settings'])} settings changed · {n_attn} item(s) to check"
          + (f" · {len(offer)} read by AI, to accept" if offer else "") + (f" · {len(unread)} part(s) not read" if unread else ""))
    for u in unread:
        print(f"    ? NOT READ  {u['where']}: {u['what']} ({u['why']})")
    for o in offer:
        print(f"    ? READ BY AI  {o['d']} · {o['type']} · {o['title']} · {o['km']:g} km" + "".join(f"\n        {c}" for c in o["concerns"]))
    for k, t in flags:
        if k in ("attn", "error"):
            print(f"    ! {t}")
    print(f"\n  Preview opened in your browser ({PREVIEW_FILE.name}).")
    if "--no-open" not in sys.argv:
        webbrowser.open(PREVIEW_FILE.as_uri())
    if CI_OUT:
        ci_write({"ok": True, "model": model.replace("nvidia:", "") if ai_used else None, "ai_used": ai_used,
                  "source": "schedule" if by_table else "tables", "ai_sessions": offer, "unread": unread,
                  "ai_weeks_checked": ai_checked, "ai_weeks_total": ai_total,
                  "flags": flags, "counts": {k: len(v) for k, v in ch.items()},
                  "changes": {"added": ch["added"], "removed": ch["removed"],
                              "changed": [{"old": o, "new": n, "fields": f} for o, n, f in ch["changed"]],
                              "settings": [{"what": w, "old": a, "new": b} for w, a, b in ch["settings"]]},
                  "plan": new})
        print("  Result written for the dashboard.")
        return
    if offer and "--dry-run" not in sys.argv:
        if input(f"\n  The AI read {len(offer)} session(s) that code couldn't (listed above). Add them? Type y for yes, anything else to leave them out: ").strip().lower() == "y":
            add_accepted(new, offer)
    if "--dry-run" in sys.argv:
        json.dump(new, open(ROOT / "data" / "plan_import_result.json", "w", encoding="utf-8"), indent=2, ensure_ascii=False)
        print("  Dry run: nothing saved.")
        return

    if unread:
        print(f"\n  {len(unread)} part(s) of the plan weren't read (listed above) and won't be in it unless you add them.")
    ans = input("\n  Save this plan and publish it? Type y for yes, anything else to cancel: ").strip().lower()
    if ans != "y":
        print("  Cancelled. Nothing was changed.")
        return
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    if current:
        (BACKUP_DIR / f"plan-{datetime.now():%Y%m%d-%H%M%S}.json").write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    PLAN_FILE.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("  Saved plan.json (the old one is backed up in data\\plan_backups).")
    git("add", "plan.json")
    c = git("commit", "-q", "-m", f"Import training plan from {src.name}")
    if c.returncode == 0:
        p = git("push", "-q", "origin", "main")
        print("  Published to GitHub. The live site rebuilds in about 2 minutes." if p.returncode == 0 else
              "  Saved locally, but the upload to GitHub failed. Run refresh.bat later or check your connection.")
    else:
        print("  No changes to publish.")
    subprocess.run([sys.executable, str(ROOT / "build.py"), "--no-open"], cwd=ROOT)


def _opt(name):
    for a in sys.argv:
        if a.startswith(f"--{name}="):
            return a.split("=", 1)[1]
    return None


# Cloud mode (used by the GitHub import job): --ci=<result.json> --id=<request id>.
# Never asks anything; writes the result, or the error, to the file for the dashboard to show.
CI_OUT = _opt("ci")
CI_ID = _opt("id")


def ci_write(obj):
    obj = {"id": CI_ID, "at": datetime.now().astimezone().isoformat(timespec="seconds"), **obj}
    Path(CI_OUT).parent.mkdir(parents=True, exist_ok=True)
    Path(CI_OUT).write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if CI_OUT:
        try:
            main()
        except BaseException as e:   # includes SystemExit from a refused key
            msg = str(e).strip() or type(e).__name__
            if msg.isdigit():
                msg = "The importer couldn't find any session tables (a table with a Week column and weekday columns)."
            ci_write({"ok": False, "error": msg})
            print("  Import failed:", msg)
    else:
        main()
