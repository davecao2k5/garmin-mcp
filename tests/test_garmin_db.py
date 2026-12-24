"""Tests for garmin_db, using small invented export zips only."""

import json
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import garmin_db  # noqa: E402


def ms(*parts):
    """Epoch milliseconds for a wall-clock time, the way Garmin stores local time."""
    return float(datetime(*parts, tzinfo=timezone.utc).timestamp() * 1000)


def activity(activity_id, sport="RUNNING", kind="running", **extra):
    """Build one invented activity record."""
    return {"activityId": activity_id, "sportType": sport, "activityType": kind,
            "startTimeLocal": ms(2030, 1, 2, 23, 30, 5), **extra}


def make_zip(path, activities=(), **files):
    """Write an export zip; extra keyword arguments are file name stems and records."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DI/x_0_summarizedActivities.json",
                   json.dumps([{"summarizedActivitiesExport": list(activities)}]))
        for name, content in files.items():
            z.writestr(f"DI/{name}.json", json.dumps(content))
    return path


def rows(db, sql):
    """Run a query and close the database again."""
    con = sqlite3.connect(db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def load(tmp_path, activities=(), **files):
    """Build a zip, load it and return the database path."""
    db = tmp_path / "test.db"
    garmin_db.load(make_zip(tmp_path / "export.zip", activities, **files), db)
    return db


def test_units_and_local_time(tmp_path):
    record = activity(1, name="Caf\u00e9 run", duration=90500.0, distance=123450.0,
                      calories=418.4, avgHr=140.0, maxHr=170.0, activityTrainingLoad=55.5,
                      aerobicTrainingEffect=3.1, trainingEffectLabel="TEMPO")
    db = load(tmp_path, [record])
    row = rows(db, "SELECT * FROM activities")[0]
    assert row[:8] == (1, "2030-01-02 23:30:05", "running", "Caf\u00e9 run",
                       90.5, 1234.5, 140.0, 170.0)
    assert row[8] == pytest.approx(100.0)
    assert row[9:13] == (55.5, 3.1, "TEMPO", "bulk_export")
    assert json.loads(row[13]) == record
    assert "Caf\u00e9" in row[13]


def test_sport_names(tmp_path):
    db = load(tmp_path, [
        activity(1, "SWIMMING", "lap_swimming"),
        activity(2, "CYCLING", "indoor_cycling"),
        activity(3, "TRAINING", "strength_training"),
        activity(4, "FITNESS_EQUIPMENT", "strength_training"),
        activity(5, "OTHER", "Yoga"),
    ])
    assert [r[0] for r in rows(db, "SELECT sport FROM activities ORDER BY activity_id")] == [
        "swimming", "cycling", "strength", "strength", "yoga"]


def test_multisport_and_transition_skipped_legs_kept(tmp_path):
    db = load(tmp_path, [
        activity(1, "MULTISPORT", "multi_sport"),
        activity(2, "SWIMMING", "open_water_swimming", parentId=1),
        activity(3, "TRANSITION", "transition_v2", parentId=1),
        activity(4, "CYCLING", "cycling", parentId=1),
    ])
    assert rows(db, "SELECT activity_id FROM activities ORDER BY 1") == [(2,), (4,)]


def test_missing_is_null_and_zero_stays_zero(tmp_path):
    db = load(tmp_path, [activity(1), activity(2, distance=0.0, calories=0.0, avgHr=0.0)])
    sql = "SELECT duration_s, distance_m, calories, avg_hr FROM activities ORDER BY activity_id"
    assert rows(db, sql) == [(None, None, None, None), (None, 0.0, 0.0, 0.0)]


def test_overlapping_sleep_files(tmp_path):
    first = {"calendarDate": "2030-01-01", "deepSleepSeconds": 100,
             "lightSleepSeconds": 200, "remSleepSeconds": 300}
    later = {**first, "deepSleepSeconds": 150, "awakeSleepSeconds": 999,
             "sleepScores": {"overallScore": 80}}
    no_rem = {"calendarDate": "2030-01-02", "deepSleepSeconds": 10, "lightSleepSeconds": 20}
    empty = {"calendarDate": "2030-01-03", "awakeSleepSeconds": 5}
    db = load(tmp_path, a_sleepData=[first, no_rem], b_sleepData=[later, empty])
    assert rows(db, "SELECT * FROM sleep ORDER BY day") == [
        ("2030-01-01", 650, 150, 200, 300, 80),
        ("2030-01-02", 30, 10, 20, None, None),
    ]


def test_daily_stress(tmp_path):
    def day(date, level):
        return {"calendarDate": date, "restingHeartRate": 50, "allDayStress": {
            "aggregatorList": [{"type": "AWAKE", "averageStressLevel": 99},
                               {"type": "TOTAL", "averageStressLevel": level}]}}

    db = load(tmp_path, UDSFile_a=[day("2030-01-01", 30), day("2030-01-02", -1),
                                   {"calendarDate": "2030-01-03"}])
    assert rows(db, "SELECT * FROM daily ORDER BY day") == [
        ("2030-01-01", 50, 30), ("2030-01-02", 50, None), ("2030-01-03", None, None)]


def test_latest_hrv_wins(tmp_path):
    def reading(hour, value):
        record = {"calendarDate": "2030-01-01", "timestamp": f"2030-01-01T{hour}:00:00.0"}
        return record if value is None else {**record, "hrvWeeklyAverage": value}

    db = load(tmp_path, TrainingReadinessDTO_a=[
        reading("12", 61.0), reading("08", 40.0), reading("20", None)])
    assert rows(db, "SELECT * FROM hrv") == [("2030-01-01", None, 61, None)]


def test_latest_vo2max_wins_in_any_order(tmp_path):
    def metric(hour, value, **extra):
        return {"calendarDate": "2030-01-01", "vo2MaxValue": value,
                "updateTimestamp": f"2030-01-01T{hour}:00:00.0", **extra}

    db = load(tmp_path,
              MetricsMaxMetData_a=[metric("12", 50.0), metric("09", 41.0, sport="CYCLING")],
              MetricsMaxMetData_b=[metric("08", 45.0, sport="RUNNING"),
                                   metric("10", 42.0, sport="CYCLING")])
    assert rows(db, "SELECT sport, value FROM vo2max ORDER BY sport") == [
        ("cycling", 42.0), ("generic", 50.0)]


def full_export():
    """One record for every table."""
    return {
        "activities": [activity(1, duration=1000.0)],
        "a_sleepData": [{"calendarDate": "2030-01-01", "deepSleepSeconds": 1}],
        "UDSFile_a": [{"calendarDate": "2030-01-01", "restingHeartRate": 50}],
        "TrainingReadinessDTO_a": [{"calendarDate": "2030-01-01", "hrvWeeklyAverage": 60.0}],
        "MetricsMaxMetData_a": [{"calendarDate": "2030-01-01", "vo2MaxValue": 50.0}],
    }


def dump(db):
    """Every row of every table."""
    return {t: rows(db, f"SELECT * FROM {t} ORDER BY 1, 2") for t in garmin_db.TABLES}


def test_loading_twice_changes_nothing(tmp_path):
    db = load(tmp_path, **full_export())
    before = dump(db)
    load(tmp_path, **full_export())
    assert dump(db) == before
    assert all(len(table) == 1 for table in before.values())


def test_existing_rows_are_protected(tmp_path):
    db = load(tmp_path, **full_export())
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE activities SET source = 'personal_api', name = 'from api'")
        con.execute("UPDATE daily SET resting_hr = 44")
    con.close()
    load(tmp_path, **full_export())
    assert rows(db, "SELECT source, name FROM activities") == [("personal_api", "from api")]
    assert rows(db, "SELECT resting_hr FROM daily") == [(44,)]


def test_failed_load_rolls_back(tmp_path):
    db = load(tmp_path, **full_export())
    before = dump(db)
    bad = full_export()
    bad["activities"] = [activity(1, name="changed"), activity(2)]
    # A value SQLite cannot store, so the load fails after activities were written.
    bad["a_sleepData"] = [{"calendarDate": "2030-02-01", "deepSleepSeconds": 1,
                           "sleepScores": {"overallScore": [1]}}]
    with pytest.raises(sqlite3.Error):
        load(tmp_path, **bad)
    assert dump(db) == before


@pytest.mark.parametrize("kind", ["missing", "not_a_zip", "no_activities"])
def test_bad_zip_is_an_error(tmp_path, capsys, kind):
    path = tmp_path / "export.zip"
    if kind == "not_a_zip":
        path.write_text("hello")
    elif kind == "no_activities":
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("other.json", "[]")
    db = tmp_path / "test.db"
    assert garmin_db.main([str(path), "--db", str(db)]) != 0
    assert "Error" in capsys.readouterr().err
    assert not db.exists()


def test_cli_uses_env_db_and_prints_summary(tmp_path, capsys, monkeypatch):
    db = tmp_path / "env.db"
    monkeypatch.setenv("GARMIN_DB", str(db))
    path = make_zip(tmp_path / "export.zip", [activity(1)])
    assert garmin_db.main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "2030-01-02 to 2030-01-02" in out
    assert "no data" in out
    assert db.exists()
