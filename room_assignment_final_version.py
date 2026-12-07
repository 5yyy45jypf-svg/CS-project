# This application file was generated and developed with ChatGPT (OpenAI),
# based on the team's requirements, feedback and supplied data.
# The timetable database and ML model are the original team contributions.
"""StudyCrowd demo: read the HS26 timetable and share demo bookings via SQLite."""

# Standard-library helpers for database connections, dates, PDF buffers and session IDs.
from contextlib import closing
from datetime import datetime, time, timedelta
from html import escape
from io import BytesIO
from zoneinfo import ZoneInfo
from pathlib import Path
import re
from hmac import compare_digest
import sqlite3
from time import time as timestamp
from uuid import uuid4

# Import the allocation engine so the interface does not duplicate booking rules.
from studycrowd_assignment_final_version import (
    CLOSE_HOUR, MINUTES, OPEN_HOUR, active_blocks, admin_stats, assign,
    candidates_for, confirmation, current_room, meets_report_threshold,
    quarter_slots, report_full, report_slot, transaction, booking_days,
    campus_today, daily_booking_stats, room_configuration,
)

# Source timetable is read-only; booking records live in a separate database.
BASE = Path(__file__).resolve().parent
SOURCE = BASE / "study_spots.db"
STATE = BASE / "room_assignment_v8_state.db"

# Fixed password for the local classroom prototype only.
# For public deployment, use a server-side secret instead of a hardcoded password.
ADMIN_PASSWORD = "Group4.4"

# Translate database labels for the English interface without editing the source data.
BUILDING_NAMES = {
    "Hauptgebäude": "Main Building", "Aula": "Auditorium", "Mensa": "Cafeteria",
    "Bibliotheksgebäude": "Library Building", "Pavillon": "Pavilion",
    "Gatterstrasse 3, Sprachenzentrum": "Gatterstrasse 3, Language Centre",
    "Zentrales Institutsgebäude (ZIG)": "Central Institute Building (ZIG)",
    "Lehrprovisorium hinter Sporthalle": "Temporary teaching building behind the sports hall",
    "Rosenbergstrasse 20-22, Haus Washington": "Rosenbergstrasse 20–22, Washington House",
}
# Map historical occupancy area codes to readable names used by the charts.
AREA_NAMES = {
    "01_2. OG": "Main Building, 2nd floor", "01_3. OG": "Main Building, 3rd floor",
    "BIB_EG": "Library, ground floor", "BIB_OG": "Library, upper floor",
}
# HSG-inspired palette shared by the historical chart series.
CHART_COLORS = ["#00802F", "#06375B", "#557882", "#0A5E2D", "#73A5AF", "#6F706F"]


# Standardise room identifiers so timetable and capacity records can be matched.
# The special case corrects the missing hyphen in one source room code.
def normalize_room(room):
    code = room.strip().upper()
    return "01-U126" if code == "01U126" else code


def load_timetable(source):
    """Read the team's room data and normalise event times and room identifiers."""
    # Open the timetable in read-only mode to protect the original database.
    uri = source.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rooms = {
            normalize_room(name): building
            for name, building in conn.execute("SELECT room, building_name FROM rooms")
            if name and name.strip()
        }
        # Read the scheduled teaching events once; later checks use the date index.
        events = list(conn.execute("SELECT Raum, Von, Bis FROM events_hs26"))

    # Index events by date so a booking only needs to inspect that day's timetable.
    by_day = {}
    for raw_room, raw_start, raw_end in events:
        # Also recognises a listed room number followed by a room label.
        codes = {normalize_room(code) for code in re.findall(
            r"\b(?:[A-Z0-9]+-[A-Z0-9]+|01U126)\b", (raw_room or "").upper()
        )}
        # Parse the timetable's original day-month-year timestamp format.
        try:
            start = datetime.strptime(raw_start, "%d.%m.%Y %H:%M:%S")
            end = datetime.strptime(raw_end, "%d.%m.%Y %H:%M:%S")
        except (TypeError, ValueError):
            if codes & rooms.keys():
                raise ValueError(f"Invalid event time for {raw_room}: {raw_start} / {raw_end}")
            continue
        # Reject invalid intervals for known rooms rather than silently allocating them.
        if end <= start:
            if codes & rooms.keys():
                raise ValueError(f"Invalid event interval for {raw_room}.")
            continue
        # Store only room codes that exist in the room table.
        by_day.setdefault(start.date(), []).extend(
            (code, start, end) for code in codes & rooms.keys()
        )
        if end.date() != start.date():
            by_day.setdefault(end.date(), []).extend(
                (code, start, end) for code in codes & rooms.keys()
            )
    return rooms, by_day


def load_building_rules(source):
    """Read opening hours, closures and capacities from Alina's updated database."""
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        # Join room metadata to measured seat capacities; tolerate missing hyphens.
        buildings = {normalize_room(room): building for room, building in
                     conn.execute("SELECT room, building_no FROM rooms")}
        rows = [(normalize_room(room), building, floor, seats)
                for room, building, floor, seats in conn.execute(
                    "SELECT r.room, r.building_no, r.floor, c.seats FROM rooms r "
                    "JOIN room_capacities c ON REPLACE(r.room, '-', '') = REPLACE(c.room, '-', '')"
                )]
        # Opening-hour periods and exceptional closures are maintained in the source DB.
        hours = conn.execute(
            "SELECT building_no, start_date, end_date, weekday, open_time, close_time FROM opening_hours"
        ).fetchall()
        closures = conn.execute("SELECT building_no, start_date, end_date FROM closures").fetchall()
    # Let the allocation module apply the team's eligibility and priority rules.
    capacities, priority = room_configuration(rows)
    return buildings, hours, closures, capacities, priority


def open_candidates(candidates, start, end, rules):
    """Keep only rooms whose buildings are open for the entire booking interval."""
    buildings, hours, closures, _, _ = rules
    day = start.date().isoformat()
    # Closure dates are inclusive and override ordinary opening hours.
    closed = {building for building, first, last in closures if first <= day <= last}
    # Require a single opening-hours record covering the entire requested interval.
    available = {building for building, first, last, weekday, opens, closes in hours
                 if first <= day <= last and int(weekday) == start.weekday()
                 and time.fromisoformat(opens) <= start.time()
                 and end.time() <= time.fromisoformat(closes)}
    return [room for room in candidates if buildings.get(room) in available
            and buildings.get(room) not in closed]


# Return campus-local wall-clock time for comparisons with timetable timestamps.
def campus_now():
    try:
        return datetime.now(ZoneInfo("Europe/Zurich")).replace(tzinfo=None)
    except KeyError:
        # Windows may use the already configured local campus time without tzdata.
        return datetime.now()


def confirmation_pdf(room, building, start, end):
    """Generate the booking confirmation in memory without writing a temporary PDF."""
    from reportlab.lib.colors import HexColor, white
    from reportlab.lib.pagesizes import A5
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from reportlab.pdfgen.canvas import Canvas

    # Render the PDF into a memory buffer for Streamlit's download button.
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
    # Write the room details and advance the vertical position after each field.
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
    # Clarify the limits of the prototype's booking confirmation.
    note = Paragraph(
        "This confirms your allocation in StudyCrowd. "
        "It is not official room authorisation and does not guarantee a seat on site.",
        ParagraphStyle("Note", fontName="Helvetica", fontSize=9, leading=13,
                       textColor=HexColor("#40554b")),
    )
    _, h = note.wrap(width - 64, height)
    note.drawOn(canvas, 32, y - h)
    # Finalise the page and PDF before returning its binary contents.
    canvas.showPage()
    canvas.save()
    return output.getvalue()


def time_picker(st, label, default_hour, latest_hour):
    """Restrict times to the university's opening hours and quarter-hour increments."""
    st.markdown(f"**{label}**")
    # Use separate selectors for hours and minutes; 20:00 is the last possible end.
    hours, minutes = st.columns(2)
    with hours:
        hour = st.selectbox(f"{label}: Hour", list(range(OPEN_HOUR, latest_hour + 1)),
                            index=default_hour - OPEN_HOUR,
                            format_func=lambda value: f"{value:02d}")
    with minutes:
        minute = st.selectbox(f"{label}: Minute", MINUTES if hour < CLOSE_HOUR else (0,),
                              format_func=lambda value: f"{value:02d}")
    return time(hour, minute)


# HSG-inspired styling; the application remains a student prototype.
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


# Render the shared header; escape text before inserting it into HTML.
def banner(st, label, title, subtitle):
    st.markdown(
        f'<section class="sc-banner"><div class="sc-eyebrow">{escape(label)}</div>'
        f'<h1>{escape(title)}</h1><p>{escape(subtitle)}</p></section>',
        unsafe_allow_html=True,
    )


def show_booking(st):
    """Student workflow: select an interval, allocate a seat, download the confirmation."""
    banner(st, "StudyCrowd · Campus St.Gallen", "Your study space.",
           "Choose a date and time. We look for a room available throughout your booking.")
    st.subheader("When would you like to study?")

    # Load cached timetable data and current building rules; stop safely on data errors.
    try:
        rooms, by_day = st.cache_data(load_timetable)(SOURCE)
        rules = load_building_rules(SOURCE)
        if not by_day:
            st.error("No timetable data is available.")
            return
    except (OSError, sqlite3.Error, ValueError):
        st.error("The timetable is currently unavailable.")
        return

    # Only dates covered by the timetable and within the allowed window are bookable.
    today = campus_today()
    dates = [day for day in booking_days(today) if day in by_day]
    st.caption("Bookings are available from today through three calendar days ahead.")
    if not dates:
        st.info("No timetable data is available within the booking window.")
        return
    day = st.selectbox("Date", dates,
                       format_func=lambda d: d.strftime("%d.%m.%Y"))
    # Collect start and end times, then validate and split the interval into quarters.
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

    # Filter out timetable conflicts before the allocation module checks capacity.
    capacities, priority = rules[3:]
    candidates = open_candidates(candidates_for(rooms, by_day[day], start, end, priority), start, end, rules)
    # This anonymous session ID is a prototype identity, not a verified HSG login.
    if "study_crowd_user_v4" not in st.session_state:
        st.session_state.study_crowd_user_v4 = uuid4().hex
    user = st.session_state.study_crowd_user_v4
    # Read the current user's booking and determine whether the report button is allowed.
    try:
        slot = report_slot(slots, campus_now())
        with transaction(STATE) as conn:
            room = confirmation(conn, slots, user)
            # Prevent a second reservation that overlaps an existing booking.
            overlap = any(current_room(conn, s, user) for s in slots)
            blocked = room in active_blocks(conn, slots, timestamp()) if room else False
            # The server checks the threshold again when a full report is submitted.
            can_report = bool(room and meets_report_threshold(conn, slot, room, capacities)
                              and room not in active_blocks(conn, (slot,), timestamp())
                              and not conn.execute(
                 "SELECT 1 FROM demo_reports WHERE slot = ? AND user_id = ? AND room = ?",
                 (slot, user, room),
            ).fetchone())
        # Display a one-time notification after a successful report and page rerun.
        notice = st.session_state.pop("study_crowd_notice_v4", None)
        if notice:
            st.success(notice)
        # Without a confirmation, offer allocation; otherwise show the booked room.
        if not room:
            if overlap:
                st.info("You already have a booking for part of this time window.")
            if st.button("Find a study space", type="primary", disabled=overlap):
                if assign(STATE, slots, user, candidates, capacities):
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
            # Generate a fresh PDF from the current room, including after reassignment.
            try:
                st.download_button("Download PDF confirmation",
                                   data=confirmation_pdf(room, building, start, end),
                                   file_name=f"StudyCrowd_{room}_{day:%Y-%m-%d}_{start:%H%M}.pdf",
                                   mime="application/pdf")
            except ImportError:
                st.warning("The PDF download is currently unavailable.")
            if blocked:
                st.warning("The room has been temporarily reported as full.")
            # Submit the report to the engine, which can move the user to another room.
            if can_report and st.button("Report room as full", key=f"report_{slot}_{room}"):
                accepted, _, alternative = report_full(STATE, slot, user, room, capacities, slots, candidates)
                if accepted:
                    if alternative:
                        st.session_state.study_crowd_notice_v4 = f"Thank you for your report. Your new room is {alternative}."
                    else:
                        st.session_state.study_crowd_notice_v4 = "Report saved, but no alternative room is available. Your original reservation has been retained."
                    # Reload the display from the saved database state.
                    st.rerun()
                st.info("Your report cannot be submitted right now.")
    except (OSError, sqlite3.Error):
        st.error("Room allocation is currently unavailable. Please try again.")
    except ValueError as exc:
        st.info(str(exc))

    st.caption("Prototype: allocation is based on timetable data and is not official room authorisation.")



# Compare non-empty configured credentials using a timing-resistant comparison.
def password_matches(entered, expected):
    return bool(expected) and compare_digest(entered.encode("utf-8"), expected.encode("utf-8"))


def show_admin(st):
    """Protect the admin views with the configured prototype password."""
    banner(st, "StudyCrowd · Administration", "Admin area",
           "View bookings, room-full reports, occupancy history and forecasts.")
    # Use the fixed demo password so no terminal setup is required.
    expected = ADMIN_PASSWORD
    if not expected:
        st.warning("Admin access has not been configured on this server.")
        return
    # Stop unauthenticated sessions before displaying any admin content.
    if not st.session_state.get("study_crowd_admin_ok", False):
        with st.form("study_crowd_admin_login", clear_on_submit=True):
            entered = st.text_input("Admin password", type="password")
            if st.form_submit_button("Sign in", type="primary"):
                if password_matches(entered, expected):
                    st.session_state.study_crowd_admin_ok = True
                    st.rerun()
                st.error("Incorrect password.")
        return

    # Separate booking activity, measured history and ML predictions into three views.
    stats, history, forecast = st.tabs(["Bookings", "Occupancy history", "Occupancy forecast"])
    with stats:
        show_stats(st)
    with history:
        show_occupancy_history(st)
    with forecast:
        show_forecast(st)


def show_stats(st):
    """Show demand and room reservations for today and the three following days."""
    st.subheader("Booking statistics")
    st.caption("App records only, not measured occupancy. Visitors are counted by distinct browser session per study date.")
    try:
        capacities, priority = load_building_rules(SOURCE)[3:]
        days = booking_days(campus_today())
        # Retrieve per-date booking details and overall report/block totals.
        daily = daily_booking_stats(STATE, days)
        _, reports, blocked, _ = admin_stats(STATE, timestamp())
        left, right = st.columns(2)
        left.metric("Room-full reports (all dates)", reports)
        right.metric("Currently blocked rooms", blocked)
        st.caption("Peak reserved seats is the highest simultaneous reservation count on that date. "
                   "Total bookings may exceed capacity because seats can be reused.")
        # Each date has its own expandable summary with room-level details.
        for day in days:
            stats = daily[day]
            label = "Today" if day == days[0] else day.strftime("%A")
            with st.expander(f"{label}, {day:%d.%m.%Y} — {stats['searchers']} searchers (sessions) · {stats['bookings']} bookings"):
                if not stats["rooms"]:
                    st.info("No confirmed bookings for this date.")
                for room in sorted(stats["rooms"], key=lambda r: (priority.index(r) if r in priority else len(priority), r)):
                    capacity = capacities.get(room, "Unknown")
                    peak = stats["peaks"].get(room, 0)
                    # A second level of detail uses a checkbox instead of nested expanders.
                    details = stats["rooms"][room]
                    if st.checkbox(f"Room {room} — {peak}/{capacity} seats reserved at peak · {len(details)} bookings",
                                   key=f"details_{day.isoformat()}_{room}"):
                        rows = []
                        # Convert UTC creation times to Swiss time and restore the exclusive end.
                        for first, last, created in details:
                            booked_at = (datetime.fromisoformat(created).astimezone(ZoneInfo("Europe/Zurich"))
                                         .strftime("%d.%m.%Y %H:%M:%S") if created else "Not recorded (older booking)")
                            rows.append({"From": datetime.fromisoformat(first).strftime("%H:%M"),
                                         "To": (datetime.fromisoformat(last) + timedelta(minutes=15)).strftime("%H:%M"),
                                         "Booked at (Swiss time)": booked_at})
                        st.dataframe(rows, hide_index=True)
    except (sqlite3.Error, OSError, ValueError):
        st.warning("Booking statistics are currently unavailable.")



def load_occupancy_history(path):
    """Clean historical observations and preserve the distinction between areas and rooms."""
    import pandas as pd

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        data = pd.read_sql_query(
            "SELECT location, date, max_occupied_seats FROM occupancy", conn
        )
        areas = {row[0] for row in conn.execute("SELECT location FROM learning_space_buildings") if row[0] != "gym"}
        # Count distinct bookable library seats by floor in Alina's reservation records.
        library = dict(conn.execute(
            "SELECT Floor, COUNT(DISTINCT Location) FROM reservations "
            "WHERE Location IS NOT NULL AND TRIM(Location) != '' GROUP BY Floor"
        ))
    # Convert source values into dates and numeric counts; discard invalid observations.
    data["Date"] = pd.to_datetime(data["date"], format="%Y-%m-%d %H:%M:%S", errors="coerce").dt.normalize()
    data["Occupied seats"] = pd.to_numeric(data["max_occupied_seats"], errors="coerce")
    data = data.dropna(subset=["Date", "Occupied seats"])
    data = data.loc[data["location"].isin(areas) & data["Occupied seats"].ge(0)].copy()
    # Use historical maximum counts as a proxy where physical capacities are unavailable.
    capacities = data.groupby("location")["Occupied seats"].max().to_dict()
    # Prefer the number of distinct bookable library seats for each library floor.
    for area, suffix in (("BIB_EG", ".EG"), ("BIB_OG", ".OG")):
        capacity = sum(count for floor, count in library.items() if floor and floor.endswith(suffix))
        if capacity:
            capacities[area] = capacity
        else:
            capacities.pop(area, None)
    # Remove areas without a usable denominator and aggregate repeated daily measurements.
    data["Capacity basis"] = data["location"].map(capacities)
    data = data.loc[data["Capacity basis"].gt(0)]
    data["Study area"] = data["location"].replace(AREA_NAMES)
    return data.groupby(["Date", "Study area", "Capacity basis"], as_index=False)["Occupied seats"].max()


def show_occupancy_history(st):
    """Filter historical measurements and show the percentage plus raw counts on hover."""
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
    # Restrict each subsequent filter to dates available after the previous selection.
    years = sorted(data["Date"].dt.year.unique(), reverse=True)
    year_col, month_col, week_col = st.columns(3)
    year = year_col.selectbox("Year", years)
    data = data.loc[data["Date"].dt.year.eq(year)]
    month = month_col.selectbox("Month", [0, *sorted(data["Date"].dt.month.unique())],
                                format_func=lambda m: month_name[m] if m else "All months")
    if month:
        data = data.loc[data["Date"].dt.month.eq(month)]
    # Use ISO week-year and week number so weeks spanning New Year remain unambiguous.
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
    # A whole-year view averages recorded daily peaks by Monday-based week.
    if not month and not week:
        data["Date"] = data["Date"] - data["Date"].dt.dayofweek.map(lambda d: timedelta(days=d))
        data = data.groupby(["Date", "Study area", "Capacity basis"], as_index=False)["Occupied seats"].mean()
        st.markdown("**Weekly average of daily peak occupied seats**")
    else:
        st.markdown("**Daily peak occupied seats**")
    # Keep the original percentage for the tooltip; cap only the plotted position.
    data["Occupancy (%)"] = 100 * data["Occupied seats"] / data["Capacity basis"]
    data["Chart (%)"] = data["Occupancy (%)"].clip(upper=100)
    levels = sorted(data["Study area"].unique())
    # Draw a fixed 0–100% axis while keeping raw seats and true percentages in tooltips.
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
    """Call the original trained ML model; this view does not influence room assignment."""
    st.subheader("Occupancy forecast")
    st.caption("Zeina's ML model estimates daily occupancy in existing study areas. This is not live occupancy.")
    day = st.date_input("Forecast date", value=campus_now().date())
    if day is None:
        return

    # Cache predictions by date to avoid running the trained model on every UI interaction.
    @st.cache_data(show_spinner=False, max_entries=128)
    def forecast(day_iso):
        # Import Zeina's model only when the admin forecast is needed.
        from ml_model import forecast_day
        return forecast_day(day_iso)

    try:
        # Use the original model output; exclude the gym and rename fields for display.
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
        # Build a date-by-study-area prediction matrix for the optional weekly heatmap.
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


# Turn forecast rows into HTML bars; extend the scale if a prediction exceeds 100%.
def forecast_bars(table):
    rows = list(table.itertuples(index=False, name=None))
    scale = max([100] + [float(pct) for _, _, _, pct in rows])
    bars = []
    for area, occupied, capacity, pct in rows:
        width = min(100, max(0, float(pct) / scale * 100))
        # Apply a darker colour to occupancy at or above 85%.
        tone = " high" if pct >= 85 else ""
        bars.append(
            f'<div><div class="sc-label"><strong>{escape(str(area))}</strong>'
            f'<span>{occupied:.0f} of {capacity:.0f} seats · {pct:.0f} %</span></div>'
            f'<div class="sc-track" aria-hidden="true">'
            f'<div class="sc-fill{tone}" style="width:{width:.3f}%"></div></div></div>'
        )
    return ('<div class="sc-panel sc-bars">' + "".join(bars)
            + f'<small>Scale: 0–{scale:.0f} % · Dark green at or above 85 %</small></div>')


# Render a seven-day forecast matrix, using colour intensity to represent occupancy.
def heatmap(timeline):
    from math import isfinite

    days = "".join(f'<th scope="col">{day:%d.%m.}</th>' for day in timeline.index)
    rows = []
    for area in timeline.columns:
        cells = []
        for value in timeline[area]:
            # Show missing/non-finite predictions as a dash instead of inventing a value.
            if not isfinite(float(value)):
                cells.append("<td>–</td>")
                continue
            # Clamp only the colour intensity; retain the original percentage as text.
            light = 96 - 63 * min(100, max(0, value)) / 100
            ink = "#fff" if light < 50 else "#142f25"
            cells.append(f'<td style="background:hsl(150,45%,{light:.1f}%);color:{ink}">{value:.0f} %</td>')
        rows.append(f'<tr><th scope="row">{escape(str(area))}</th>{"".join(cells)}</tr>')
    return (f'<div class="sc-panel sc-heat"><table aria-label="Seven-day forecast">'
            f'<thead><tr><th scope="col">Study area</th>{days}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def main():
    """Configure Streamlit and route the student/admin menu."""
    import streamlit as st

    # Configure the browser tab and apply the custom stylesheet.
    st.set_page_config(page_title="StudyCrowd | Study space", page_icon="📚")
    st.markdown(STYLE, unsafe_allow_html=True)
    # Default to student booking and remember navigation across Streamlit reruns.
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
    # Route to the selected page; the admin function performs its own access check.
    if st.session_state.study_crowd_page == "admin":
        show_admin(st)
    else:
        show_booking(st)


# Start the interface only when this file is executed as the application entry point.
if __name__ == "__main__":
    main()
