"""StudyCrowd demo: read the HS26 timetable and share demo bookings via SQLite."""

from contextlib import closing
from datetime import datetime, time, timedelta
from html import escape
from io import BytesIO
from zoneinfo import ZoneInfo
from pathlib import Path
import os
import re
from hmac import compare_digest
import sqlite3
from time import time as timestamp
from uuid import uuid4

from studycrowd_assignment_en import (
    CLOSE_HOUR, MINUTES, OPEN_HOUR, active_blocks, admin_stats, assign,
    candidates_for, confirmation, current_room, meets_report_threshold,
    quarter_slots, report_full, report_slot, transaction,
)

BASE = Path(__file__).resolve().parent.parent
SOURCE = BASE / "study_spots (1).db"
STATE = BASE / "room_assignment_v8_state.db"

BUILDING_NAMES = {
    "Hauptgebäude": "Main Building", "Aula": "Auditorium", "Mensa": "Cafeteria",
    "Bibliotheksgebäude": "Library Building", "Pavillon": "Pavilion",
    "Gatterstrasse 3, Sprachenzentrum": "Gatterstrasse 3, Language Centre",
    "Zentrales Institutsgebäude (ZIG)": "Central Institute Building (ZIG)",
    "Lehrprovisorium hinter Sporthalle": "Temporary teaching building behind the sports hall",
    "Rosenbergstrasse 20-22, Haus Washington": "Rosenbergstrasse 20–22, Washington House",
}
AREA_NAMES = {
    "01_2. OG": "Main Building, 2nd floor", "01_3. OG": "Main Building, 3rd floor",
    "BIB_EG": "Library, ground floor", "BIB_OG": "Library, upper floor",
}
# Library: bookable seats by floor. Other areas: historical peak, as in the ML notebook.
HISTORY_CAPACITY = {"01_2. OG": 63, "01_3. OG": 72, "BIB_EG": 174,
                    "BIB_OG": 292, "SHSG": 45, "theCO": 150}
CHART_COLORS = ["#00802F", "#06375B", "#557882", "#0A5E2D", "#73A5AF", "#6F706F"]


def normalize_room(room):
    code = room.strip().upper()
    return "01-U126" if code == "01U126" else code


def load_timetable(source):
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rooms = {
            normalize_room(name): building
            for name, building in conn.execute("SELECT room, building_name FROM rooms")
            if name and name.strip()
        }
        events = list(conn.execute("SELECT Raum, Von, Bis FROM events_hs26"))

    by_day = {}
    for raw_room, raw_start, raw_end in events:
        # Also recognises a listed room number followed by a room label.
        codes = {normalize_room(code) for code in re.findall(
            r"\b(?:[A-Z0-9]+-[A-Z0-9]+|01U126)\b", (raw_room or "").upper()
        )}
        try:
            start = datetime.strptime(raw_start, "%d.%m.%Y %H:%M:%S")
            end = datetime.strptime(raw_end, "%d.%m.%Y %H:%M:%S")
        except (TypeError, ValueError):
            if codes & rooms.keys():
                raise ValueError(f"Invalid event time for {raw_room}: {raw_start} / {raw_end}")
            continue
        if end <= start:
            if codes & rooms.keys():
                raise ValueError(f"Invalid event interval for {raw_room}.")
            continue
        by_day.setdefault(start.date(), []).extend(
            (code, start, end) for code in codes & rooms.keys()
        )
        if end.date() != start.date():
            by_day.setdefault(end.date(), []).extend(
                (code, start, end) for code in codes & rooms.keys()
            )
    return rooms, by_day


def campus_now():
    try:
        return datetime.now(ZoneInfo("Europe/Zurich")).replace(tzinfo=None)
    except KeyError:
        # Windows may use the already configured local campus time without tzdata.
        return datetime.now()


def confirmation_pdf(room, building, start, end):
    from reportlab.lib.colors import HexColor, white
    from reportlab.lib.pagesizes import A5
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from reportlab.pdfgen.canvas import Canvas

    output = BytesIO()
    canvas = Canvas(output, pagesize=A5, pageCompression=1)
    width, height = A5
    canvas.setTitle("StudyCrowd - Study space confirmation")
    canvas.setFillColor(HexColor("#10362b"))
    canvas.rect(0, height - 120, width, 120, fill=1, stroke=0)
    canvas.setFillColor(white)
    canvas.setFont("Helvetica-Bold", 13)
    canvas.drawString(32, height - 39, "STUDYCROWD")
    canvas.setFont("Helvetica-Bold", 25)
    canvas.drawString(32, height - 80, "Study space confirmed")
    y = height - 157
    for label, value in (
        ("ROOM", room), ("BUILDING", building),
        ("DATE", start.strftime("%d.%m.%Y")),
        ("TIME", f"{start:%H:%M} - {end:%H:%M}"), ("BOOKING", "1 study seat"),
    ):
        canvas.setFillColor(HexColor("#3a6a55"))
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(32, y, label)
        text = Paragraph(escape(value), ParagraphStyle(
            "Value", fontName="Helvetica-Bold", fontSize=15, leading=18,
            textColor=HexColor("#173b2c"),
        ))
        _, h = text.wrap(width - 64, height)
        text.drawOn(canvas, 32, y - 7 - h)
        y -= 34 + h
    note = Paragraph(
        "This confirms your allocation in StudyCrowd. "
        "It is not official room authorisation and does not guarantee a seat on site.",
        ParagraphStyle("Note", fontName="Helvetica", fontSize=9, leading=13,
                       textColor=HexColor("#40554b")),
    )
    _, h = note.wrap(width - 64, height)
    note.drawOn(canvas, 32, y - h)
    canvas.showPage()
    canvas.save()
    return output.getvalue()


def time_picker(st, label, default_hour, latest_hour):
    st.markdown(f"**{label}**")
    hours, minutes = st.columns(2)
    with hours:
        hour = st.selectbox(f"{label}: Hour", list(range(OPEN_HOUR, latest_hour + 1)),
                            index=default_hour - OPEN_HOUR,
                            format_func=lambda value: f"{value:02d}")
    with minutes:
        minute = st.selectbox(f"{label}: Minute", MINUTES if hour < CLOSE_HOUR else (0,),
                              format_func=lambda value: f"{value:02d}")
    return time(hour, minute)


STYLE = """<style>
:root {--sc-green:#00802F;--sc-dark:#0A5E2D;--sc-border:#DEE2E6;--sc-sans:"Gill Sans MT Pro","Gill Sans","Gill Sans MT",Calibri,sans-serif;--sc-serif:Palatino,"Palatino Linotype","Book Antiqua",Georgia,serif}
.stApp {background:#fff;color:#000}
.stApp h1,.stApp h2,.stApp h3 {font-family:var(--sc-sans);font-weight:300;letter-spacing:normal}
.stApp [data-testid="stMarkdownContainer"] p {font-family:var(--sc-serif)}
.stApp [data-testid="stMarkdownContainer"] a {color:var(--sc-green)}
.stApp button {font-family:var(--sc-sans)}
.stApp :is([data-testid="stBaseButton-primary"],[data-testid="stBaseButton-secondary"],[data-testid="stBaseButton-secondaryFormSubmit"],[data-baseweb="select"]>div,[data-baseweb="tag"]) {border-radius:0;box-shadow:none}
.stApp [data-testid^="stBaseButton-primary"] {background:var(--sc-green);border-color:var(--sc-green);color:#fff}
.stApp [data-testid^="stBaseButton-primary"]:hover {background:var(--sc-dark)}
.stApp [data-baseweb="tag"] {background:var(--sc-dark);color:#fff}
.stApp [role="tab"][aria-selected="true"] {color:var(--sc-green)}
.stApp [data-baseweb="tab-highlight"] {background:var(--sc-green)}
[data-testid="stHeader"] {background:transparent}
[data-testid="stMainBlockContainer"] {max-width:1040px;padding-top:2.75rem}
.sc-banner {position:relative;isolation:isolate;overflow:hidden;background:var(--sc-dark);color:#fff;padding:clamp(1.5rem,5vw,3rem);margin-bottom:1.5rem}
.sc-banner:after {content:"";position:absolute;z-index:-1;right:0;bottom:0;width:40%;height:28%;background:var(--sc-green);clip-path:polygon(0 80%,100% 0,100% 100%,0 100%)}
.sc-banner h1 {color:#fff;font-size:clamp(2.2rem,6vw,4rem);margin:.3rem 0}
.sc-banner p {color:#fff;margin:0;font-size:1.05rem}
.sc-eyebrow {font:500 1rem var(--sc-sans)}
.sc-confirm,.sc-kpi,.sc-panel {background:#f5f5f5;color:#000;border:1px solid var(--sc-border);padding:1rem 1.2rem;margin:.35rem 0}
.sc-confirm {border-left:5px solid var(--sc-green)}
.sc-confirm strong,.sc-kpi strong {display:block;font-size:1.75rem;margin:.2rem 0}
.sc-bars {display:grid;gap:.8rem}
.sc-label {display:flex;justify-content:space-between;flex-wrap:wrap;gap:.35rem}
.sc-track {height:.65rem;background:#dee2e6;overflow:hidden;margin-top:.3rem}
.sc-fill {height:100%;background:var(--sc-green)}
.sc-fill.high {background:var(--sc-dark)}
.sc-heat {overflow-x:auto}
.sc-heat table {min-width:530px;width:100%;border-collapse:separate;border-spacing:3px}
.sc-heat th,.sc-heat td {padding:.4rem;text-align:center;white-space:nowrap}
.sc-heat th:first-child {text-align:left}
.sc-heat td {font-weight:500}
</style>"""


def banner(st, label, title, subtitle):
    st.markdown(
        f'<section class="sc-banner"><div class="sc-eyebrow">{escape(label)}</div>'
        f'<h1>{escape(title)}</h1><p>{escape(subtitle)}</p></section>',
        unsafe_allow_html=True,
    )


def show_booking(st):
    banner(st, "StudyCrowd · Campus St.Gallen", "Your study space.",
           "Choose a date and time. We look for a room available throughout your booking.")
    st.subheader("When would you like to study?")

    try:
        rooms, by_day = st.cache_data(load_timetable)(SOURCE)
        if not by_day:
            st.error("No timetable data is available.")
            return
    except (OSError, sqlite3.Error, ValueError):
        st.error("The timetable is currently unavailable.")
        return

    dates = sorted(by_day)
    today = campus_now().date()
    default_day = next((i for i, d in enumerate(dates) if d >= today), len(dates) - 1)
    day = st.selectbox("Date", dates, index=default_day,
                       format_func=lambda d: d.strftime("%d.%m.%Y"))
    left, right = st.columns(2)
    with left:
        from_time = time_picker(st, "From", 10, CLOSE_HOUR - 1)
    with right:
        to_time = time_picker(st, "To", 14, CLOSE_HOUR)
    start, end = datetime.combine(day, from_time), datetime.combine(day, to_time)
    try:
        slots = quarter_slots(start, end)
    except ValueError as exc:
        st.info(str(exc))
        return

    candidates = candidates_for(rooms, by_day[day], start, end)
    if "study_crowd_user_v4" not in st.session_state:
        st.session_state.study_crowd_user_v4 = uuid4().hex
    user = st.session_state.study_crowd_user_v4
    try:
        slot = report_slot(slots, campus_now())
        with transaction(STATE) as conn:
            room = confirmation(conn, slots, user)
            overlap = any(current_room(conn, s, user) for s in slots)
            blocked = room in active_blocks(conn, slots, timestamp()) if room else False
            can_report = bool(room and meets_report_threshold(conn, slot, room)
                              and room not in active_blocks(conn, (slot,), timestamp())
                              and not conn.execute(
                 "SELECT 1 FROM demo_reports WHERE slot = ? AND user_id = ? AND room = ?",
                 (slot, user, room),
            ).fetchone())
        notice = st.session_state.pop("study_crowd_notice_v4", None)
        if notice:
            st.success(notice)
        if not room:
            if overlap:
                st.info("You already have a booking for part of this time window.")
            if st.button("Find a study space", type="primary", disabled=overlap):
                if assign(STATE, slots, user, candidates):
                    st.rerun()
                st.info("No study space is available for this time window.")
        else:
            building = str(rooms.get(room) or "Building unknown")
            building = BUILDING_NAMES.get(building, building)
            st.markdown(
                f'<div class="sc-confirm"><small>✓ Study space confirmed · 1 seat</small>'
                f'<strong>Room {escape(room)}</strong>{escape(building)}<br>'
                f'{day:%d.%m.%Y} · {from_time:%H:%M}–{to_time:%H:%M}</div>',
                unsafe_allow_html=True,
            )
            try:
                st.download_button("Download PDF confirmation",
                                   data=confirmation_pdf(room, building, start, end),
                                   file_name=f"StudyCrowd_{room}_{day:%Y-%m-%d}_{start:%H%M}.pdf",
                                   mime="application/pdf")
            except ImportError:
                st.warning("The PDF download is currently unavailable.")
            if blocked:
                st.warning("The room has been temporarily reported as full.")
            if can_report and st.button("Report room as full", key=f"report_{slot}_{room}"):
                accepted, _ = report_full(STATE, slot, user, room)
                if accepted:
                    st.session_state.study_crowd_notice_v4 = "Thank you for your report."
                    st.rerun()
                st.info("Your report cannot be submitted right now.")
    except (OSError, sqlite3.Error):
        st.error("Room allocation is currently unavailable. Please try again.")
    except ValueError as exc:
        st.info(str(exc))

    st.caption("Prototype: allocation is based on timetable data and is not official room authorisation.")



def password_matches(entered, expected):
    return bool(expected) and compare_digest(entered.encode("utf-8"), expected.encode("utf-8"))


def show_admin(st):
    banner(st, "StudyCrowd · Administration", "Admin area",
           "View bookings, room-full reports, occupancy history and forecasts.")
    expected = os.environ.get("STUDYCROWD_ADMIN_PASSWORD", "")
    if not expected:
        st.warning("Admin access has not been configured on this server.")
        return
    if not st.session_state.get("study_crowd_admin_ok", False):
        with st.form("study_crowd_admin_login", clear_on_submit=True):
            entered = st.text_input("Admin password", type="password")
            if st.form_submit_button("Sign in", type="primary"):
                if password_matches(entered, expected):
                    st.session_state.study_crowd_admin_ok = True
                    st.rerun()
                st.error("Incorrect password.")
        return

    stats, history, forecast = st.tabs(["Bookings", "Occupancy history", "Occupancy forecast"])
    with stats:
        show_stats(st)
    with history:
        show_occupancy_history(st)
    with forecast:
        show_forecast(st)


def show_stats(st):
    st.subheader("Booking statistics")
    st.caption("Data from this app's booking database, not measured on-site occupancy.")
    try:
        total, reports, blocked, bookings = admin_stats(STATE, timestamp())
        for col, label, value in zip(
            st.columns(3), ("Bookings", "Room-full reports", "Currently blocked rooms"),
            (total, reports, blocked),
        ):
            with col:
                st.markdown(f'<div class="sc-kpi"><span>{label}</span><strong>{value}</strong></div>',
                            unsafe_allow_html=True)
        if not bookings:
            st.info("There are no confirmed bookings yet.")
        if bookings:
            st.dataframe(
                [{"Room": room, "Bookings": count} for room, count in bookings.items()],
                hide_index=True,
            )
    except sqlite3.Error:
        st.warning("Booking statistics are currently unavailable.")



def load_occupancy_history(path):
    import pandas as pd

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        data = pd.read_sql_query(
            "SELECT location, date, max_occupied_seats FROM occupancy", conn
        )
    data["Date"] = pd.to_datetime(data["date"], format="%Y-%m-%d %H:%M:%S", errors="coerce").dt.normalize()
    data["Occupied seats"] = pd.to_numeric(data["max_occupied_seats"], errors="coerce")
    data = data.dropna(subset=["Date", "Occupied seats"])
    data = data.loc[data["location"].isin(HISTORY_CAPACITY) & data["Occupied seats"].ge(0)].copy()
    data["Study area"] = data["location"].replace(AREA_NAMES)
    return data.groupby(["Date", "Study area"], as_index=False)["Occupied seats"].max()


def show_occupancy_history(st):
    from calendar import month_name
    from datetime import date

    st.subheader("Measured occupancy history")
    st.caption("Historical measurements by study area, not individual classrooms or app bookings.")
    try:
        data = st.cache_data(load_occupancy_history)(SOURCE)
    except (OSError, ValueError, sqlite3.Error) as exc:
        st.warning(f"Occupancy history is unavailable: {exc}")
        return
    except Exception:
        st.warning("Occupancy history could not be read.")
        return
    if data.empty:
        st.info("No valid occupancy measurements were found.")
        return
    years = sorted(data["Date"].dt.year.unique(), reverse=True)
    year_col, month_col, week_col = st.columns(3)
    year = year_col.selectbox("Year", years)
    data = data.loc[data["Date"].dt.year.eq(year)]
    month = month_col.selectbox("Month", [0, *sorted(data["Date"].dt.month.unique())],
                                format_func=lambda m: month_name[m] if m else "All months")
    if month:
        data = data.loc[data["Date"].dt.month.eq(month)]
    iso = data["Date"].dt.isocalendar()
    weeks = [(int(y), int(w)) for y, w in sorted(set(zip(iso.year, iso.week)))]
    week = week_col.selectbox(
        "Week", [None, *weeks],
        format_func=lambda w: f"{date.fromisocalendar(*w, 1):%d %b %Y} (Mon)" if w else "All weeks",
    )
    if week:
        data = data.loc[iso.year.eq(week[0]) & iso.week.eq(week[1])]
    areas = sorted(data["Study area"].unique())
    chosen = st.multiselect("Study areas", areas, default=areas[:5])
    if not chosen:
        st.info("Select at least one study area.")
        return
    data = data.loc[data["Study area"].isin(chosen)].copy()
    if not month and not week:
        data["Date"] = data["Date"] - data["Date"].dt.dayofweek.map(lambda d: timedelta(days=d))
        data = data.groupby(["Date", "Study area"], as_index=False)["Occupied seats"].mean()
        st.markdown("**Weekly average of daily peak occupied seats**")
    else:
        st.markdown("**Daily peak occupied seats**")
    data["Capacity basis"] = data["Study area"].map({
        AREA_NAMES.get(area, area): seats for area, seats in HISTORY_CAPACITY.items()
    })
    data["Occupancy (%)"] = 100 * data["Occupied seats"] / data["Capacity basis"]
    data["Chart (%)"] = data["Occupancy (%)"].clip(upper=100)
    levels = sorted(data["Study area"].unique())
    st.vega_lite_chart(data, {
        "mark": {"type": "line", "point": {"filled": True, "size": 48}},
        "encoding": {
            "x": {"field": "Date", "type": "temporal", "title": "Date"},
            "y": {"field": "Chart (%)", "type": "quantitative", "title": "Occupancy (%)",
                  "scale": {"domain": [0, 100]}, "axis": {"values": [0, 20, 40, 60, 80, 100]}},
            "color": {"field": "Study area", "type": "nominal",
                      "scale": {"domain": levels, "range": CHART_COLORS[:len(levels)]},
                      "legend": {"orient": "bottom"}},
            "tooltip": [
                {"field": "Date", "type": "temporal", "format": "%d.%m.%Y"},
                {"field": "Study area", "type": "nominal"},
                {"field": "Occupancy (%)", "type": "quantitative", "format": ".1f"},
                {"field": "Occupied seats", "type": "quantitative", "format": ".1f"},
                {"field": "Capacity basis", "type": "quantitative", "format": ".0f"},
            ],
        },
    })
    st.caption("Library percentages use bookable seats; other areas use historical peak counts as a proxy. "
               "Values above 100% are shown at the chart ceiling; hover for the uncapped value.")
    st.caption("Missing measurements are not filled with zeros. Weekly averages use recorded days only.")


def show_forecast(st):
    st.subheader("Occupancy forecast")
    st.caption("Zeina's ML model estimates daily occupancy in existing study areas. This is not live occupancy.")
    day = st.date_input("Forecast date", value=campus_now().date())
    if day is None:
        return

    @st.cache_data(show_spinner=False, max_entries=128)
    def forecast(day_iso):
        from ml_model import forecast_day
        return forecast_day(day_iso)

    try:
        prediction = forecast(day.isoformat())
        prediction = prediction.loc[prediction["space"].astype(str).str.strip().str.casefold().ne("gym")]
        table = prediction[["space", "predicted seats", "capacity", "% full"]].rename(columns={
            "space": "Study area", "predicted seats": "Estimated occupied seats",
            "capacity": "Capacity", "% full": "Occupancy (%)",
        }).sort_values("Occupancy (%)", ascending=False)
        table["Study area"] = table["Study area"].replace(AREA_NAMES)
        st.markdown(forecast_bars(table), unsafe_allow_html=True)
        with st.expander("Forecast data table"):
            st.dataframe(table, hide_index=True)
        if st.checkbox("Show seven-day outlook"):
            days = [day + timedelta(days=i) for i in range(7)]
            trends = {d: forecast(d.isoformat()).set_index("space")["% full"] for d in days}
            import pandas as pd
            timeline = pd.DataFrame.from_dict(trends, orient="index")
            timeline = timeline.loc[:, [str(col).strip().casefold() != "gym" for col in timeline.columns]]
            timeline = timeline.rename(columns=AREA_NAMES)
            timeline.index = pd.to_datetime(timeline.index)
            st.markdown("**Occupancy percentage · next seven days**")
            st.markdown(heatmap(timeline), unsafe_allow_html=True)
            st.caption("Darker cells indicate higher forecast occupancy. Scroll sideways on mobile.")
    except Exception as exc:
        st.warning(f"The forecast could not be loaded: {exc}")


def forecast_bars(table):
    rows = list(table.itertuples(index=False, name=None))
    scale = max([100] + [float(pct) for _, _, _, pct in rows])
    bars = []
    for area, occupied, capacity, pct in rows:
        width = min(100, max(0, float(pct) / scale * 100))
        tone = " high" if pct >= 85 else ""
        bars.append(
            f'<div><div class="sc-label"><strong>{escape(str(area))}</strong>'
            f'<span>{occupied:.0f} of {capacity:.0f} seats · {pct:.0f} %</span></div>'
            f'<div class="sc-track" aria-hidden="true">'
            f'<div class="sc-fill{tone}" style="width:{width:.3f}%"></div></div></div>'
        )
    return ('<div class="sc-panel sc-bars">' + "".join(bars)
            + f'<small>Scale: 0–{scale:.0f} % · Dark green at or above 85 %</small></div>')


def heatmap(timeline):
    from math import isfinite

    days = "".join(f'<th scope="col">{day:%d.%m.}</th>' for day in timeline.index)
    rows = []
    for area in timeline.columns:
        cells = []
        for value in timeline[area]:
            if not isfinite(float(value)):
                cells.append("<td>–</td>")
                continue
            light = 96 - 63 * min(100, max(0, value)) / 100
            ink = "#fff" if light < 50 else "#142f25"
            cells.append(f'<td style="background:hsl(150,45%,{light:.1f}%);color:{ink}">{value:.0f} %</td>')
        rows.append(f'<tr><th scope="row">{escape(str(area))}</th>{"".join(cells)}</tr>')
    return (f'<div class="sc-panel sc-heat"><table aria-label="Seven-day forecast">'
            f'<thead><tr><th scope="col">Study area</th>{days}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def main():
    import streamlit as st

    st.set_page_config(page_title="StudyCrowd | Study space", page_icon="📚")
    st.markdown(STYLE, unsafe_allow_html=True)
    if "study_crowd_page" not in st.session_state:
        st.session_state.study_crowd_page = "booking"
    _, menu = st.columns([4, 1])
    with menu:
        with st.popover("⋯ Menu"):
            if st.button("Book a study space"):
                st.session_state.study_crowd_page = "booking"
                st.rerun()
            if st.button("Admin access"):
                st.session_state.study_crowd_page = "admin"
                st.rerun()
            if st.session_state.get("study_crowd_admin_ok") and st.button("Sign out"):
                st.session_state.study_crowd_admin_ok = False
                st.session_state.study_crowd_page = "booking"
                st.rerun()
    if st.session_state.study_crowd_page == "admin":
        show_admin(st)
    else:
        show_booking(st)


if __name__ == "__main__":
    main()
