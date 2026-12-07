# create_database.py
# Creates the SQLite database "study_spots.db" with eleven tables:
#   - student_numbers: official HSG student numbers (2018-2025)
#   - exams:           all written exams of MidTerm HS26 and Winter 2027
#   - exam_periods:    start and end dates of the written and oral exam phases
#   - occupancy:       daily seat occupancy of the learning spaces (2023-2025)
#   - events_hs26:     course and event dates of the autumn semester 2026
#   - reservations:    seat reservations of the library
#   - rooms:           list of teaching rooms
#   - opening_hours:   opening hours per building, period and weekday (HS26 - FS27)
#   - closures:        days on which a building is closed (holidays, Christmas)
#   - learning_space_buildings: which building each learning space is in
#   - room_capacities: number of seats per teaching room (empty if unknown)
# All data is read from CSV files in the subfolder "data" (no Excel files are used).
#
# Data source student numbers: University of St.Gallen, "HSG at a Glance - Zahlenlabor"
#              (unisg.ch), accessed on 30.11.2026. Values refer to the autumn semester of each year.
# Note: Since autumn semester 2025, guest students, students on leave and students enrolled
#       only in a supplementary programme are no longer counted (break in the time series).
#
# Code generated with Claude (Anthropic), 30.11.2026 - cited according to the HSG rules on AI use.

import csv
import sqlite3

# Name of the database file (created in the same folder as this script is run from)
DB_FILE = "study_spots.db"

# CSV files with the exam data (in the subfolder "data")
EXAMS_CSV = "data/exams.csv"
EXAM_PERIODS_CSV = "data/exam_periods.csv"

# CSV files that are copied 1:1 into the database (table name -> CSV file)
RAW_TABLES = {
    "occupancy": "data/occupancy.csv",
    "events_hs26": "data/events_hs26.csv",
    "reservations": "data/reservations.csv",
    "rooms": "data/rooms.csv",
    # Opening hours: sources unisg.ch (library, main building, sports hall), 05.12.2026.
    # Rows with is_assumption = 1 are not published by the HSG (main building hours assumed).
    "opening_hours": "data/opening_hours.csv",
    "closures": "data/closures.csv",
    "learning_space_buildings": "data/learning_space_buildings.csv",
    # Seats per room: StudyCrowd room list, 05.12.2026 (rooms are candidates,
    # not officially approved for studying). Empty seats = unknown.
    "room_capacities": "data/room_capacities.csv",
}

# Student numbers per year and study level:
# (year, assessment, bachelor, master, doctorate, supplementary)
STUDENT_DATA = [
    (2018, 1762, 3113, 3154, 624, 16),
    (2019, 1730, 3180, 3323, 613, 26),
    (2020, 1919, 3033, 3443, 617, 35),
    (2021, 1925, 3149, 3577, 597, 43),
    (2022, 1859, 3344, 3757, 584, 46),
    (2023, 1900, 3419, 3733, 578, 40),
    (2024, 2208, 3258, 3801, 568, 44),
    (2025, 2376, 3224, 3788, 560, 44),
]


def create_database():
    """Create the table student_numbers and fill it with the HSG data."""
    # Open (or create) the database file
    connection = sqlite3.connect(DB_FILE)
    cursor = connection.cursor()

    # Delete the old table first, so the script can be run several times without duplicates
    cursor.execute("DROP TABLE IF EXISTS student_numbers")

    # One row per year, one column per study level (wide format)
    cursor.execute("""
        CREATE TABLE student_numbers (
            year          INTEGER PRIMARY KEY,
            assessment    INTEGER NOT NULL,
            bachelor      INTEGER NOT NULL,
            master        INTEGER NOT NULL,
            doctorate     INTEGER NOT NULL,
            supplementary INTEGER NOT NULL,
            total         INTEGER NOT NULL
        )
    """)

    # Insert every year; the total is calculated as the sum of all study levels
    for row in STUDENT_DATA:
        total = sum(row[1:])
        cursor.execute(
            "INSERT INTO student_numbers VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*row, total),
        )

    # Add the exam tables (see functions below)
    create_exams_table(cursor)
    create_exam_periods_table(cursor)

    # Add the raw data tables (copied 1:1 from the CSV files)
    for table_name, csv_path in RAW_TABLES.items():
        create_raw_table(cursor, table_name, csv_path)

    # Save the changes and close the connection
    connection.commit()
    connection.close()
    print(f"Database '{DB_FILE}' created with {len(STUDENT_DATA)} rows in student_numbers.")


def read_csv_rows(file_path):
    """Read a CSV file and return its rows as a list of dictionaries (one per line)."""
    with open(file_path, encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def create_exams_table(cursor):
    """Create the table exams with all written exams (MidTerm HS26 and Winter 2027).

    Data source: HSG examination schedules "Prüfungsplan MidTerm HS26" (18.08.2026)
    and "Prüfungsplan Winter 2027" (26.11.2026), converted to data/exams.csv.
    """
    cursor.execute("DROP TABLE IF EXISTS exams")
    cursor.execute("""
        CREATE TABLE exams (
            exam_id       INTEGER PRIMARY KEY,
            exam_date     TEXT    NOT NULL,  -- format YYYY-MM-DD
            start_time    TEXT    NOT NULL,  -- format HH:MM
            level         TEXT    NOT NULL,  -- AJ = assessment, BA = bachelor, MA = master
            exam_type     TEXT    NOT NULL,  -- OT = regular date, AT = alternative date
            language      TEXT    NOT NULL,  -- DE or EN
            duration_min  INTEGER NOT NULL,
            course_number TEXT    NOT NULL,
            course_title  TEXT    NOT NULL,
            is_digital    INTEGER NOT NULL,  -- 1 = digital exam (BYOD), 0 = paper exam
            session       TEXT    NOT NULL   -- "MidTerm HS26" or "Winter 2027"
        )
    """)

    rows = read_csv_rows(EXAMS_CSV)
    for row in rows:
        cursor.execute(
            "INSERT INTO exams VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(row["exam_id"]), row["exam_date"], row["start_time"], row["level"],
                row["exam_type"], row["language"], int(row["duration_min"]),
                row["course_number"], row["course_title"], int(row["is_digital"]),
                row["session"],
            ),
        )
    print(f"Table exams created with {len(rows)} rows.")


def create_exam_periods_table(cursor):
    """Create the table exam_periods with the start and end date of each exam phase.

    Oral exams have no individual dates in the schedule, so they are stored as periods.
    """
    cursor.execute("DROP TABLE IF EXISTS exam_periods")
    cursor.execute("""
        CREATE TABLE exam_periods (
            period_id   INTEGER PRIMARY KEY,
            session     TEXT NOT NULL,
            exam_kind   TEXT NOT NULL,  -- "written" or "oral"
            period_name TEXT NOT NULL,
            start_date  TEXT NOT NULL,  -- format YYYY-MM-DD
            end_date    TEXT NOT NULL   -- format YYYY-MM-DD
        )
    """)

    rows = read_csv_rows(EXAM_PERIODS_CSV)
    for row in rows:
        cursor.execute(
            "INSERT INTO exam_periods VALUES (?, ?, ?, ?, ?, ?)",
            (
                int(row["period_id"]), row["session"], row["exam_kind"],
                row["period_name"], row["start_date"], row["end_date"],
            ),
        )
    print(f"Table exam_periods created with {len(rows)} rows.")


def create_raw_table(cursor, table_name, csv_path):
    """Create a table that contains the CSV file 1:1 (no cleaning).

    The column names are taken from the first line of the CSV file.
    All values are stored as text, exactly as they appear in the file.
    """
    with open(csv_path, encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        columns = next(reader)  # first line = column names
        rows = list(reader)     # all other lines = data

    cursor.execute(f'DROP TABLE IF EXISTS "{table_name}"')

    # Put every column name in quotes, because some contain spaces (e.g. "Check-in state")
    column_list = ", ".join(f'"{name}" TEXT' for name in columns)
    cursor.execute(f'CREATE TABLE "{table_name}" ({column_list})')

    # One "?" per column, so the values are inserted safely
    placeholders = ", ".join("?" for _ in columns)
    cursor.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', rows)
    print(f"Table {table_name} created with {len(rows)} rows.")


# Only run when the file is started directly (not when it is imported)
if __name__ == "__main__":
    create_database()
