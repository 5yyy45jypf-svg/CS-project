"""StudyCrowd: room priorities, time slots, bookings and full reports."""

from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta
import sqlite3
from time import time as timestamp

# Filled capacities from the team's workbook, limited to approved candidate floors.
# Each group is one floor; tuple order sets building/floor priority.
ROOM_FLOORS = (
    {"01-307": 48, "01-308": 32},
    {"01-206": 16, "01-207": 48, "01-208": 48},
    {"01-102": 32, "01-103": 20, "01-104": 32, "01-106": 50,
     "01-110": 40, "01-111": 80, "01-113": 32, "01-114": 32},
    {"01-U102": 48, "01-U103": 48, "01-U121": 64, "01-U123": 64,
     "01-U126": 32, "01-U127": 30, "01-U179": 48},
    {"01-U201": 64, "01-U203": 64, "01-U206": 48},
    {"09-110": 64, "09-112": 64, "09-114": 64},
    {"23-201": 48, "23-202": 48, "23-203": 48, "23-204": 48},
    {"23-101": 48, "23-102": 48, "23-103": 48, "23-104": 48},
    {"23-001": 96, "23-003": 96},
    {"22-101": 30, "22-104": 30, "22-107": 30},
    {"22-001": 30, "22-004": 30, "22-007": 30},
)
ROOM_CAPACITIES = {room: seats for floor in ROOM_FLOORS for room, seats in floor.items()}
ROOM_PRIORITY = tuple(
    room for floor in ROOM_FLOORS for room in sorted(floor, key=lambda r: (-floor[r], r))
)
REPORT_WINDOW = 15 * 60
BLOCK_DURATION = 2 * 60 * 60
OPEN_HOUR = 7
CLOSE_HOUR = 20
MINUTES = (0, 15, 30, 45)


def candidates_for(rooms, events, start, end):
    busy = {room for room, a, b in events if a < end and b > start}
    return [room for room in ROOM_PRIORITY if room in rooms and room not in busy]


@contextmanager
def transaction(state):
    with closing(sqlite3.connect(state, timeout=10)) as conn, conn:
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
        """)
        # Lock before reading counts: concurrent clicks cannot take the same last seat.
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def current_room(conn, slot, user):
    row = conn.execute(
        "SELECT room FROM demo_assignments WHERE slot = ? AND user_id = ?",
        (slot, user),
    ).fetchone()
    return row[0] if row else None


def confirmation(conn, slots, user):
    row = conn.execute(
        "SELECT room FROM demo_confirmations WHERE first_slot = ? AND last_slot = ? AND user_id = ?",
        (slots[0], slots[-1], user),
    ).fetchone()
    return row[0] if row else None


def room_counts(conn, slot):
    return dict(conn.execute(
        "SELECT room, COUNT(*) FROM demo_assignments WHERE slot = ? GROUP BY room", (slot,)
    ))


def active_blocks(conn, slots, now):
    return {room for slot in slots for room, in conn.execute(
        "SELECT room FROM demo_blocks WHERE slot = ? AND until_at > ?", (slot, now)
    )}


def assign(state, slots, user, candidates):
    with transaction(state) as conn:
        existing = confirmation(conn, slots, user)
        if existing:
            return existing
        if any(current_room(conn, slot, user) for slot in slots):
            raise ValueError("You already have a booking for part of this time window.")
        blocked = active_blocks(conn, slots, timestamp())
        counts = [room_counts(conn, slot) for slot in slots]
        for room in candidates:
            capacity = ROOM_CAPACITIES.get(room)
            if capacity is None or room in blocked or any(c.get(room, 0) >= capacity for c in counts):
                continue
            conn.executemany("INSERT INTO demo_assignments VALUES (?, ?, ?)",
                             [(slot, user, room) for slot in slots])
            conn.execute("INSERT INTO demo_confirmations VALUES (?, ?, ?, ?)",
                         (slots[0], slots[-1], user, room))
            return room
    return None


def meets_report_threshold(conn, slot, room):
    capacity = ROOM_CAPACITIES.get(room)
    return capacity is not None and room_counts(conn, slot).get(room, 0) >= capacity // 3


def report_full(state, slot, user, expected_room):
    with transaction(state) as conn:
        room = current_room(conn, slot, user)
        now = timestamp()
        if (not room or room != expected_room
                or not meets_report_threshold(conn, slot, room)
                or room in active_blocks(conn, (slot,), now)):
            return False, False
        new = conn.execute(
            "INSERT OR IGNORE INTO demo_reports VALUES (?, ?, ?, ?)",
            (slot, user, room, now),
        ).rowcount
        count = conn.execute(
            "SELECT COUNT(*) FROM demo_reports WHERE slot = ? AND room = ? AND reported_at >= ?",
            (slot, room, now - REPORT_WINDOW),
        ).fetchone()[0]
        confirmed = bool(new and count >= 3)
        if confirmed:
            conn.execute("INSERT OR REPLACE INTO demo_blocks VALUES (?, ?, ?)",
                         (slot, room, now + BLOCK_DURATION))
            start = datetime.fromisoformat(slot)
            conn.executemany(
                "INSERT INTO demo_blocks VALUES (?, ?, ?) "
                "ON CONFLICT(slot, room) DO UPDATE SET until_at = MAX(until_at, excluded.until_at)",
                [((start + timedelta(minutes=i)).isoformat(), room, now + BLOCK_DURATION)
                 for i in range(15, 120, 15)],
            )
        return bool(new), confirmed


def quarter_slots(start, end):
    if not start < end or start.date() != end.date():
        raise ValueError("The end time must be later than the start time.")
    if any(t.minute not in MINUTES or t.second or t.microsecond for t in (start, end)):
        raise ValueError("Choose times in 15-minute increments.")
    if start.time() < time(OPEN_HOUR) or end.time() > time(CLOSE_HOUR):
        raise ValueError("Choose a time between 07:00 and 20:00.")
    return tuple((start + timedelta(minutes=i)).isoformat()
                 for i in range(0, int((end - start).total_seconds() // 60), 15))


def report_slot(slots, now):
    quarter = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    candidate = quarter.isoformat()
    # For a demo booking outside the current time use its first quarter.
    return candidate if candidate in slots else slots[0]


def admin_stats(path, now):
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
