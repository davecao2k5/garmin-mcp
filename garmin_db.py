"""Load a Garmin bulk export zip into a small SQLite database."""

import argparse
import json
import os
import sqlite3
import sys
import zipfile
import zlib
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities(
    activity_id INTEGER PRIMARY KEY, start_local TEXT NOT NULL, sport TEXT NOT NULL,
    name TEXT, duration_s REAL, distance_m REAL, avg_hr REAL, max_hr REAL,
    calories REAL, training_load REAL, aerobic_te REAL, te_label TEXT,
    source TEXT NOT NULL, raw TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_activities_start_local ON activities(start_local);
CREATE TABLE IF NOT EXISTS sleep(
    day TEXT PRIMARY KEY, total_s INTEGER, deep_s INTEGER, light_s INTEGER,
    rem_s INTEGER, score INTEGER);
CREATE TABLE IF NOT EXISTS daily(day TEXT PRIMARY KEY, resting_hr INTEGER, avg_stress INTEGER);
CREATE TABLE IF NOT EXISTS hrv(
    day TEXT PRIMARY KEY, last_night_avg_ms INTEGER, weekly_avg_ms INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS vo2max(day TEXT, sport TEXT, value REAL, PRIMARY KEY(day, sport));
CREATE TABLE IF NOT EXISTS laps(
    activity_id INTEGER NOT NULL REFERENCES activities(activity_id), lap_index INTEGER NOT NULL,
    start_offset_s REAL, duration_s REAL, moving_time_s REAL, distance_m REAL,
    avg_hr_bpm REAL, max_hr_bpm REAL, avg_pace_s_per_km REAL, avg_speed_mps REAL,
    avg_cadence_spm REAL, elevation_gain_m REAL, avg_power_w REAL, swim_strokes INTEGER,
    swolf REAL, stroke_type TEXT, is_rest INTEGER NOT NULL DEFAULT 0, raw TEXT,
    PRIMARY KEY(activity_id, lap_index));
CREATE TABLE IF NOT EXISTS km_splits(
    activity_id INTEGER NOT NULL REFERENCES activities(activity_id), split_index INTEGER NOT NULL,
    start_offset_s REAL, duration_s REAL, moving_time_s REAL, distance_m REAL,
    avg_hr_bpm REAL, avg_pace_s_per_km REAL, avg_cadence_spm REAL, elevation_gain_m REAL,
    avg_power_w REAL, PRIMARY KEY(activity_id, split_index));
CREATE TABLE IF NOT EXISTS detail_status(
    activity_id INTEGER PRIMARY KEY, status TEXT NOT NULL, reason TEXT);
"""

TABLES = ("activities", "sleep", "daily", "hrv", "vo2max")
ACTIVITY_COLUMNS = (
    "activity_id", "start_local", "sport", "name", "duration_s", "distance_m", "avg_hr",
    "max_hr", "calories", "training_load", "aerobic_te", "te_label", "source", "raw",
)
# activities columns worked out from raw; added by connect(), filled by fill_derived().
DERIVED_COLUMNS = (
    "moving_time_s", "elapsed_time_s", "elevation_gain_m", "elevation_loss_m",
    "avg_cadence_spm", "max_cadence_spm", "avg_power_w", "max_power_w", "normalized_power_w",
    "hr_zone1_s", "hr_zone2_s", "hr_zone3_s", "hr_zone4_s", "hr_zone5_s",
)


def derived(source, sport, raw):
    """Return the DERIVED_COLUMNS values for one activity's raw JSON, from either source."""
    api = source == "personal_api"  # the API uses s and m; the bulk export ms and cm

    def get(key, divisor=1):
        value = raw.get(key)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        return value / divisor if ok else None

    seconds, metres = (1, 1) if api else (1000, 100)
    cadence = (("averageRunningCadenceInStepsPerMinute", "maxRunningCadenceInStepsPerMinute")
               if api else ("avgDoubleCadence", "maxDoubleCadence"))
    return (
        get("movingDuration", seconds) or None,  # 0 means Garmin did not record it
        get("elapsedDuration", seconds) or None,
        get("elevationGain", metres), get("elevationLoss", metres),
        *(None if sport == "swimming" else get(key) for key in cadence),
        get("avgPower"), get("maxPower"), get("normPower"),
        *(get(f"hrTimeInZone_{zone}", seconds) for zone in range(1, 6)),
    )


def fill_derived(con):
    """Recompute the derived columns of every activity from its raw JSON."""
    rows = []
    for activity_id, source, sport, text in con.execute(
            "SELECT activity_id, source, sport, raw FROM activities").fetchall():
        raw = json.loads(text)
        rows.append((*derived(source, sport, raw if isinstance(raw, dict) else {}), activity_id))
    assignments = ", ".join(f"{c} = ?" for c in DERIVED_COLUMNS)
    con.executemany(f"UPDATE activities SET {assignments} WHERE activity_id = ?", rows)


def missing_columns(con):
    """Return the derived columns the activities table does not have yet."""
    have = {row[1] for row in con.execute("PRAGMA table_info(activities)")}
    return [c for c in DERIVED_COLUMNS if c not in have]


def connect(path):
    """Open the database at path, create any missing tables and columns."""
    con = sqlite3.connect(path)
    try:
        con.executescript(SCHEMA)
        if missing_columns(con):
            with con:
                con.execute("BEGIN IMMEDIATE")  # so two processes cannot both add them
                for column in missing_columns(con):
                    con.execute(f"ALTER TABLE activities ADD COLUMN {column} REAL")
                fill_derived(con)
    except (sqlite3.Error, ValueError):
        con.close()
        raise
    return con


def records(archive, pattern):
    """Yield the records of every JSON file in the zip whose file name matches pattern."""
    for name in sorted(archive.namelist()):
        if fnmatchcase(name.rsplit("/", 1)[-1], pattern):
            yield from json.loads(archive.read(name))


def scale(value, divisor):
    """Divide value by divisor, keeping a missing value as None."""
    return None if value is None else value / divisor


def sport_of(activity):
    """Turn Garmin's sport and activity types into one short sport name."""
    kind = activity.get("activityType") or "unknown"
    if kind == "strength_training":
        return "strength"
    known = {"SWIMMING": "swimming", "RUNNING": "running", "CYCLING": "cycling"}
    return known.get(activity.get("sportType"), kind.lower())


def activity_row(a):
    """Convert one exported activity into an activities row."""
    # startTimeLocal is already shifted to local time, so reading it as UTC is correct.
    start = datetime.fromtimestamp(a["startTimeLocal"] / 1000, timezone.utc)
    return (
        a["activityId"],
        start.strftime("%Y-%m-%d %H:%M:%S"),
        sport_of(a),
        a.get("name"),
        scale(a.get("duration"), 1000),   # ms to s
        scale(a.get("distance"), 100),    # cm to m
        a.get("avgHr"),
        a.get("maxHr"),
        scale(a.get("calories"), 4.184),  # kJ to kcal
        a.get("activityTrainingLoad"),
        a.get("aerobicTrainingEffect"),
        a.get("trainingEffectLabel"),
        "bulk_export",
        json.dumps(a, ensure_ascii=False),
    )


def read_activities(archive):
    """Return activity rows, leaving out multisport parents and transitions."""
    rows = {}
    found = False
    for name in sorted(archive.namelist()):
        if not fnmatchcase(name.rsplit("/", 1)[-1], "*summarizedActivities.json"):
            continue
        found = True
        for block in json.loads(archive.read(name)):
            for a in block["summarizedActivitiesExport"]:
                if a.get("sportType") not in ("MULTISPORT", "TRANSITION"):
                    rows[a["activityId"]] = activity_row(a)
    if not found:
        raise ValueError("no summarizedActivities file in this zip")
    return list(rows.values())


def read_sleep(archive):
    """Return one sleep row per day that has sleep stage data."""
    rows = {}
    for r in records(archive, "*sleepData.json"):
        deep, light, rem = (r.get(k) for k in
                            ("deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds"))
        stages = [s for s in (deep, light, rem) if s is not None]
        if stages:
            day = r["calendarDate"]
            score = (r.get("sleepScores") or {}).get("overallScore")
            rows[day] = (day, sum(stages), deep, light, rem, score)
    return list(rows.values())


def read_daily(archive):
    """Return resting heart rate and average stress for each day."""
    rows = {}
    for r in records(archive, "UDSFile_*.json"):
        stress = None
        for entry in (r.get("allDayStress") or {}).get("aggregatorList") or []:
            if entry.get("type") == "TOTAL":
                stress = entry.get("averageStressLevel")
        if stress is not None and stress < 0:  # negative means "not measured"
            stress = None
        day = r["calendarDate"]
        rows[day] = (day, r.get("restingHeartRate"), stress)
    return list(rows.values())


def read_hrv(archive):
    """Return the latest weekly HRV average recorded for each day."""
    latest = {}
    for r in records(archive, "TrainingReadinessDTO_*.json"):
        value = r.get("hrvWeeklyAverage")
        if value is None:
            continue
        day, stamp = r["calendarDate"], r.get("timestamp") or ""
        if day not in latest or stamp >= latest[day][0]:
            latest[day] = (stamp, round(value))
    return [(day, None, value, None) for day, (_, value) in latest.items()]


def read_vo2max(archive):
    """Return the latest VO2 max value for each day and sport."""
    latest = {}
    for r in records(archive, "MetricsMaxMetData_*.json"):
        value = r.get("vo2MaxValue")
        if value is None:
            continue
        key = (r["calendarDate"], "cycling" if r.get("sport") == "CYCLING" else "generic")
        stamp = r.get("updateTimestamp") or ""
        if key not in latest or stamp >= latest[key][0]:
            latest[key] = (stamp, value)
    return [(*key, value) for key, (_, value) in latest.items()]


def load(zip_path, db_path):
    """Read the export zip and write it to the database in one transaction."""
    # Read everything first, so a bad zip never touches the database.
    with zipfile.ZipFile(zip_path) as archive:
        activities = read_activities(archive)
        others = {
            "sleep": read_sleep(archive),
            "daily": read_daily(archive),
            "hrv": read_hrv(archive),
            "vo2max": read_vo2max(archive),
        }
    updates = ", ".join(f"{c} = excluded.{c}" for c in ACTIVITY_COLUMNS[1:])
    con = connect(db_path)
    try:
        with con:  # commits on success, rolls back on any error
            con.executemany(
                f"INSERT INTO activities({', '.join(ACTIVITY_COLUMNS)}) "
                f"VALUES({', '.join('?' * len(ACTIVITY_COLUMNS))}) "
                f"ON CONFLICT(activity_id) DO UPDATE SET {updates} "
                "WHERE activities.source != 'personal_api'",
                activities,
            )
            for table, rows in others.items():
                if rows:
                    marks = ", ".join("?" * len(rows[0]))
                    # Existing rows are left alone: later API rows are fresher.
                    con.executemany(
                        f"INSERT INTO {table} VALUES({marks}) ON CONFLICT DO NOTHING", rows)
            fill_derived(con)
    finally:
        con.close()


def summary(db_path):
    """Return lines giving each table's row count and date range."""
    con = connect(db_path)
    try:
        lines = []
        for table in TABLES:
            day = "substr(start_local, 1, 10)" if table == "activities" else "day"
            count, first, last = con.execute(
                f"SELECT COUNT(*), MIN({day}), MAX({day}) FROM {table}").fetchone()
            span = f"{first} to {last}" if count else "no data"
            lines.append(f"{table:<10} {count:>5} rows  {span}")
        return lines
    finally:
        con.close()


def main(argv=None):
    """Run the command line loader and return the exit code."""
    parser = argparse.ArgumentParser(description="Load a Garmin export zip into SQLite.")
    parser.add_argument("export_zip")
    parser.add_argument("--db", default=os.environ.get("GARMIN_DB")
                        or Path(__file__).resolve().parent / "garmin.db")
    args = parser.parse_args(argv)
    try:
        load(args.export_zip, args.db)
        lines = summary(args.db)
    except (OSError, zipfile.BadZipFile, zlib.error, sqlite3.Error,
            ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"Error: could not load the export ({type(error).__name__}: {error})",
              file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
