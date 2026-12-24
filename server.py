"""MCP server (stdio) over the Garmin SQLite database. It never writes to Garmin."""

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

import garmin_db
from garmin_client import GarminError
from sync import sync

EASY_LABELS = ("AEROBIC_BASE", "RECOVERY")
# In a week comparison, these count as 0 when a sport or pool length is absent.
COUNTS = {"sessions", "time_h", "distance_km", "runs", "nights", "nights_under_6h"}
MAX_DAYS = 366
SYNC_DETAIL_LIMIT = 10  # FIT downloads per sync_now, so a chat call stays short
ZONES = range(1, 6)
# Cardiac drift only means something for a long enough session at a steady effort.
DRIFT_MIN_S = 30 * 60
MAX_WALK_STAND_SHARE = 0.10  # of a run's time
MAX_PACE_VARIATION = 0.10  # standard deviation / mean of the full km paces
FULL_KM_M = 999
PARTIAL_LAP = 0.95  # a last lap shorter than this share of the usual one is partial
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
SYNCING = threading.Lock()

server = MCPServer(
    "garmin",
    log_level="WARNING",
    instructions=(
        "Garmin training, sleep and recovery data from a local database. Nothing here "
        "writes to Garmin; sync_now updates the local database. The database only holds "
        "what has been loaded or synced into it. Every result has data_through, the "
        "latest date loaded for activities, sleep and daily data. activity_detail gives laps, "
        "km splits, heart rate zones and drift for one session; zone_summary gives weekly time "
        "in each zone. Days after that date are "
        "not synced yet: do not read them as rest days or missing training. If "
        "data_through is behind the dates you need, suggest or call sync_now."
    ),
)


def db_path():
    """Return where the database file is."""
    return Path(os.environ.get("GARMIN_DB") or Path(__file__).with_name("garmin.db")).resolve()


@contextmanager
def open_db():
    """Open the database read-only for one tool call, then close it."""
    path = db_path()
    if not path.is_file():
        raise ToolError(f"Database not found at {path}. Call sync_now, load a Garmin export "
                        "with garmin_db.py, or set GARMIN_DB to the database file.")
    try:
        con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            con.row_factory = sqlite3.Row
            yield con
        finally:
            con.close()
    except sqlite3.Error as error:
        raise ToolError(f"Could not read the database at {path}: {error}") from error


def parse_date(text, field):
    """Turn a YYYY-MM-DD string into a date, or explain what is wrong."""
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError
        return date.fromisoformat(text)
    except ValueError:
        raise ToolError(f"{field} must be a real date as YYYY-MM-DD, got {text!r}") from None


def parse_range(start, end):
    """Check an inclusive date range and return it as two ISO strings."""
    first, last = parse_date(start, "start"), parse_date(end, "end")
    if first > last:
        raise ToolError(f"start ({start}) must not be after end ({end})")
    if (last - first).days >= MAX_DAYS:
        raise ToolError(f"date range is too long: ask for at most {MAX_DAYS} days")
    return first.isoformat(), last.isoformat()


def data_through(con):
    """Return the latest date loaded in each main table."""
    latest = {"activities": "substr(start_local, 1, 10)", "sleep": "day", "daily": "day"}
    return {table: con.execute(f"SELECT MAX({day}) FROM {table}").fetchone()[0]
            for table, day in latest.items()}


def activities_between(con, start, end, sport=None):
    """Return activity rows in an inclusive date range, oldest first."""
    sql = "SELECT * FROM activities WHERE substr(start_local, 1, 10) BETWEEN ? AND ?"
    args = [start, end]
    if sport:
        sql += " AND sport = ?"
        args.append(sport.strip().lower())
    return con.execute(sql + " ORDER BY start_local, activity_id", args).fetchall()


def require_detail_schema(con):
    """Explain what to do if the database predates activity detail."""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if garmin_db.missing_columns(con) or not {"laps", "km_splits", "detail_status"} <= tables:
        raise ToolError("This database has no activity detail yet. Call sync_now (or run "
                        "sync.py) once to update it, then try again.")


def pool_swim(row):
    """Read pool length, SWOLF and active swim time from raw JSON; None if not a pool swim."""
    if row["sport"] != "swimming":
        return None
    raw = json.loads(row["raw"])
    if not raw.get("poolLength"):
        return None
    api = row["source"] == "personal_api"
    swolf = raw.get("averageSwolf" if api else "avgSwolf")
    speed = raw.get("averageSpeed" if api else "avgSpeed")
    moving = raw.get("movingDuration")
    if not api:  # the bulk export uses tenths of m/s and milliseconds
        speed = speed * 10 if speed else speed
        moving = moving / 1000 if moving else moving

    metres, limit = row["distance_m"], row["duration_s"]
    seconds = None
    if metres and metres > 0:
        # Garmin sometimes stores a corrupt speed, so reject times longer than the session.
        for candidate in (metres / speed if speed and speed > 0 else None, moving):
            if candidate and candidate > 0 and (not limit or candidate <= limit * 1.01):
                seconds = candidate
                break
    return {
        "pool_length_m": round(raw["poolLength"] / 100, 2),  # cm in both sources
        "swolf": swolf or None,
        "seconds": seconds,
        "metres": metres if seconds else None,
    }


def pace_per_50m(seconds, metres):
    """Return seconds per 50 m, or None without usable time and distance."""
    return round(seconds / metres * 50, 1) if seconds and metres else None


def mean(values, digits=1):
    """Average the values that exist, or None if there are none."""
    known = [v for v in values if v is not None]
    return round(sum(known) / len(known), digits) if known else None


def summary_item(a):
    """Return the summary fields shared by list_activities and activity_detail."""
    item = {
        "activity_id": a["activity_id"],
        "date": a["start_local"][:10],
        "start_time": a["start_local"][11:],
        "sport": a["sport"],
        "name": a["name"],
        "duration_min": total([a["duration_s"]], 60, 1),
        "distance_km": total([a["distance_m"]], 1000),
        "avg_hr_bpm": mean([a["avg_hr"] or None], 0),
        "max_hr_bpm": mean([a["max_hr"] or None], 0),
        "training_effect": a["te_label"],
    }
    swim = pool_swim(a)
    if swim:
        item["swolf"] = swim["swolf"]
        item["pool_length_m"] = swim["pool_length_m"]
        item["pace_s_per_50m"] = pace_per_50m(swim["seconds"], swim["metres"])
    return item


def cadence_unit(sport):
    """Rides count revolutions per minute; everything else steps per minute."""
    return "rpm" if sport == "cycling" else "spm"


def present(fields):
    """Leave out the fields with no value."""
    return {k: v for k, v in fields.items() if v is not None}


def total(values, divisor, digits=2):
    """Add up the values that exist and convert units, or None if there are none."""
    known = [v for v in values if v is not None]
    return round(sum(known) / divisor, digits) if known else None


@server.tool(annotations=READ_ONLY)
def weekly_summary(week_start: str) -> dict[str, Any]:
    """Summarise one Monday-to-Sunday week: training per sport, easy-run heart rate, pool swims, sleep and resting HR.

    Use for "how was my week" and before planning training. week_start is YYYY-MM-DD; any day
    is moved back to its Monday. Easy runs are those labelled aerobic base or recovery.
    pool_swims is split by pool length because SWOLF from different pool lengths cannot be
    compared or averaged; open water swims are not in it. Dates after data_through are not
    synced yet, so an empty or thin week there does not mean no training.
    """
    day = parse_date(week_start, "week_start")
    monday = day - timedelta(days=day.weekday())
    start, end = monday.isoformat(), (monday + timedelta(days=6)).isoformat()
    with open_db() as con:
        activities = activities_between(con, start, end)
        nights = [r[0] for r in con.execute(
            "SELECT total_s FROM sleep WHERE day BETWEEN ? AND ? AND total_s IS NOT NULL",
            (start, end))]
        resting = [r[0] for r in con.execute(
            "SELECT resting_hr FROM daily WHERE day BETWEEN ? AND ?", (start, end))]
        through = data_through(con)

    sports = {}
    for sport in sorted({a["sport"] for a in activities}):
        rows = [a for a in activities if a["sport"] == sport]
        sports[sport] = {
            "sessions": len(rows),
            "time_h": total((a["duration_s"] for a in rows), 3600),
            "distance_km": total((a["distance_m"] for a in rows), 1000),
        }

    easy = [a for a in activities if a["sport"] == "running" and a["te_label"] in EASY_LABELS]

    pools = {}
    for swim in filter(None, map(pool_swim, activities)):
        pools.setdefault(swim["pool_length_m"], []).append(swim)
    pool_swims = {
        f"{length:g}m": {
            "sessions": len(swims),
            "avg_swolf": mean(s["swolf"] for s in swims),
            "pace_s_per_50m": pace_per_50m(sum(s["seconds"] or 0 for s in swims),
                                           sum(s["metres"] or 0 for s in swims)),
        }
        for length, swims in sorted(pools.items())
    }

    return {
        "week_start": start,
        "week_end": end,
        "sports": sports,
        "easy_run": {"runs": len(easy), "avg_hr_bpm": mean(a["avg_hr"] or None for a in easy)},
        "pool_swims": pool_swims,
        "sleep": {
            "nights": len(nights),
            "avg_h": mean((s / 3600 for s in nights), 2),
            "nights_under_6h": sum(s < 6 * 3600 for s in nights),
        },
        "resting_hr_avg_bpm": mean(resting),
        "data_through": through,
    }


@server.tool(annotations=READ_ONLY)
def list_activities(start: str, end: str, sport: str | None = None) -> dict[str, Any]:
    """List individual activities between two dates (inclusive), oldest first.

    Use to see which sessions were done and when. Dates are YYYY-MM-DD, at most 366 days.
    sport is optional, for example running, cycling, swimming or strength. training_effect is
    Garmin's label such as RECOVERY or TEMPO. Pool swims also have swolf, pool_length_m and
    pace; do not compare SWOLF across pool lengths. has_detail means activity_detail has laps
    for it. Dates after data_through are not synced yet, so no activities there does not mean
    no training.
    """
    start, end = parse_range(start, end)
    with open_db() as con:
        require_detail_schema(con)
        rows = activities_between(con, start, end, sport)
        done = {r[0] for r in con.execute(
            "SELECT activity_id FROM detail_status WHERE status = 'done'")}
        through = data_through(con)

    activities = []
    for a in rows:
        item = summary_item(a)
        item.update(present({
            "moving_time_min": total([a["moving_time_s"]], 60, 1),
            "elevation_gain_m": a["elevation_gain_m"],
            f"avg_cadence_{cadence_unit(a['sport'])}": mean([a["avg_cadence_spm"]], 0),
        }))
        item["has_detail"] = a["activity_id"] in done
        activities.append(item)
    return {"count": len(activities), "activities": activities, "data_through": through}


@server.tool(annotations=READ_ONLY)
def sleep_and_recovery(start: str, end: str) -> dict[str, Any]:
    """Return sleep, resting heart rate, stress and HRV for each day between two dates (inclusive).

    Use to judge recovery before placing hard sessions. Dates are YYYY-MM-DD, at most 366 days.
    Days with no data are left out, and a null field means it was not recorded. HRV last-night
    values are often missing from bulk exports. Dates after data_through are not synced yet,
    so missing days there do not mean the watch was not worn.
    """
    start, end = parse_range(start, end)
    queries = (
        "SELECT day, total_s / 3600.0 AS sleep_h, score AS sleep_score FROM sleep",
        "SELECT day, resting_hr AS resting_hr_bpm, avg_stress FROM daily",
        "SELECT day, last_night_avg_ms AS hrv_last_night_ms, "
        "weekly_avg_ms AS hrv_weekly_avg_ms FROM hrv",
    )
    fields = ("sleep_h", "sleep_score", "resting_hr_bpm", "avg_stress",
              "hrv_last_night_ms", "hrv_weekly_avg_ms")
    days = {}
    with open_db() as con:
        for query in queries:
            for row in con.execute(query + " WHERE day BETWEEN ? AND ?", (start, end)):
                values = dict(row)
                day = values.pop("day")
                days.setdefault(day, {}).update(values)
        through = data_through(con)

    entries = []
    for day, values in sorted(days.items()):
        if any(v is not None for v in values.values()):
            entry = {"date": day, **{f: values.get(f) for f in fields}}
            entry["sleep_h"] = mean([entry["sleep_h"]], 2)
            entries.append(entry)
    return {"days": entries, "data_through": through}


def difference(a, b):
    """Subtract a from b field by field through nested summaries."""
    result = {}
    for key in sorted(a.keys() | b.keys()):
        if isinstance(a.get(key, b.get(key)), dict):
            result[key] = difference(a.get(key, {}), b.get(key, {}))
        else:
            absent = 0 if key in COUNTS else None
            x, y = a.get(key, absent), b.get(key, absent)
            result[key] = None if x is None or y is None else round(y - x, 2)
    return result


@server.tool(annotations=READ_ONLY)
def compare_weeks(week_a: str, week_b: str) -> dict[str, Any]:
    """Compare two weeks: both weekly summaries plus difference, which is week_b minus week_a.

    Use for trends such as easy-run heart rate, SWOLF, sleep or training volume. Pass the
    earlier week as week_a so a positive difference means an increase. Each date is moved back
    to its Monday. A null difference means one week has no value. Check data_through first: a
    week that is after it or only partly synced will look like a drop that did not happen.
    """
    a, b = weekly_summary(week_a), weekly_summary(week_b)
    skip = {"week_start", "week_end", "data_through"}
    changes = difference(*({k: v for k, v in week.items() if k not in skip} for week in (a, b)))
    through = a.pop("data_through")
    b.pop("data_through")
    return {"week_a": a, "week_b": b, "difference": changes, "data_through": through}


def lap_fields(row, sport, pool):
    """Return one lap or km split for output, without empty fields or raw JSON."""
    fields = dict(row)
    for key in ("activity_id", "raw"):
        fields.pop(key, None)
    rest = fields.pop("is_rest", 0)
    if pool:
        fields["is_rest"] = bool(rest)
    fields[f"avg_cadence_{cadence_unit(sport)}"] = fields.pop("avg_cadence_spm", None)
    return present({k: round(v, 1) if isinstance(v, float) and k != "avg_speed_mps" else v
                    for k, v in fields.items()})


def halves(splits):
    """Return pace and HR for each half by distance, dividing the split at the midpoint."""
    distance = sum(s["distance_m"] or 0 for s in splits)
    if not distance:
        return None
    middle, covered = distance / 2, 0.0
    sums = [{"time": 0.0, "distance": 0.0, "hr": []} for _ in range(2)]
    for s in splits:
        metres = s["distance_m"] or 0
        if metres > 0:
            share = min(1.0, max(0.0, (middle - covered) / metres))
        else:
            share = 1.0 if covered < middle else 0.0
        seconds = s["moving_time_s"] or s["duration_s"] or 0
        for half, part in zip(sums, (share, 1 - share)):
            half["time"] += seconds * part
            half["distance"] += metres * part
            if s["avg_hr_bpm"] and seconds * part > 0:
                half["hr"].append((s["avg_hr_bpm"], seconds * part))
        covered += metres

    result = {}
    for name, half in zip(("first_half", "second_half"), sums):
        weight = sum(w for _, w in half["hr"])
        result[name] = {
            "pace_s_per_km": round(half["time"] / half["distance"] * 1000, 1)
            if half["time"] and half["distance"] else None,
            "avg_hr_bpm": round(sum(h * w for h, w in half["hr"]) / weight, 1)
            if weight else None,
        }
    return result


def drift(sport, duration_s, walk_stand_share, splits):
    """Return cardiac drift in percent, or why it is not worked out.

    Efficiency is speed per heartbeat; drift is how much of it the second half lost, so a
    positive value means heart rate rose relative to pace.
    """
    def left_out(reason):
        return {"cardiac_drift_left_out": reason}

    if sport not in ("running", "cycling"):
        return left_out("only worked out for runs and rides")
    if not duration_s or duration_s < DRIFT_MIN_S:
        return left_out("shorter than 30 minutes")
    if walk_stand_share is not None and walk_stand_share > MAX_WALK_STAND_SHARE:
        return left_out(f"walking and standing were {walk_stand_share:.0%} of the run")
    paces = [s["avg_pace_s_per_km"] for s in splits
             if (s["distance_m"] or 0) >= FULL_KM_M and s["avg_pace_s_per_km"]]
    if len(paces) < 2:
        return left_out("fewer than two full km splits")
    average = sum(paces) / len(paces)
    variation = (sum((p - average) ** 2 for p in paces) / len(paces)) ** 0.5 / average
    if variation > MAX_PACE_VARIATION:
        return left_out(f"effort was not steady: km pace varied by {variation:.0%}")
    both = halves(splits)
    values = [(h["pace_s_per_km"], h["avg_hr_bpm"]) for h in both.values()]
    if not all(pace and heart for pace, heart in values):
        return left_out("no heart rate or pace for one half")
    first, second = (1000 / pace / heart for pace, heart in values)
    return {"cardiac_drift_pct": round((first - second) / first * 100, 1)}


def extremes(laps, splits, pool):
    """Return the fastest and slowest lap, or km split, leaving out rests and partial ends."""
    def usable(rows):
        rows = [r for r in rows if not r["is_rest"]] if pool else list(rows)
        if len(rows) > 1:
            earlier = sorted(r["distance_m"] or 0 for r in rows[:-1])
            if (rows[-1]["distance_m"] or 0) < PARTIAL_LAP * earlier[len(earlier) // 2]:
                rows.pop()
        return [r for r in rows if r["avg_pace_s_per_km"] and r["distance_m"]]

    kind, rows = "lap", usable(laps)
    if len(rows) < 2:
        kind, rows = "km_split", [r for r in usable(splits) if r["distance_m"] >= FULL_KM_M]
    if len(rows) < 2:
        return None

    def brief(row):
        item = {f"{kind}_index": row["lap_index" if kind == "lap" else "split_index"]}
        if pool:
            item["pace_s_per_50m"] = round(row["avg_pace_s_per_km"] / 20, 1)
        else:
            item["pace_s_per_km"] = round(row["avg_pace_s_per_km"], 1)
        return item

    pace = lambda row: row["avg_pace_s_per_km"]
    return {"fastest": brief(min(rows, key=pace)), "slowest": brief(max(rows, key=pace))}


def swim_thirds(laps):
    """Return SWOLF and pace for the first and last third by distance, and the rests."""
    swum = [r for r in laps if not r["is_rest"] and r["distance_m"]]
    rests = [r for r in laps if r["is_rest"]]
    distance = sum(r["distance_m"] for r in swum)
    thirds, covered = {"first_third": [], "last_third": []}, 0.0
    for row in swum:
        middle = covered + row["distance_m"] / 2
        if middle <= distance / 3:
            thirds["first_third"].append(row)
        elif middle >= distance * 2 / 3:
            thirds["last_third"].append(row)
        covered += row["distance_m"]
    result = {
        name: {"swolf": mean(r["swolf"] for r in rows),
               "pace_s_per_50m": pace_per_50m(
                   sum(r["duration_s"] for r in rows if r["avg_pace_s_per_km"]),
                   sum(r["distance_m"] for r in rows if r["avg_pace_s_per_km"]))}
        for name, rows in thirds.items()
    }
    result["lengths"] = len(swum)
    result["mistimed_lengths_left_out"] = sum(not r["avg_pace_s_per_km"] for r in swum)
    result["total_rest_s"] = round(sum(r["duration_s"] or 0 for r in rests), 1)
    result["rests"] = len(rests)
    return result


def run_walk_stand(row):
    """Return seconds spent running, walking and standing from Garmin's split summaries."""
    names = {"RWD_RUN": "run", "RWD_WALK": "walk", "RWD_STAND": "stand",
             17: "run", 18: "walk", 22: "stand"}  # the bulk export uses the numbers
    seconds = {}
    for split in json.loads(row["raw"]).get("splitSummaries") or []:
        name = names.get(split.get("splitType", split.get("type")))
        if name and split.get("duration") is not None:  # seconds in both sources
            seconds[name] = seconds.get(name, 0) + split["duration"]
    return seconds


def zone_times(seconds):
    """Return minutes and share of zone time for each of the five zones, or None."""
    whole = sum(s or 0 for s in seconds)
    if not whole:
        return None
    return {f"zone_{zone}": {"min": round((s or 0) / 60, 1),
                             "share_pct": round((s or 0) / whole * 100, 1)}
            for zone, s in zip(ZONES, seconds)}


@server.tool(annotations=READ_ONLY)
def activity_detail(activity_id: int | None = None, latest: bool = False,
                    sport: str | None = None) -> dict[str, Any]:
    """Return what happened inside one session: laps, km splits, HR zones and derived figures.

    Give either activity_id (from list_activities) or latest=true for the newest session,
    optionally of one sport such as running. Zone shares are of the time in zones 1-5; time
    below zone 1 is not counted. stopped_time_min is elapsed minus moving time; for pool swims
    it is mostly wall rest and is called rest_time_min. halves splits the distance in two.
    cardiac_drift_pct is positive when heart rate rose relative to pace, and is only given for
    steady runs and rides of 30 minutes or more. Pool lengths the watch mistimed have no pace or
    SWOLF; if mistimed_lengths_left_out is a large part of lengths, do not draw conclusions
    from single lengths or thirds. has_detail false means laps and km splits are
    missing; detail_note says why.
    """
    if (activity_id is None) != bool(latest):
        raise ToolError("Give exactly one of activity_id or latest=true.")
    if sport and not latest:
        raise ToolError("sport only applies with latest=true.")
    with open_db() as con:
        require_detail_schema(con)
        if latest:
            sql, args = "SELECT * FROM activities", []
            if sport:
                sql, args = sql + " WHERE sport = ?", [sport.strip().lower()]
            a = con.execute(sql + " ORDER BY start_local DESC, activity_id DESC LIMIT 1",
                            args).fetchone()
        else:
            a = con.execute("SELECT * FROM activities WHERE activity_id = ?",
                            (activity_id,)).fetchone()
        if a is None:
            raise ToolError("No activity found" + (f" with id {activity_id}." if not latest
                                                   else f" for sport {sport!r}."))
        key = (a["activity_id"],)
        laps = con.execute(
            "SELECT * FROM laps WHERE activity_id = ? ORDER BY lap_index", key).fetchall()
        splits = con.execute(
            "SELECT * FROM km_splits WHERE activity_id = ? ORDER BY split_index", key).fetchall()
        status = con.execute(
            "SELECT status, reason FROM detail_status WHERE activity_id = ?", key).fetchone()
        through = data_through(con)

    pool = pool_swim(a) is not None
    unit = cadence_unit(a["sport"])
    moving, elapsed = a["moving_time_s"], a["elapsed_time_s"]
    idle = None if moving is None or elapsed is None else max(0, elapsed - moving)
    result = summary_item(a)
    result.update({
        "calories": mean([a["calories"]], 0),
        "training_load": mean([a["training_load"]]),
        "aerobic_te": a["aerobic_te"],
        "moving_time_min": total([moving], 60, 1),
        "elapsed_time_min": total([elapsed], 60, 1),
        "rest_time_min" if pool else "stopped_time_min": total([idle], 60, 1),
        "elevation_gain_m": a["elevation_gain_m"],
        "elevation_loss_m": a["elevation_loss_m"],
        f"avg_cadence_{unit}": mean([a["avg_cadence_spm"]], 0),
        f"max_cadence_{unit}": mean([a["max_cadence_spm"]], 0),
        "avg_power_w": a["avg_power_w"],
        "max_power_w": a["max_power_w"],
        "normalized_power_w": a["normalized_power_w"],
        "hr_zones": zone_times([a[f"hr_zone{zone}_s"] for zone in ZONES]),
    })

    walk_stand_share = None
    if a["sport"] == "running":
        seconds = run_walk_stand(a)
        if sum(seconds.values()):
            walk_stand_share = 1 - seconds.get("run", 0) / sum(seconds.values())
            for name in ("run", "walk", "stand"):
                result[f"{name}_min"] = round(seconds.get(name, 0) / 60, 1)

    done = status is not None and status["status"] == "done"
    result["has_detail"] = done
    if status is None:
        result["detail_note"] = "Laps are not fetched yet; call sync_now."
    elif not done:
        result["detail_note"] = f"Laps are unavailable: {status['reason']}."
    result["laps"] = [lap_fields(row, a["sport"], pool) for row in laps]
    result["km_splits"] = [lap_fields(row, a["sport"], False) for row in splits]

    result["halves"] = halves(splits)
    result.update(drift(a["sport"], a["duration_s"], walk_stand_share, splits))
    result["fastest_slowest"] = extremes(laps, splits, pool)
    if pool and laps:
        result["swim_thirds"] = swim_thirds(laps)
    result["data_through"] = through
    return result


@server.tool(annotations=READ_ONLY)
def zone_summary(start: str, end: str, sport: str | None = None) -> dict[str, Any]:
    """Return time in each heart rate zone per Monday week between two dates (inclusive).

    Use to check that easy training stays easy. Dates are YYYY-MM-DD, at most 366 days; only
    sessions inside them count, so the first and last week may be partial. share_zone_1_2_pct
    and the zone minutes come from the time in zones 1-5, not from moving time (swim zones
    include wall rest), and time below zone 1 is not included. moving_time_min adds only
    sessions where it is known; sessions_without_moving_time says how many are not. Dates
    after data_through are not synced yet, so an empty week there does not mean rest.
    """
    start, end = parse_range(start, end)
    with open_db() as con:
        require_detail_schema(con)
        rows = activities_between(con, start, end, sport)
        through = data_through(con)

    first = date.fromisoformat(start)
    monday = first - timedelta(days=first.weekday())
    weeks = []
    while monday <= date.fromisoformat(end):
        last = monday + timedelta(days=6)
        found = [a for a in rows
                 if monday.isoformat() <= a["start_local"][:10] <= last.isoformat()]
        zoned = [a for a in found if any(a[f"hr_zone{zone}_s"] for zone in ZONES)]
        seconds = [sum(a[f"hr_zone{zone}_s"] or 0 for a in zoned) for zone in ZONES]
        whole = sum(seconds)
        weeks.append({
            "week_start": monday.isoformat(),
            "sessions": len(found),
            "moving_time_min": total((a["moving_time_s"] for a in found), 60, 1),
            "sessions_without_moving_time": sum(a["moving_time_s"] is None for a in found),
            **{f"zone_{zone}_min": round(s / 60, 1) if zoned else None
               for zone, s in zip(ZONES, seconds)},
            "share_zone_1_2_pct": round(sum(seconds[:2]) / whole * 100, 1) if whole else None,
            "sessions_without_zone_data": len(found) - len(zoned),
        })
        monday += timedelta(days=7)
    return {"weeks": weeks, "data_through": through}


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                         idempotent_hint=True, open_world_hint=True))
def sync_now(start: str | None = None, end: str | None = None) -> dict[str, Any]:
    """Fetch new data from Garmin into the local database. Never writes to Garmin.

    Use when data_through is behind the dates you need. Leave start and end out to pull
    everything since the last sync (the last few days again, as Garmin corrects them).
    Dates are YYYY-MM-DD, at most 366 days, and end cannot be in the future. Returns
    per-table counts with the dates pulled, then detail, then data_through. detail covers laps
    for up to 10 activity files per call: added, unavailable, pending (call again for more)
    and error.
    """
    # The SDK runs plain functions in a worker thread, so other tools still answer.
    if not SYNCING.acquire(blocking=False):
        raise ToolError("A sync is already running. Wait for it to finish, then try again.")
    try:
        counts = sync(db_path(), start, end, max_days=MAX_DAYS, detail_limit=SYNC_DETAIL_LIMIT)
    except GarminError as error:
        raise ToolError(str(error)) from None
    finally:
        SYNCING.release()
    with open_db() as con:
        detail = counts.pop("detail")
        return {"tables": counts, "detail": detail, "data_through": data_through(con)}


if __name__ == "__main__":
    server.run()
