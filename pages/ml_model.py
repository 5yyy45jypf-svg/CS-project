"""
StudyCrowd - ML part: load the trained models and forecast one day.
Code written with help from Claude (Anthropic), as required by the course AI rules.

How the app uses it:
    from ml_model import forecast_day
    table = forecast_day("2026-12-15")
"""
import joblib
import pandas as pd

# Load everything saved by the notebook, once
model_seats = joblib.load("model_seats.joblib")   # regression: number of seats
model_full = joblib.load("model_full.joblib")     # classification: full (1) or not (0)
columns = joblib.load("columns.joblib")           # clue names, in the right order
capacity = joblib.load("capacity.joblib")         # seats per space
exams = joblib.load("exams.joblib")               # regular exam weeks
retakes = joblib.load("retakes.joblib")           # retake weeks
midterms = joblib.load("midterms.joblib")         # midterm weeks as (year, week)
semester_weeks = joblib.load("semester_weeks.joblib")   # teaching + break weeks
students = joblib.load("students.joblib")         # Assessment students per autumn semester
max_measured = joblib.load("max_measured.joblib") # highest number ever measured per space


def is_exam_period(day):
    """Return 1 if this day falls inside regular exam weeks, otherwise 0."""
    inside = (exams["start"] <= day) & (day <= exams["end"])
    return int(inside.any())


def is_retake_period(day):
    """Return 1 if this day falls inside retake weeks, otherwise 0."""
    inside = (retakes["start"] <= day) & (day <= retakes["end"])
    return int(inside.any())


def days_to_exams(day):
    """Return the number of days until the next exam period starts (maximum 60)."""
    upcoming = exams[exams["start"] >= day]["start"]
    if len(upcoming) == 0:
        return 60
    return min((upcoming.min() - day).days, 60)


def midterm_week(day):
    """Return 1 if this day is in a MidTerm week, otherwise 0."""
    year, week, weekday = day.isocalendar()
    return int((year, week) in midterms)


def semester_break(day):
    """Return 1 if this day is in the semester break, otherwise 0."""
    return int(day.isocalendar()[1] in semester_weeks["break"])


def teaching_period(day):
    """Return 1 if this day is in the teaching weeks but not in the break, otherwise 0."""
    week = day.isocalendar()[1]
    return int(week in semester_weeks["teaching"] and week not in semester_weeks["break"])


def students_for(day):
    """Return the number of Assessment students of the academic year of this day.
    If that year is not published yet, use the latest official number
    (assumption: at least as many as the year before, so the forecast is a minimum)."""
    year = day.year if day.month >= 8 else day.year - 1
    return students.get(year, students[max(students)])


def forecast_day(date_text):
    """Predict, for every study space, how full it will be on one day.

    date_text: the day as text, e.g. "2026-12-15"
    Returns a table: space, predicted seats, capacity, % full, full (True/False).
    """
    day = pd.to_datetime(date_text)
    rows = []
    for space in capacity.index:
        clues = pd.DataFrame(0, index=[0], columns=columns)   # empty row with all clue columns
        clues["weekday"] = day.dayofweek
        clues["week"] = day.isocalendar().week
        clues["exam_period"] = is_exam_period(day)
        clues["retake_period"] = is_retake_period(day)
        clues["days_to_exams"] = days_to_exams(day)
        clues["midterm_week"] = midterm_week(day)
        clues["teaching_period"] = teaching_period(day)
        clues["semester_break"] = semester_break(day)
        clues["loc_" + space] = 1                             # switch on this space
        per_1000 = model_seats.predict(clues)[0]                 # seats per 1,000 Assessment students
        seats = per_1000 * students_for(day) / 1000             # back to seats
        seats = round(min(seats, max_measured[space]))          # never above what was ever measured
        rows.append({
            "space": space,
            "predicted seats": seats,
            "capacity": int(capacity[space]),
            "% full": round(seats / capacity[space] * 100),
            "full": bool(model_full.predict(clues)[0]),
        })
    return pd.DataFrame(rows)
