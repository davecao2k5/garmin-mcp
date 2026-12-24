"""Tests for the MCP server, using a small invented database and no network."""

import json
import sqlite3
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import garmin_db  # noqa: E402
import server  # noqa: E402

WEEK = "2030-01-07"  # a Monday
NEXT_WEEK = "2030-01-14"


def add(con, activity_id, start, sport, duration=3600, distance=10000, hr=None,
        label=None, source="bulk_export", raw=None):
    """Insert one invented activity."""
    con.execute(
        "INSERT INTO activities(activity_id, start_local, sport, name, duration_s, distance_m,"
        " avg_hr, max_hr, te_label, source, raw) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (activity_id, start, sport, "invented", duration, distance, hr,
         None if hr is None else hr + 20, label, source, json.dumps(raw or {})))


def bulk_swim(pool_cm, swolf, speed_mps, moving_s):
    """Raw JSON as the bulk export writes it."""
    return {"poolLength": pool_cm, "avgSwolf": swolf, "avgSpeed": speed_mps / 10,
            "movingDuration": moving_s * 1000}


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Build the fixture database and point the server at it."""
    path = tmp_path / "with space" / "test.db"
    path.parent.mkdir()
    con = garmin_db.connect(path)
    with con:
        add(con, 1, "2030-01-06 23:59:59", "running", hr=199, label="RECOVERY")  # Sunday before
        add(con, 2, "2030-01-07 00:00:00", "running", hr=140, label="AEROBIC_BASE")
        add(con, 3, "2030-01-08 07:00:00", "running", hr=150, label="RECOVERY")
        add(con, 4, "2030-01-09 07:00:00", "running", hr=180, label="TEMPO")
        add(con, 5, "2030-01-09 18:00:00", "running", label="RECOVERY")  # no HR
        # 25 m pool: 1000 m at 1 m/s = 1000 s.
        add(con, 6, "2030-01-10 07:00:00", "swimming", 1500, 1000,
            raw=bulk_swim(2500, 40, 1.0, 999))
        # 25 m pool, personal API format: 500 m at 0.5 m/s = 1000 s.
        add(con, 7, "2030-01-11 07:00:00", "swimming", 1200, 500, source="personal_api",
            raw={"poolLength": 2500, "averageSwolf": 50, "averageSpeed": 0.5,
                 "movingDuration": 900})
        # 50 m pool with a corrupt speed, so movingDuration (600 s) is used.
        add(con, 8, "2030-01-12 07:00:00", "swimming", 800, 500,
            raw=bulk_swim(5000, 90, 0.01, 600))
        add(con, 9, "2030-01-13 23:59:59", "swimming", 2000, 1500,  # open water, Sunday
            raw={"avgSwolf": 999, "avgSpeed": 0.1})
        add(con, 10, "2030-01-14 00:00:00", "cycling", 7200, 40000, hr=130)
        for day, hours, rhr in [("2030-01-06", 9, 90), ("2030-01-07", 5, 50),
                                ("2030-01-08", 6, 54), ("2030-01-13", 7, None)]:
            con.execute("INSERT INTO sleep(day, total_s, score) VALUES(?,?,?)",
                        (day, hours * 3600, 70))
            con.execute("INSERT INTO daily VALUES(?,?,?)", (day, rhr, 30))
        con.execute("INSERT INTO hrv VALUES('2030-01-09', 55, 60, NULL)")
        con.execute("INSERT INTO daily VALUES('2030-01-10', NULL, NULL)")
    con.close()
    monkeypatch.setenv("GARMIN_DB", str(path))
    return path


def call(tool, **arguments):
    """Call one tool through the in-memory client and return the raw result."""
    async def go():
        async with Client(server.server) as client:
            return await client.call_tool(tool, arguments)
    return anyio.run(go)


def ok(tool, **arguments):
    """Call a tool that should succeed and return its data."""
    result = call(tool, **arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def error(tool, **arguments):
    """Call a tool that should fail and return the message the client sees."""
    result = call(tool, **arguments)
    assert result.is_error
    return result.content[0].text


def test_weekly_summary(db):
    week = ok("weekly_summary", week_start="2030-01-10")  # a Thursday snaps to Monday
    assert (week["week_start"], week["week_end"]) == (WEEK, "2030-01-13")
    assert week["sports"] == {
        "running": {"sessions": 4, "time_h": 4.0, "distance_km": 40.0},
        "swimming": {"sessions": 4, "time_h": 1.53, "distance_km": 3.5},
    }
    assert week["easy_run"] == {"runs": 3, "avg_hr_bpm": 145.0}
    assert week["pool_swims"] == {
        "25m": {"sessions": 2, "avg_swolf": 45.0, "pace_s_per_50m": 66.7},
        "50m": {"sessions": 1, "avg_swolf": 90.0, "pace_s_per_50m": 60.0},
    }
    assert week["sleep"] == {"nights": 3, "avg_h": 6.0, "nights_under_6h": 1}
    assert week["resting_hr_avg_bpm"] == 52.0
    assert week["data_through"] == {
        "activities": "2030-01-14", "sleep": "2030-01-13", "daily": "2030-01-13"}


@pytest.mark.parametrize("speed, moving", [(None, 600), (0, 600), (-1, 600), (0.01, 600)])
def test_unusable_speed_falls_back_to_moving_time(db, speed, moving):
    raw = {"poolLength": 2500, "avgSpeed": speed, "movingDuration": moving * 1000}
    row = {"sport": "swimming", "source": "bulk_export", "raw": json.dumps(raw),
           "distance_m": 500, "duration_s": 800}
    assert server.pool_swim(row)["seconds"] == 600


def test_swim_without_usable_time_is_left_out_of_pace(db):
    con = sqlite3.connect(db)
    with con:
        con.execute("UPDATE activities SET raw = ? WHERE activity_id = 6",
                    (json.dumps({"poolLength": 2500, "avgSwolf": 40}),))
    con.close()
    pool = ok("weekly_summary", week_start=WEEK)["pool_swims"]["25m"]
    assert pool == {"sessions": 2, "avg_swolf": 45.0, "pace_s_per_50m": 100.0}


def test_empty_week(db):
    week = ok("weekly_summary", week_start="2031-03-03")
    assert week["sports"] == {} and week["pool_swims"] == {}
    assert week["easy_run"] == {"runs": 0, "avg_hr_bpm": None}
    assert week["sleep"] == {"nights": 0, "avg_h": None, "nights_under_6h": 0}
    assert week["resting_hr_avg_bpm"] is None
    assert week["data_through"]["activities"] == "2030-01-14"


def test_list_activities(db):
    result = ok("list_activities", start=WEEK, end="2030-01-13")
    assert result["count"] == 8
    assert [a["activity_id"] for a in result["activities"]] == list(range(2, 10))
    first, api_swim, open_water = (result["activities"][i] for i in (0, 5, 7))
    assert first == {
        "activity_id": 2, "date": WEEK, "start_time": "00:00:00", "sport": "running",
        "name": "invented", "duration_min": 60.0, "distance_km": 10.0, "avg_hr_bpm": 140,
        "max_hr_bpm": 160, "training_effect": "AEROBIC_BASE", "has_detail": False}
    assert (api_swim["swolf"], api_swim["pool_length_m"], api_swim["pace_s_per_50m"]) == (
        50, 25.0, 100.0)
    assert "swolf" not in open_water
    swims = ok("list_activities", start=WEEK, end="2030-01-13", sport="Swimming")
    assert swims["count"] == 4


def test_sleep_and_recovery(db):
    days = ok("sleep_and_recovery", start=WEEK, end="2030-01-10")["days"]
    assert [d["date"] for d in days] == [WEEK, "2030-01-08", "2030-01-09"]
    assert days[0] == {
        "date": WEEK, "sleep_h": 5.0, "sleep_score": 70, "resting_hr_bpm": 50,
        "avg_stress": 30, "hrv_last_night_ms": None, "hrv_weekly_avg_ms": None}
    assert (days[2]["sleep_h"], days[2]["hrv_last_night_ms"], days[2]["hrv_weekly_avg_ms"]) == (
        None, 55, 60)


def test_compare_weeks(db):
    result = ok("compare_weeks", week_a=WEEK, week_b=NEXT_WEEK)
    assert result["week_a"]["week_start"] == WEEK
    assert result["week_b"]["week_start"] == NEXT_WEEK
    change = result["difference"]
    assert not {"week_start", "week_end", "data_through"} & change.keys()
    assert change["sports"]["cycling"] == {"sessions": 1, "time_h": 2.0, "distance_km": 40.0}
    assert change["sports"]["running"] == {
        "sessions": -4, "time_h": -4.0, "distance_km": -40.0}
    assert change["easy_run"] == {"runs": -3, "avg_hr_bpm": None}
    assert change["pool_swims"]["25m"] == {
        "sessions": -2, "avg_swolf": None, "pace_s_per_50m": None}
    assert change["sleep"] == {"nights": -3, "avg_h": None, "nights_under_6h": -1}
    assert change["resting_hr_avg_bpm"] is None


@pytest.mark.parametrize("tool, arguments, expected", [
    ("weekly_summary", {"week_start": "2030-02-30"}, "week_start must be a real date"),
    ("weekly_summary", {"week_start": "20300107"}, "YYYY-MM-DD"),
    ("compare_weeks", {"week_a": WEEK, "week_b": "next week"}, "YYYY-MM-DD"),
    ("list_activities", {"start": NEXT_WEEK, "end": WEEK}, "must not be after"),
    ("list_activities", {"start": "2030-01-01", "end": "2031-01-02"}, "at most 366 days"),
    ("sleep_and_recovery", {"start": "bad", "end": WEEK}, "start must be a real date"),
    ("sleep_and_recovery", {"start": "2030-01-01", "end": "2031-01-02"}, "at most 366 days"),
])
def test_bad_dates(db, tool, arguments, expected):
    assert expected in error(tool, **arguments)


def test_366_days_is_allowed(db):
    ok("list_activities", start="2030-01-01", end="2031-01-01")


def test_missing_database(tmp_path, monkeypatch):
    missing = tmp_path / "none.db"
    monkeypatch.setenv("GARMIN_DB", str(missing))
    assert "Database not found" in error("weekly_summary", week_start=WEEK)
    assert not missing.exists()


def test_file_that_is_not_a_database(tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_text("not a database" * 100)
    monkeypatch.setenv("GARMIN_DB", str(bad))
    assert "Could not read the database" in error("weekly_summary", week_start=WEEK)


def test_database_is_never_changed(db):
    before = db.read_bytes()
    ok("weekly_summary", week_start=WEEK)
    ok("list_activities", start=WEEK, end=NEXT_WEEK)
    ok("sleep_and_recovery", start=WEEK, end=NEXT_WEEK)
    ok("compare_weeks", week_a=WEEK, week_b=NEXT_WEEK)
    with pytest.raises(server.ToolError, match="readonly"), server.open_db() as con:
        con.execute("DELETE FROM activities")
    assert db.read_bytes() == before


def test_real_stdio_server(db):
    async def go():
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "server.py")], env={"GARMIN_DB": str(db)})
        with anyio.fail_after(30):
            async with Client(params) as client:
                tools = (await client.list_tools()).tools
                result = await client.call_tool("weekly_summary", {"week_start": WEEK})
        return tools, result

    tools, result = anyio.run(go)
    assert {t.name for t in tools} == {
        "weekly_summary", "list_activities", "sleep_and_recovery", "compare_weeks",
        "sync_now", "activity_detail", "zone_summary"}
    assert all(t.annotations.read_only_hint for t in tools if t.name != "sync_now")
    assert result.structured_content["sports"]["running"]["sessions"] == 4
