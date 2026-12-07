# This module was developed with ChatGPT (OpenAI) using the team's requirements
# and room capacity data. The team supplied the allocation and reporting rules.
"""StudyCrowd: room priorities, time slots, bookings and full reports."""

# Standard-library tools for SQLite transactions, campus dates and reporting timestamps.
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import sqlite3
from time import time as timestamp

# Business rules only: eligibility and building/floor order. Room IDs and capacities
# are loaded from Alina's database, not duplicated here.
FLOOR_PRIORITY = (
    ("01", "3. OG"), ("01", "2. OG"), ("01", "1. OG"),
    ("01", "1. UG"), ("01", "2. UG"), ("09", "1. OG"),
    ("23", "2. OG"), ("23", "1. OG"), ("23", "EG"),
    ("22", "1. OG"), ("22", "EG"),
)


def room_configuration(rows):
    """Build eligible room capacities and priority from database rows."""
    # Smaller rank values are served first; negative capacity sorts larger rooms first.
    rank = {floor: i for i, floor in enumerate(FLOOR_PRIORITY)}
    selected = []
    for room, building, floor, seats in rows:
        if (building, floor) not in rank or not seats:
            continue
        capacity = int(seats)
        if capacity > 0:
            selected.append((rank[(building, floor)], -capacity, room))
    # Sort by floor priority, descending capacity and finally room identifier.
    selected.sort()
    return {room: -negative for _, negative, room in selected}, tuple(
        room for _, _, room in selected
    )
# Reporting policy: three distinct reports within 30 minutes, with a two-hour block.
REPORT_WINDOW = 30 * 60
BLOCK_DURATION = 2 * 60 * 60
# Global time-selection limits; the UI also checks actual building opening hours.
OPEN_HOUR = 7
CLOSE_HOUR = 20
MINUTES = (0, 15, 30, 45)
# Allow bookings today and up to three calendar days in advance.
BOOKING_DAYS_AHEAD = 3


def booking_days(today):
    """Today plus the next three calendar days (inclusive)."""
    return tuple(today + timedelta(days=i) for i in range(BOOKING_DAYS_AHEAD + 1))


def campus_today():
    """Use Swiss local time, independent of the server's time zone."""
    return datetime.now(ZoneInfo("Europe/Zurich")).date()


def candidates_for(rooms, events, start, end, priority):
    """Exclude any room with a timetable event overlapping the requested interval."""
    # Half-open intervals: a class ending exactly at the requested start is not a conflict.
    busy = {room for room, a, b in events if a < end and b > start}
    return [room for room in priority if room in rooms and room not in busy]


@contextmanager
def transaction(state):
    """Keep booking writes atomic, and upgrade existing databases without deleting records."""
    with closing(sqlite3.connect(state, timeout=10)) as conn, conn:
        # Initialise persistent tables if missing; existing rows are not overwritten.
        # Assignments store one seat per user and quarter; confirmations store whole bookings.
        # Reports and blocks track full-room feedback; searches and booking times power admin statistics.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS demo_assignments (
                slot TEXT, user_id TEXT, room TEXT,
                PRIMARY KEY (slot, user_id)
            );
            CREATE TABLE IF NOT EXISTS demo_reports (
                slot TEXT, user_id TEXT, room TEXT, reported_at REAL,
                PRIMARY KEY (slot, user_id, room)
            );
            CREATE TABLE IF NOT EXISTS demo_confirmations (
                first_slot TEXT, last_slot TEXT, user_id TEXT, room TEXT,
                PRIMARY KEY (first_slot, last_slot, user_id)
            );
            CREATE TABLE IF NOT EXISTS demo_blocks (
                slot TEXT, room TEXT, until_at REAL,
                PRIMARY KEY (slot, room)
            );
            CREATE TABLE IF NOT EXISTS demo_searches (
                day TEXT, user_id TEXT,
                PRIMARY KEY (day, user_id)
            );
            CREATE TABLE IF NOT EXISTS demo_booking_times (
                first_slot TEXT, last_slot TEXT, user_id TEXT, created_at TEXT,
                PRIMARY KEY (first_slot, last_slot, user_id)
            );
        """)
        # Lock before reading counts: concurrent clicks cannot take the same last seat.
        conn.execute("BEGIN IMMEDIATE")
        # The connection context commits successful work or rolls back on an exception.
        yield conn


# Return the room assigned to one user during a specific quarter, or None.
def current_room(conn, slot, user):
    row = conn.execute(
        "SELECT room FROM demo_assignments WHERE slot = ? AND user_id = ?",
        (slot, user),
    ).fetchone()
    return row[0] if row else None


# Look up the room for the exact original start and last quarter of a booking.
def confirmation(conn, slots, user):
    row = conn.execute(
        "SELECT room FROM demo_confirmations WHERE first_slot = ? AND last_slot = ? AND user_id = ?",
        (slots[0], slots[-1], user),
    ).fetchone()
    return row[0] if row else None


# Count reserved seats per room for one quarter (not measured physical occupancy).
def room_counts(conn, slot):
    return dict(conn.execute(
        "SELECT room, COUNT(*) FROM demo_assignments WHERE slot = ? GROUP BY room", (slot,)
    ))


# Return rooms that have an unexpired block in any requested quarter.
def active_blocks(conn, slots, now):
    return {room for slot in slots for room, in conn.execute(
        "SELECT room FROM demo_blocks WHERE slot = ? AND until_at > ?", (slot, now)
    )}


def assign(state, slots, user, candidates, capacities):
    """Try rooms in priority order and reserve all requested quarters in one transaction."""
    with transaction(state) as conn:
        day = datetime.fromisoformat(slots[0]).date()
        # Recheck at write time so even a browser left open overnight cannot book an old date.
        if day not in booking_days(campus_today()) or any(
            datetime.fromisoformat(slot).date() != day for slot in slots
        ):
            raise ValueError("Choose a date from today to three days ahead.")
        # Count distinct browser sessions searching for this study date, including failed searches.
        conn.execute("INSERT OR IGNORE INTO demo_searches VALUES (?, ?)", (day.isoformat(), user))
        # Repeated clicks on the same interval reuse the existing confirmation.
        existing = confirmation(conn, slots, user)
        if existing:
            return existing
        # Reject overlapping bookings by the same session, even for a different room.
        if any(current_room(conn, slot, user) for slot in slots):
            raise ValueError("You already have a booking for part of this time window.")
        # Check availability for every quarter, not just the start of the booking.
        blocked = active_blocks(conn, slots, timestamp())
        counts = [room_counts(conn, slot) for slot in slots]
        # Use first-fit allocation in the predetermined order; skip full or blocked rooms.
        for room in candidates:
            capacity = capacities.get(room)
            if capacity is None or room in blocked or any(c.get(room, 0) >= capacity for c in counts):
                continue
            # Reserve all quarters and store one confirmation for the complete interval.
            conn.executemany("INSERT INTO demo_assignments VALUES (?, ?, ?)",
                             [(slot, user, room) for slot in slots])
            conn.execute("INSERT INTO demo_confirmations VALUES (?, ?, ?, ?)",
                         (slots[0], slots[-1], user, room))
            # Store creation time separately, preserving compatibility with older versions.
            conn.execute("INSERT INTO demo_booking_times VALUES (?, ?, ?, ?)",
                         (slots[0], slots[-1], user, datetime.now(timezone.utc).isoformat()))
            return room
    return None


def meets_report_threshold(conn, slot, room, capacities):
    """A room can receive full reports only after one third of seats are assigned."""
    capacity = capacities.get(room)
    # Include recent reporters who have just been moved, otherwise the first
    # relocation would lower the count and prevent the next two reports.
    count = conn.execute(
        "SELECT COUNT(*) FROM (SELECT user_id FROM demo_assignments WHERE slot = ? AND room = ? "
        "UNION SELECT user_id FROM demo_reports WHERE slot = ? AND room = ? AND reported_at >= ?)",
        (slot, room, slot, room, timestamp() - REPORT_WINDOW),
    ).fetchone()[0]
    # Floor division rounds the one-third threshold down as agreed by the team.
    return capacity is not None and count >= capacity // 3


def report_full(state, slot, user, expected_room, capacities, slots, candidates):
    """Record a full report and move the reporter to an available alternative atomically."""
    with transaction(state) as conn:
        # Revalidate the displayed room and threshold on the server before accepting feedback.
        room = current_room(conn, slot, user)
        now = timestamp()
        if (not room or room != expected_room
                or not meets_report_threshold(conn, slot, room, capacities)
                or room in active_blocks(conn, (slot,), now)):
            return False, False, None
        # Verify that the user still owns every quarter of the displayed booking.
        if confirmation(conn, slots, user) != room or any(current_room(conn, s, user) != room for s in slots):
            return False, False, None
        # The database primary key prevents repeat reports by the same session and quarter.
        new = conn.execute(
            "INSERT OR IGNORE INTO demo_reports VALUES (?, ?, ?, ?)",
            (slot, user, room, now),
        ).rowcount
        if not new:
            return False, False, None
        # Count only reports for this room and quarter inside the rolling time window.
        count = conn.execute(
            "SELECT COUNT(*) FROM demo_reports WHERE slot = ? AND room = ? AND reported_at >= ?",
            (slot, room, now - REPORT_WINDOW),
        ).fetchone()[0]
        confirmed = bool(new and count >= 3)
        # Only the third qualifying report (or later) activates a block.
        if confirmed:
            conn.execute("INSERT OR REPLACE INTO demo_blocks VALUES (?, ?, ?)",
                         (slot, room, now + BLOCK_DURATION))
            # Extend the block to the subsequent seven quarters, preserving longer existing blocks.
            start = datetime.fromisoformat(slot)
            conn.executemany(
                "INSERT INTO demo_blocks VALUES (?, ?, ?) "
                "ON CONFLICT(slot, room) DO UPDATE SET until_at = MAX(until_at, excluded.until_at)",
                [((start + timedelta(minutes=i)).isoformat(), room, now + BLOCK_DURATION)
                 for i in range(15, 120, 15)],
            )
        # Find a different room for the original booking interval. Keep the original
        # reservation if no alternative is available; never create a duplicate booking.
        blocked = active_blocks(conn, slots, now)
        # Exclude rooms already reported by this user within the original booking interval.
        avoided = {r for s in slots for r, in conn.execute(
            "SELECT room FROM demo_reports WHERE slot = ? AND user_id = ?", (s, user)
        )}
        counts = [room_counts(conn, s) for s in slots]
        # Search the same priority-ordered candidates for a seat in every original quarter.
        for alternative in candidates:
            capacity = capacities.get(alternative)
            if (alternative == room or alternative in avoided or alternative in blocked
                    or capacity is None or any(c.get(alternative, 0) >= capacity for c in counts)):
                continue
            # Move existing records rather than adding a second booking; keep creation time.
            conn.executemany("UPDATE demo_assignments SET room = ? WHERE slot = ? AND user_id = ?",
                             [(alternative, s, user) for s in slots])
            conn.execute("UPDATE demo_confirmations SET room = ? WHERE first_slot = ? AND last_slot = ? AND user_id = ?",
                         (alternative, slots[0], slots[-1], user))
            return True, confirmed, alternative
        # The report is accepted even if no alternative exists; leave the original booking intact.
        return True, confirmed, None


def quarter_slots(start, end):
    """Represent the requested interval as 15-minute slots, excluding the end."""
    # Validate ordering, same-day booking, quarter-hour increments and global time limits.
    if not start < end or start.date() != end.date():
        raise ValueError("The end time must be later than the start time.")
    if any(t.minute not in MINUTES or t.second or t.microsecond for t in (start, end)):
        raise ValueError("Choose times in 15-minute increments.")
    if start.time() < time(OPEN_HOUR) or end.time() > time(CLOSE_HOUR):
        raise ValueError("Choose a time between 07:00 and 20:00.")
    # ISO strings sort chronologically and serve as database keys for each quarter.
    return tuple((start + timedelta(minutes=i)).isoformat()
                 for i in range(0, int((end - start).total_seconds() // 60), 15))


# Select the current quarter if it belongs to the booking, otherwise use its first quarter.
def report_slot(slots, now):
    quarter = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    candidate = quarter.isoformat()
    # For a demo booking outside the current time use its first quarter.
    return candidate if candidate in slots else slots[0]


# Read overall booking totals, report counts and distinct currently blocked rooms.
def admin_stats(path, now):
    # A fresh installation has no saved booking activity yet.
    if not path.is_file():
        return 0, 0, 0, {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        bookings = dict(conn.execute(
            "SELECT room, COUNT(*) FROM demo_confirmations GROUP BY room ORDER BY COUNT(*) DESC, room"
        ))
        reports = conn.execute("SELECT COUNT(*) FROM demo_reports").fetchone()[0]
        blocked = conn.execute(
            "SELECT COUNT(DISTINCT room) FROM demo_blocks WHERE until_at > ?", (now,)
        ).fetchone()[0]
    return sum(bookings.values()), reports, blocked, bookings


def daily_booking_stats(path, days):
    """Return unique search sessions, room peak simultaneous reservations, and booking details."""
    result = {}
    with transaction(path) as conn:
        for day in days:
            day_text = day.isoformat()
            start = day_text + "T00:00:00"
            end = (day + timedelta(days=1)).isoformat() + "T00:00:00"
            # Include older successful bookings even if the search log did not exist yet.
            searchers = conn.execute(
                "SELECT COUNT(*) FROM (SELECT user_id FROM demo_searches WHERE day = ? "
                "UNION SELECT user_id FROM demo_confirmations WHERE first_slot >= ? AND first_slot < ?)",
                (day_text, start, end),
            ).fetchone()[0]
            # Join each confirmed interval to its creation timestamp; older rows may lack one.
            bookings = conn.execute(
                "SELECT c.room, c.first_slot, c.last_slot, t.created_at FROM demo_confirmations c "
                "LEFT JOIN demo_booking_times t USING (first_slot, last_slot, user_id) "
                "WHERE c.first_slot >= ? AND c.first_slot < ? ORDER BY c.room, c.first_slot, t.created_at",
                (start, end),
            ).fetchall()
            # A room can be reused during the day. Peak concurrent bookings, not the daily
            # sum, is comparable with physical seat capacity.
            peaks = dict(conn.execute(
                "SELECT room, MAX(n) FROM (SELECT room, slot, COUNT(*) AS n "
                "FROM demo_assignments WHERE slot >= ? AND slot < ? GROUP BY room, slot) GROUP BY room",
                (start, end),
            ))
            # Group individual booking records by room for the expandable admin view.
            grouped = {}
            for room, first, last, created in bookings:
                grouped.setdefault(room, []).append((first, last, created))
            result[day] = {"searchers": searchers, "bookings": len(bookings),
                           "rooms": grouped, "peaks": peaks}
    return result
