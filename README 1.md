# HSG Study Spot Finder – Data Folder

All project data lives in ONE SQLite database: `study_spots.db`.
No Excel files are used in the project – all source data is stored as CSV files in `data/`.

## Folder structure

```
CS/
├── create_database.py   # builds study_spots.db from the CSV files in data/
├── study_spots.db       # the project database (11 tables)
├── data/                # source data (CSV)
│   ├── exams.csv                     # all written exams (MidTerm HS26, Winter 2027)
│   ├── exam_periods.csv              # written and oral exam phases
│   ├── occupancy.csv                 # daily seat occupancy of the learning spaces 2023-2025
│   ├── events_hs26.csv               # course and event dates of the autumn semester 2026
│   ├── reservations.csv              # seat reservations of the library
│   ├── rooms.csv                     # list of teaching rooms
│   ├── opening_hours.csv             # opening hours per building, period and weekday
│   ├── closures.csv                  # closing days (holidays, Christmas)
│   ├── learning_space_buildings.csv  # learning space -> building
│   └── room_capacities.csv           # seats per teaching room
├── docs/
│   └── Database Overview – HSG Study Spot Finder.docx
└── _archive/            # old versions, kept for reference only (not part of the project)
    ├── create_database1.py
    ├── create_database2.py
    ├── hsg_data.db
    └── learning_spaces.db
```

## Tables in study_spots.db

| Table                    | Source                            | Rows   |
|--------------------------|-----------------------------------|--------|
| student_numbers          | values in the script              | 8      |
| exams                    | data/exams.csv                    | 220    |
| exam_periods             | data/exam_periods.csv             | 9      |
| occupancy                | data/occupancy.csv                | 5,292  |
| events_hs26              | data/events_hs26.csv              | 13,740 |
| reservations             | data/reservations.csv             | 20,000 |
| rooms                    | data/rooms.csv                    | 74     |
| opening_hours            | data/opening_hours.csv            | 289    |
| closures                 | data/closures.csv                 | 79     |
| learning_space_buildings | data/learning_space_buildings.csv | 7      |
| room_capacities          | data/room_capacities.csv          | 74     |

All tables except student_numbers, exams and exam_periods are copied 1:1 from the CSV
files (no cleaning, all values stored as text).

## Opening hours

- Sources: unisg.ch – library, main building and sports hall pages (checked 05.12.2026).
  Period covered: HS26 to FS27 (14.09.2026 – 29.05.2027).
- `weekday`: 0 = Monday ... 6 = Sunday. A day without a row means the building is closed.
- `is_assumption = 1`: not published by the HSG. All buildings except 01 (main building),
  09 (library) and 10 (sports hall) – including theCO and SHSG – use the main building
  hours as an assumption. Holidays in 2027 are assumed for the main building and the sports hall.
- A room is open if there is a matching row in `opening_hours` (date within the period,
  same weekday, time between open_time and close_time) AND no row in `closures` for that date.
  Teaching rooms link via `rooms.building_no`, learning spaces via `learning_space_buildings`.

## Room capacities

- Source: StudyCrowd room list (05.12.2026). The 74 rooms are candidates and are not
  officially approved for studying.
- `seats` is empty for 25 rooms where the number is unknown.
- Links to `rooms` via the column `room`.

## How to rebuild study_spots.db

Run the script from this folder (the CSV paths are relative to it):

```
python create_database.py
```
