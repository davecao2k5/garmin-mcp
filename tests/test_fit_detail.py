"""Tests for activity detail, using invented FIT files and the fake Garmin server."""

import io
import json
import logging
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from garmin_fit_sdk import Encoder
from garmin_fit_sdk.profile import Profile

import fit_detail
import garmin_db
import server
import sync
from test_sync import (BODY, END, KEY, START, activity, call, client, fake,  # noqa: F401
                       rows, run)

T0 = datetime(2025, 3, 2, 7, 0, 0, tzinfo=timezone.utc)
FILES = "/download-service/files/activity/"


def at(seconds):
    """A time this many seconds after T0."""
    return T0 + timedelta(seconds=seconds)


def ms(seconds=0):
    """beginTimestamp for a start this many seconds after T0."""
    return int(at(seconds).timestamp() * 1000)


def encode(messages, kind="activity"):
    """Build a FIT file from (message name, fields) pairs."""
    encoder = Encoder()
    for name, fields in [("FILE_ID", {"type": kind, "time_created": T0}), *messages]:
        encoder.write_mesg({"mesg_num": Profile["mesg_num"][name], **fields})
    return bytes(encoder.close())


def zipped(data, name="1_ACTIVITY.fit"):
    """Wrap a file the way the download service does."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(name, data)
    return buffer.getvalue()


def leg(offset, seconds, speed, sport="running", first_lap=0, start_m=0.0, heart=140):
    """Messages for one steady leg with a record every 10 s and a single lap."""
    records = [("RECORD", {
        "timestamp": at(offset + t), "distance": start_m + speed * t, "enhanced_speed": speed,
        "heart_rate": heart, "cadence": 85, "enhanced_altitude": 100.0 + t / 100,
        "position_lat": 123456, "position_long": 654321}) for t in range(0, seconds + 1, 10)]
    totals = {"start_time": at(offset), "timestamp": at(offset + seconds), "sport": sport,
              "total_elapsed_time": seconds, "total_timer_time": seconds,
              "total_distance": speed * seconds, "avg_heart_rate": heart,
              "max_heart_rate": heart + 5}
    lap = ("LAP", {**totals, "message_index": first_lap, "avg_cadence": 85})
    session = ("SESSION", {**totals, "first_lap_index": first_lap, "num_laps": 1})
    return records, lap, session


def run_fit(seconds=600, speed=2.5, **options):
    """A one-session running file."""
    records, lap, session = leg(0, seconds, speed, **options)
    return encode([*records, lap, session])


def rows_of(data, begin=0, only_one=False):
    return fit_detail.detail_rows(fit_detail.decode(data), ms(begin), only_one)


def test_run_laps_and_km_splits():
    laps, splits = rows_of(run_fit())  # 1500 m in 600 s
    assert len(laps) == 1
    lap = laps[0]
    assert (lap["distance_m"], lap["duration_s"], lap["moving_time_s"]) == (1500, 600, 600)
    assert (lap["avg_cadence_spm"], lap["avg_pace_s_per_km"]) == (170, 400)
    assert [(s["distance_m"], s["duration_s"]) for s in splits] == [(1000, 400), (500, 200)]
    assert [s["start_offset_s"] for s in splits] == [0, 400]
    assert splits[0]["avg_cadence_spm"] == 170 and splits[0]["avg_hr_bpm"] == 140
    assert sum(s["elevation_gain_m"] for s in splits) == pytest.approx(6, abs=1.1)


def test_paused_and_standing_time():
    """A 100 s pause is left out of durations; standing with the timer on is not moving."""
    def record(t, distance, speed):
        return ("RECORD", {"timestamp": at(t), "distance": distance, "enhanced_speed": speed,
                           "heart_rate": 140})

    def event(t, kind):
        return ("EVENT", {"timestamp": at(t), "event": "timer", "event_type": kind})

    totals = {"start_time": at(0), "timestamp": at(360), "sport": "running",
              "total_elapsed_time": 360, "total_timer_time": 260, "total_distance": 400}
    data = encode([
        event(0, "start"), record(0, 0.0, 2.0), record(100, 200.0, 2.0), event(100, "stop_all"),
        event(200, "start"), record(260, 200.0, 0.0), record(360, 400.0, 2.0),
        ("LAP", totals), ("SESSION", {**totals, "first_lap_index": 0, "num_laps": 1})])
    laps, splits = rows_of(data)
    assert (splits[0]["duration_s"], splits[0]["moving_time_s"]) == (260, 200)
    assert laps[0]["moving_time_s"] == pytest.approx(200, abs=1)


def test_pool_lengths_rests_drills_and_broken_length_times():
    def length(t, seconds, index, kind="active"):
        extra = {"total_strokes": 10, "swim_stroke": "breaststroke"} if kind == "active" else {}
        return ("LENGTH", {"start_time": at(t), "timestamp": at(t + 40), "message_index": index,
                           "total_elapsed_time": seconds, "total_timer_time": seconds,
                           "length_type": kind, **extra})

    def lap(t, seconds, metres, first, count, index):
        return ("LAP", {"start_time": at(t), "timestamp": at(t + seconds), "sport": "swimming",
                        "total_elapsed_time": seconds, "total_timer_time": seconds,
                        "total_distance": metres, "first_length_index": first,
                        "num_lengths": count, "message_index": index})

    data = encode([
        ("RECORD", {"timestamp": at(5), "heart_rate": 120}),
        ("RECORD", {"timestamp": at(35), "heart_rate": 140}),
        # The second length's time has wrapped below zero; the lap time is still right.
        length(0, 30.0, 0), length(30, 4294960.0, 1), length(65, 20.0, 2, "idle"),
        lap(0, 65, 50, 0, 2, 0), lap(65, 20, 0, 2, 0, 1), lap(85, 60, 100, 3, 0, 2),
        ("SESSION", {"start_time": at(0), "timestamp": at(145), "sport": "swimming",
                     "sub_sport": "lap_swimming", "total_elapsed_time": 145,
                     "total_timer_time": 145, "total_distance": 150, "pool_length": 25.0,
                     "first_lap_index": 0, "num_laps": 3})])
    laps, splits = rows_of(data)
    assert splits == []
    assert [(x["duration_s"], x["distance_m"], x["is_rest"]) for x in laps] == [
        (30, 25, 0), (35, 25, 0), (20, 0, 1), (60, 100, 0)]
    assert [x.get("swolf") for x in laps] == [40, 45, None, None]
    assert (laps[0]["avg_hr_bpm"], laps[1]["max_hr_bpm"]) == (120, 140)
    assert [x["lap_index"] for x in laps] == [0, 1, 2, 3]


def multisport():
    """A swim-free multisport file: a ride then a run, with distance counting on."""
    ride_records, ride_lap, ride = leg(0, 600, 8.0, sport="cycling", heart=130)
    run_records, run_lap, running = leg(700, 600, 2.5, first_lap=1, start_m=4800.0)
    return encode([*ride_records, *run_records, ride_lap, run_lap, ride, running])


def test_multisport_legs_get_their_own_laps_and_distance():
    data = multisport()
    ride_laps, ride_splits = rows_of(data, 0)
    run_laps, run_splits = rows_of(data, 700)
    assert (ride_laps[0]["distance_m"], ride_laps[0]["avg_cadence_spm"]) == (4800, 85)
    assert (run_laps[0]["distance_m"], run_laps[0]["avg_cadence_spm"]) == (1500, 170)
    assert run_laps[0]["start_offset_s"] == 0
    assert sum(s["distance_m"] for s in ride_splits) == 4800
    assert [s["distance_m"] for s in run_splits] == [1000, 500]
    with pytest.raises(fit_detail.FitError, match="no session"):
        rows_of(data, 5000, only_one=True)


@pytest.mark.parametrize("data", [b"", b"not a fit file" * 10, run_fit()[:-30]])
def test_damaged_files_are_refused(data):
    with pytest.raises(fit_detail.FitError):
        fit_detail.decode(data)


def three_runs(fake):
    """Three activities on the fake server, newest first: 3, 2, 1."""
    fake.data["activities"] = [
        activity(i, start=f"2025-03-0{i} 07:00:00", beginTimestamp=ms()) for i in (1, 2, 3)]
    fake.files = {i: zipped(run_fit()) for i in (1, 2, 3)}


def detail_sync(fake, limit=10, waits=None):
    return sync.sync(fake.db, START, END, client(fake, waits), detail_limit=limit)["detail"]


def requested(fake):
    return [int(c["path"].rsplit("/", 1)[1]) for c in fake.calls(FILES)]


def counts(fake):
    return [rows(fake, f"SELECT COUNT(*) FROM {t}")[0][0]
            for t in ("activities", "laps", "km_splits", "detail_status")]


def fit_files(fake):
    return sorted(p.name for p in (fake.db.parent / "fit").glob("*"))


def test_backfill_resumes_after_stopping_part_way(fake):
    three_runs(fake)
    fake.fail(f"{FILES}2", 500)
    detail = detail_sync(fake)
    assert (detail["added"], detail["pending"]) == (1, 2) and "HTTP 500" in detail["error"]
    assert requested(fake) == [3, 2] and fit_files(fake) == ["3.fit"]
    assert counts(fake)[0] == 3  # the summary sync was kept
    detail = detail_sync(fake)
    assert detail == {"added": 2, "unavailable": 0, "pending": 0, "error": None}
    assert requested(fake) == [3, 2, 2, 1]
    assert fit_files(fake) == ["1.fit", "2.fit", "3.fit"]


def test_limit_pause_and_stored_files(fake):
    three_runs(fake)
    waits = []
    assert detail_sync(fake, 2, waits)["pending"] == 1
    assert requested(fake) == [3, 2] and waits == [1]
    assert detail_sync(fake, 0)["pending"] == 1 and len(requested(fake)) == 2
    detail_sync(fake)
    before = counts(fake)
    assert before == [3, 3, 6, 3]
    # Storing again from fit/ downloads nothing, ignores the limit and duplicates nothing.
    con = sqlite3.connect(fake.db)
    with con:
        con.execute("DELETE FROM detail_status")
    con.close()
    assert detail_sync(fake, 1)["added"] == 3
    assert counts(fake) == before and len(requested(fake)) == 3


def test_renamed_activity_keeps_its_detail(fake):
    three_runs(fake)
    detail_sync(fake)
    fake.data["activities"][0]["activityName"] = "renamed"
    result = sync.sync(fake.db, START, END, client(fake), detail_limit=10)
    assert result["activities"] == {
        "fetched": 3, "skipped": 0, "start": START, "end": END,
        "added": 0, "updated": 1, "unchanged": 2}
    assert result["detail"]["added"] == 0 and len(requested(fake)) == 3


def test_parent_404_falls_back_to_the_leg(fake):
    fake.data["activities"] = [activity(11, parentId=10, beginTimestamp=ms(700))]
    fake.files = {11: zipped(run_fit())}  # one session, at a different time: still accepted
    assert detail_sync(fake)["added"] == 1
    assert requested(fake) == [10, 11] and fit_files(fake) == ["11.fit"]


def test_legs_share_the_parent_file(fake):
    fake.data["activities"] = [
        activity(11, "cycling", parentId=10, beginTimestamp=ms(0)),
        activity(12, parentId=10, beginTimestamp=ms(700))]
    fake.files = {10: zipped(multisport())}
    assert detail_sync(fake)["added"] == 2
    assert requested(fake) == [10] and fit_files(fake) == ["10.fit"]
    assert rows(fake, "SELECT activity_id, distance_m FROM laps ORDER BY 1") == [
        (11, 4800), (12, 1500)]


@pytest.mark.parametrize("body, reason", [
    (None, "404"), (b"", "not a readable zip"), (b"junk", "not a readable zip"),
    (zipped(b"x", "a.gpx"), "no FIT file"), (zipped(b"junk" * 20), "not a complete FIT"),
])
def test_unavailable_files_are_not_kept(fake, body, reason):
    three_runs(fake)
    if body is None:
        del fake.files[3]
    else:
        fake.files[3] = body
    detail = detail_sync(fake)
    assert (detail["added"], detail["unavailable"], detail["pending"]) == (2, 1, 0)
    assert reason in rows(fake, "SELECT reason FROM detail_status WHERE activity_id = 3")[0][0]
    assert fit_files(fake) == ["1.fit", "2.fit"]


@pytest.mark.parametrize("statuses", [(401, 401), (429,) * 4, (500,)])
def test_detail_failure_keeps_the_summary_and_leaks_nothing(fake, statuses, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    three_runs(fake)
    fake.fail(FILES, *statuses)
    result = call("sync_now", start=START, end=END)
    assert not result.is_error
    data = result.structured_content
    assert data["tables"]["activities"]["added"] == 3 and "detail" not in data["tables"]
    assert data["detail"]["pending"] == 3 and f"HTTP {statuses[0]}" in data["detail"]["error"]
    fake.fail(FILES, *statuses)
    assert sync.main(["--start", START, "--end", END]) == 0
    output = capsys.readouterr()
    assert "detail stopped early" in output.out
    everything = output.out + output.err + caplog.text + result.content[0].text
    for secret in (KEY, BODY, *fake.tokens):
        assert secret not in everything


def test_a_write_problem_does_not_fail_the_sync(fake):
    three_runs(fake)
    (fake.db.parent / "fit").write_text("in the way")
    result = sync.sync(fake.db, START, END, client(fake), detail_limit=10)
    assert "Could not store activity detail" in result["detail"]["error"]
    assert result["activities"]["added"] == 3 and result["detail"]["pending"] == 3


def test_import_from_export(tmp_path, fake, capsys):
    database = tmp_path / "import.db"
    con = garmin_db.connect(database)
    with con:
        for ident, raw in ((11, {"parentId": 10, "beginTimestamp": ms(0)}),
                           (12, {"parentId": 10, "beginTimestamp": ms(700)}),
                           (13, {"beginTimestamp": ms(90000)})):
            con.execute("INSERT INTO activities(activity_id, start_local, sport, source, raw)"
                        " VALUES(?, '2025-03-02 07:00:00', 'running', 'bulk_export', ?)",
                        (ident, json.dumps(raw)))
    con.close()
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("a_1.fit", multisport())
        z.writestr("a_2.fit", encode([], kind="monitoring_b"))
        z.writestr("a_3.fit", "not a fit file")
    export = tmp_path / "export.zip"
    with zipfile.ZipFile(export, "w") as z:
        z.writestr("DI/Uploaded/UploadedFiles_0-_Part1.zip", inner.getvalue())

    assert fit_detail.main([str(export), "--db", str(database)]) == 0
    assert capsys.readouterr().out.split() == [
        "stored", "2", "already", "done", "0", "unmatched", "1", "unreadable", "0"]
    before = database.read_bytes()
    assert fit_detail.import_export(export, database) == {
        "stored": 0, "already done": 2, "unmatched": 1, "unreadable": 0}
    assert database.read_bytes() == before
    assert [p.name for p in (tmp_path / "fit").glob("*")] == ["10.fit"]
    assert fit_detail.main([str(export), "--db", str(tmp_path / "none.db")]) == 1


OLD_SCHEMA = garmin_db.SCHEMA.split("CREATE TABLE IF NOT EXISTS laps")[0]
API_RAW = {
    "movingDuration": 1500.0, "elapsedDuration": 1800.0, "elevationGain": 55.0,
    "elevationLoss": 40.0, "averageRunningCadenceInStepsPerMinute": 170.0,
    "maxRunningCadenceInStepsPerMinute": 190.0, "avgPower": 200, "maxPower": 400,
    "normPower": 210, "hrTimeInZone_1": 60.0, "hrTimeInZone_5": 30.0}
BULK_RAW = {
    "movingDuration": 1500000.0, "elapsedDuration": 1800000.0, "elevationGain": 5500.0,
    "elevationLoss": 4000.0, "avgDoubleCadence": 170.0, "maxDoubleCadence": 190.0,
    "avgPower": 200, "maxPower": 400, "normPower": 210, "hrTimeInZone_1": 60000.0,
    "hrTimeInZone_5": 30000.0}
EXPECTED = (1500, 1800, 55, 40, 170, 190, 200, 400, 210, 60, None, None, None, 30)


def test_old_database_is_migrated_from_both_sources(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA)
    with con:
        for ident, source, raw in ((1, "personal_api", API_RAW), (2, "bulk_export", BULK_RAW),
                                   (3, "bulk_export", {"movingDuration": 0.0})):
            con.execute("INSERT INTO activities(activity_id, start_local, sport, source, raw)"
                        " VALUES(?, '2025-03-02 07:00:00', 'running', ?, ?)",
                        (ident, source, json.dumps(raw)))
    con.close()
    monkeypatch.setenv("GARMIN_DB", str(path))
    for tool, arguments in (("activity_detail", {"latest": True}),
                            ("list_activities", {"start": START, "end": END}),
                            ("zone_summary", {"start": START, "end": END})):
        result = call(tool, **arguments)
        assert result.is_error and "sync" in result.content[0].text
    for _ in range(2):
        con = garmin_db.connect(path)
        found = con.execute(f"SELECT {', '.join(garmin_db.DERIVED_COLUMNS)} FROM activities "
                            "ORDER BY activity_id").fetchall()
        con.close()
        assert found == [EXPECTED, EXPECTED, (None,) * len(EXPECTED)]


def split(seconds, metres, heart):
    return {"distance_m": metres, "duration_s": seconds, "moving_time_s": seconds,
            "avg_hr_bpm": heart, "avg_pace_s_per_km": seconds / metres * 1000,
            "split_index": 0}


def test_half_split_divides_the_middle_split():
    both = server.halves([split(300, 1000, 130), split(360, 1000, 150), split(420, 1000, 160)])
    assert both["first_half"] == {
        "pace_s_per_km": 320.0, "avg_hr_bpm": pytest.approx((130 * 300 + 150 * 180) / 480, 0.1)}
    assert both["second_half"]["pace_s_per_km"] == 400.0
    assert server.halves([]) is None


def test_drift_and_why_it_is_left_out():
    steady = [split(400, 1000, 140), split(400, 1000, 140), split(400, 1000, 154),
              split(400, 1000, 154)]
    assert server.drift("running", 1800, 0.05, steady) == {"cardiac_drift_pct": 9.1}

    def reason(*arguments):
        return server.drift(*arguments)["cardiac_drift_left_out"]

    assert "30 minutes" in reason("running", 1799, 0, steady)
    assert "runs and rides" in reason("swimming", 3600, None, steady)
    assert "20%" in reason("running", 1800, 0.2, steady)
    assert "not steady" in reason("cycling", 1800, None,
                                  [split(300, 1000, 140), split(500, 1000, 140)])
    assert "full km" in reason("running", 1800, 0, [split(400, 1000, 140)])
    assert "heart rate" in reason("running", 1800, 0, [split(400, 1000, None)] * 2)


def test_extremes_skip_rests_and_partial_ends():
    def lap(index, seconds, metres, rest=0):
        return {"lap_index": index, "distance_m": metres, "is_rest": rest,
                "avg_pace_s_per_km": seconds / metres * 1000 if metres else None}

    found = server.extremes(
        [lap(0, 400, 1000), lap(1, 350, 1000), lap(2, 20, 200)], [], False)
    assert (found["fastest"]["lap_index"], found["slowest"]["lap_index"]) == (1, 0)
    pool = server.extremes([lap(0, 30, 25), lap(1, 60, 0, 1), lap(2, 35, 25)], [], True)
    assert pool["slowest"] == {"lap_index": 2, "pace_s_per_50m": 70.0}


@pytest.fixture
def synced(fake):
    """A half-hour run and a swim-free pair of weeks, synced with detail."""
    zones = {f"hrTimeInZone_{z}": s for z, s in zip(range(1, 6), (600, 900, 300, 0, 0))}
    fake.data["activities"] = [
        activity(1, start="2025-03-02 07:00:00", beginTimestamp=ms(), duration=2000.0,
                 distance=5000.0, movingDuration=1900.0, elapsedDuration=2100.0,
                 startLatitude=12.345678,
                 splitSummaries=[{"splitType": "RWD_RUN", "duration": 1900.0},
                                 {"splitType": "RWD_WALK", "duration": 100.0}], **zones),
        activity(2, "cycling", start="2025-03-03 07:00:00", duration=600.0)]
    fake.files = {1: zipped(run_fit(seconds=2000))}
    assert detail_sync(fake)["unavailable"] == 1
    return fake


def ok(tool, **arguments):
    result = call(tool, **arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def test_activity_detail(synced):
    result = ok("activity_detail", latest=True, sport="Running")
    assert (result["activity_id"], result["has_detail"]) == (1, True)
    assert (result["moving_time_min"], result["elapsed_time_min"],
            result["stopped_time_min"]) == (31.7, 35.0, 3.3)
    assert result["hr_zones"]["zone_2"] == {"min": 15.0, "share_pct": 50.0}
    assert (result["run_min"], result["walk_min"], result["stand_min"]) == (31.7, 1.7, 0.0)
    assert len(result["km_splits"]) == 5 and result["cardiac_drift_pct"] == 0.0
    assert result["halves"]["first_half"]["pace_s_per_km"] == 400.0
    assert result["laps"][0]["avg_cadence_spm"] == 170
    assert "raw" not in result["laps"][0] and "stroke_type" not in result["laps"][0]
    assert result["fastest_slowest"]["fastest"]["km_split_index"] == 0
    assert result["data_through"]["activities"] == "2025-03-03"
    text = json.dumps(result).lower()
    assert "latitude" not in text and "position" not in text and "12.34" not in text

    ride = ok("activity_detail", activity_id=2)
    assert ride["has_detail"] is False and "404" in ride["detail_note"]
    assert ride["laps"] == [] and ride["halves"] is None and ride["hr_zones"] is None
    assert "cardiac_drift_left_out" in ride


@pytest.mark.parametrize("arguments, message", [
    ({}, "exactly one"), ({"activity_id": 1, "latest": True}, "exactly one"),
    ({"activity_id": 99}, "No activity found"),
    ({"latest": True, "sport": "rowing"}, "No activity found"),
    ({"activity_id": 1, "sport": "running"}, "only applies"),
])
def test_activity_detail_errors(synced, arguments, message):
    result = call("activity_detail", **arguments)
    assert result.is_error and message in result.content[0].text


def test_zone_summary_and_list(synced):
    before = synced.db.read_bytes()
    weeks = ok("zone_summary", start="2025-03-01", end="2025-03-10")["weeks"]
    assert [w["week_start"] for w in weeks] == ["2025-02-24", "2025-03-03", "2025-03-10"]
    assert weeks[0]["share_zone_1_2_pct"] == 83.3 and weeks[0]["zone_2_min"] == 15.0
    assert (weeks[0]["moving_time_min"], weeks[0]["sessions_without_zone_data"]) == (31.7, 0)
    assert (weeks[1]["sessions"], weeks[1]["moving_time_min"], weeks[1]["zone_1_min"],
            weeks[1]["sessions_without_moving_time"],
            weeks[1]["sessions_without_zone_data"]) == (1, None, None, 1, 1)
    assert weeks[2]["sessions"] == 0 and weeks[2]["share_zone_1_2_pct"] is None
    listed = ok("list_activities", start=START, end=END)["activities"]
    assert (listed[0]["moving_time_min"], listed[0]["has_detail"]) == (31.7, True)
    assert listed[1]["has_detail"] is False and "moving_time_min" not in listed[1]
    ok("activity_detail", activity_id=1)
    assert synced.db.read_bytes() == before


def test_mistimed_lengths_lose_pace_for_their_whole_lap():
    def row(seconds):
        return {"duration_s": seconds, "avg_speed_mps": 25 / seconds,
                "avg_pace_s_per_km": seconds * 40, "swolf": seconds + 12}

    rest = {"duration_s": 20, "avg_speed_mps": None, "avg_pace_s_per_km": None, "swolf": None}
    good, bad, quick = [row(40), row(41)], [row(30), row(9)], [row(42), row(18)]
    fit_detail.drop_mistimed([good, [rest], bad, quick, [row(40)], [row(43)]])
    assert [r["swolf"] for r in good] == [52, 53]
    for r in bad + quick:  # over 2 m/s, and over twice the median
        assert r["swolf"] is r["avg_pace_s_per_km"] is r["avg_speed_mps"] is None
    assert [r["duration_s"] for r in bad] == [30, 9]
    fit_detail.drop_mistimed([])
