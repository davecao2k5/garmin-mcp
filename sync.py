"""Pull new data from the Garmin Personal API into the local SQLite database."""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from functools import partial
from pathlib import Path

import fit_detail
import garmin_db
from garmin_client import GarminClient, GarminError

LOOKBACK_DAYS = 3  # recent days get corrected by Garmin, so pull them again
FIRST_SYNC_DAYS = 30
DETAIL_LIMIT = 100  # FIT downloads per command line run
DOWNLOAD_PAUSE_S = 1
ROOT_SPORTS = ("running", "cycling", "swimming")
# Column names per table; the first KEY_SIZE columns identify a row.
COLUMNS = {
    "activities": garmin_db.ACTIVITY_COLUMNS,
    "sleep": ("day", "total_s", "deep_s", "light_s", "rem_s", "score"),
    "daily": ("day", "resting_hr", "avg_stress"),
    "hrv": ("day", "last_night_avg_ms", "weekly_avg_ms", "status"),
    "vo2max": ("day", "sport", "value"),
}
KEY_SIZE = {"activities": 1, "sleep": 1, "daily": 1, "hrv": 1, "vo2max": 2}


def parse_day(value, field):
    """Turn a date or YYYY-MM-DD string into a date, or explain what is wrong."""
    if isinstance(value, date):
        return value
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise GarminError(f"{field} must be a real date as YYYY-MM-DD, got {value!r}") from None


def number(value):
    """Keep a number; anything else counts as missing."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def text(value):
    """Keep a string; anything else counts as missing."""
    return value if isinstance(value, str) else None


def part(value):
    """Keep a nested object; anything else counts as empty."""
    return value if isinstance(value, dict) else {}


def day_of(record):
    """Return the record's calendar date, or None if it has no valid one."""
    try:
        return parse_day(record.get("calendarDate"), "calendarDate").isoformat()
    except GarminError:
        return None


def local_start(value):
    """Turn Garmin's local start time into the format the database uses, or None."""
    if not re.match(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", text(value) or ""):
        return None
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def sport_of(kind, parents):
    """Turn an activity type key into the same short sport names the export loader uses."""
    if kind == "strength_training":
        return "strength"
    seen, key = set(), kind
    while key in parents and key not in seen:
        if key in ROOT_SPORTS:
            return key
        seen.add(key)
        key = parents[key]
    # Reaching the top of the tree without a match means it is some other sport.
    if seen and key not in seen:
        return kind.lower()
    # Unknown key or a parent loop: guess from the name.
    lowered = kind.lower()
    if "motor" not in lowered:
        for word in (*ROOT_SPORTS, "biking"):
            if word in lowered:
                return "cycling" if word == "biking" else word
    return lowered


def activity_rows(parents, a):
    """Return the row for one activity, or nothing for parents, transitions and bad records."""
    kind = text(part(a.get("activityType")).get("typeKey")) or "unknown"
    start = local_start(a.get("startTimeLocal"))
    activity_id = a.get("activityId")
    if (a.get("isParent") is True or a.get("parent") is True or kind == "multi_sport"
            or kind.startswith("transition") or start is None
            or not re.fullmatch(r"\d{1,18}", str(activity_id))):
        return []
    return [(
        int(activity_id), start, sport_of(kind, parents), text(a.get("activityName")),
        number(a.get("duration")), number(a.get("distance")), number(a.get("averageHR")),
        number(a.get("maxHR")), number(a.get("calories")),
        number(a.get("activityTrainingLoad")), number(a.get("aerobicTrainingEffect")),
        text(a.get("trainingEffectLabel")), "personal_api",
        json.dumps(a, ensure_ascii=False, sort_keys=True),  # Garmin varies the key order
    )]


def sleep_score(record):
    """Find the overall sleep score, which may be a plain number or an object."""
    scores = part(record.get("sleepScores"))
    for name in ("overall", "overallScore"):
        value = scores.get(name)
        value = number(value.get("value") if isinstance(value, dict) else value)
        if value is not None:
            return value
    return None


def sleep_rows(r):
    """Return the sleep row for one day, or nothing if there is no total sleep."""
    stages = [number(r.get(k)) for k in
              ("deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds")]
    total = number(r.get("sleepTimeSeconds")) or sum(s for s in stages if s is not None)
    day = day_of(r)
    return [(day, total, *stages, sleep_score(r))] if day and total else []


def daily_rows(r):
    """Return the resting heart rate and stress row for one day."""
    resting = number(part(r.get("heartRate")).get("restingValue"))
    stress = number(part(r.get("stress")).get("avgLevel"))
    if stress is not None and stress < 0:  # negative means "not measured"
        stress = None
    day = day_of(r)
    return [(day, resting, stress)] if day and (resting, stress) != (None, None) else []


def hrv_rows(r):
    """Return the HRV row for one day."""
    values = (number(r.get("lastNightAvg")), number(r.get("weeklyAvg")), text(r.get("status")))
    day = day_of(r)
    return [(day, *values)] if day and values != (None, None, None) else []


def vo2max_rows(r):
    """Return one VO2 max row per sport present in an entry."""
    rows = []
    for sport in ("generic", "cycling", "rowing"):
        entry = part(r.get(sport))
        day, value = day_of(entry), number(entry.get("vo2MaxValue"))
        if day and value is not None:
            rows.append((day, sport, value))
    return rows


def latest_days(db_path):
    """Return each table's latest day, without creating a missing database."""
    latest = dict.fromkeys(COLUMNS)
    if not Path(db_path).is_file():
        return latest
    con = garmin_db.connect(db_path)
    try:
        for table in latest:
            column = "substr(start_local, 1, 10)" if table == "activities" else "day"
            value = con.execute(f"SELECT MAX({column}) FROM {table}").fetchone()[0]
            latest[table] = date.fromisoformat(value) if value else None
    finally:
        con.close()
    return latest


def date_ranges(latest, start, end, max_days):
    """Choose the dates to pull for each table; None means there is nothing to pull."""
    if start is None and max_days:
        newest = max((day for day in latest.values() if day), default=None)
        if newest and (end - newest).days + LOOKBACK_DAYS >= max_days:
            raise GarminError(f"The database is more than {max_days} days behind. Run "
                              "sync.py once in a terminal, or pass a start date.")
    ranges = {}
    for table, day in latest.items():
        first = start
        if first is None:
            first = (day - timedelta(days=LOOKBACK_DAYS) if day
                     else end - timedelta(days=FIRST_SYNC_DAYS))
            if max_days:  # one table can lag far behind, e.g. a rarely recorded VO2 max
                first = max(first, end - timedelta(days=max_days - 1))
        ranges[table] = (first, end) if first <= end else None
    return ranges


def store(con, table, rows):
    """Insert or update rows and count which ones were added, changed or already there."""
    columns, size = COLUMNS[table], KEY_SIZE[table]
    keys = columns[:size]
    # API activities replace the row; elsewhere a missing value never erases a stored one.
    new = "excluded.{c}" if table == "activities" else "COALESCE(excluded.{c}, {t}.{c})"
    updates = ", ".join(f"{c} = {new.format(c=c, t=table)}" for c in columns[size:])
    upsert = (f"INSERT INTO {table}({', '.join(columns)}) "
              f"VALUES({', '.join('?' * len(columns))}) "
              f"ON CONFLICT({', '.join(keys)}) DO UPDATE SET {updates}")
    find = f"SELECT * FROM {table} WHERE {' AND '.join(f'{k} = ?' for k in keys)}"
    counts = {"added": 0, "updated": 0, "unchanged": 0}
    for row in rows:
        old = con.execute(find, row[:size]).fetchone()
        con.execute(upsert, row)
        if old is None:
            counts["added"] += 1
        elif con.execute(find, row[:size]).fetchone() == old:
            counts["unchanged"] += 1
        else:
            counts["updated"] += 1
    return counts


def map_records(table, records, mapper):
    """Turn API records into unique rows and count the records that gave none."""
    rows, skipped = {}, 0
    for record in records:
        made = mapper(record) if isinstance(record, dict) else []
        skipped += not made
        for row in made:
            key = row[:KEY_SIZE[table]]
            old = rows.get(key, row)
            rows[key] = tuple(o if n is None else n for n, o in zip(row, old))
    return list(rows.values()), skipped


def fetch(client, ranges):
    """Download and convert everything, returning each table's rows and counts."""
    mappers = {"sleep": sleep_rows, "daily": daily_rows, "hrv": hrv_rows, "vo2max": vo2max_rows}
    results = {}
    for table, dates in ranges.items():
        records = getattr(client, table)(*dates) if dates else []
        if table == "activities":
            parents = {t["key"]: t.get("parent") for t in (client.activity_types()
                       if records else []) if isinstance(t, dict) and text(t.get("key"))}
            mappers[table] = partial(activity_rows, parents)
        rows, skipped = map_records(table, records, mappers[table])
        first, last = (d.isoformat() for d in dates) if dates else (None, None)
        results[table] = rows, {"fetched": len(records), "skipped": skipped,
                                "start": first, "end": last}
    return results


def download_fit(client, ids, failed, count):
    """Download the first id in ids that Garmin has a file for; return (id, FIT bytes)."""
    reason = "no file on Garmin (404)"
    for file_id in ids:
        if file_id in failed:
            reason = failed[file_id]
            continue
        if count["requests"]:
            client.pause(DOWNLOAD_PAUSE_S)
        count["requests"] += 1
        try:
            return file_id, fit_detail.fit_from_zip(client.download(file_id))
        except fit_detail.FitError as error:
            failed[file_id] = str(error)
            raise
        except GarminError as error:
            if error.status != 404:
                raise
            failed[file_id] = reason
    raise fit_detail.FitError(reason)


def detail_one(con, client, db_path, activity_id, raw, failed, count, limit):
    """Store one activity's laps and splits; return "added", "unavailable" or None if skipped."""
    ids = list(dict.fromkeys((fit_detail.file_id(activity_id, raw), activity_id)))
    try:
        stored = next((i for i in ids if fit_detail.fit_path(db_path, i).is_file()), None)
        if stored is not None:
            used, data = stored, fit_detail.fit_path(db_path, stored).read_bytes()
            messages = fit_detail.decode(data)
        else:
            if count["files"] >= limit:
                return None
            count["files"] += 1
            used, data = download_fit(client, ids, failed, count)
            try:
                messages = fit_detail.decode(data)
            except fit_detail.FitError as error:
                failed[used] = str(error)
                raise
            fit_detail.save_fit(fit_detail.fit_path(db_path, used), data)
        laps, splits = fit_detail.detail_rows(messages, raw.get("beginTimestamp"),
                                              only_one=used == activity_id)
    except fit_detail.FitError as error:
        with con:
            fit_detail.store(con, activity_id, "unavailable", str(error))
        return "unavailable"
    with con:
        fit_detail.store(con, activity_id, "done", laps=laps, splits=splits)
    return "added"


def fetch_detail(db_path, client, limit):
    """Fetch detail for pending activities, newest first, downloading at most limit files.

    Each activity is committed on its own, so a stopped run resumes. Never raises: a
    problem is reported in "error" and the rest stay pending.
    """
    result = {"added": 0, "unavailable": 0, "pending": None, "error": None}
    pending = ("FROM activities WHERE activity_id NOT IN "
               "(SELECT activity_id FROM detail_status)")
    try:
        con = garmin_db.connect(db_path)
        try:
            todo = con.execute(f"SELECT activity_id, raw {pending} "
                               "ORDER BY start_local DESC, activity_id DESC").fetchall()
            failed, count = {}, {"files": 0, "requests": 0}
            try:
                for activity_id, raw in todo if limit else ():
                    outcome = detail_one(con, client, db_path, activity_id, json.loads(raw),
                                         failed, count, limit)
                    if outcome:
                        result[outcome] += 1
            except GarminError as error:
                result["error"] = str(error)
            finally:
                result["pending"] = con.execute(f"SELECT COUNT(*) {pending}").fetchone()[0]
        finally:
            con.close()
    except Exception as error:  # the summary sync has committed; never fail it from here
        result["error"] = f"Could not store activity detail ({type(error).__name__})"
    return result


def sync(db_path, start=None, end=None, client=None, max_days=None, detail_limit=0):
    """Pull data from Garmin into the database and return counts for each table.

    Everything is downloaded before anything is written, and it is written in one
    transaction, so a failure leaves the database as it was. max_days limits the range.
    Then up to detail_limit FIT files are fetched for laps and splits; "detail" in the
    result says how that went.
    """
    today = date.today()
    start = None if start is None else parse_day(start, "start")
    end = today if end is None else parse_day(end, "end")
    if end > today:
        raise GarminError(f"end ({end}) must not be in the future")
    if start and start > end:
        raise GarminError(f"start ({start}) must not be after end ({end})")
    if start and max_days and (end - start).days >= max_days:
        raise GarminError(f"date range is too long: ask for at most {max_days} days")

    owned = None
    try:
        if client is None:
            client = owned = GarminClient()
        fetched = fetch(client, date_ranges(latest_days(db_path), start, end, max_days))
        con = garmin_db.connect(db_path)
        try:
            with con:  # commits on success, rolls back on any error
                result = {table: {**counts, **store(con, table, rows)}
                          for table, (rows, counts) in fetched.items()}
                garmin_db.fill_derived(con)
        finally:
            con.close()
        result["detail"] = fetch_detail(db_path, client, detail_limit)
        return result
    except (sqlite3.Error, ValueError, OverflowError) as error:
        raise GarminError(f"Could not update the database at {db_path}: "
                          f"{type(error).__name__}") from None
    finally:
        if owned:
            owned.__exit__()


def report(result):
    """Return one readable line per table, then one for activity detail."""
    lines = []
    for table, c in result.items():
        if table == "detail":
            continue
        span = f"{c['start']} to {c['end']}" if c["start"] else "already newer than end"
        lines.append(f"{table:<10} {span}: fetched {c['fetched']}, added {c['added']}, "
                     f"updated {c['updated']}, unchanged {c['unchanged']}, "
                     f"skipped {c['skipped']}")
    d = result["detail"]
    lines.append(f"detail     added {d['added']}, unavailable {d['unavailable']}, "
                 f"pending {d['pending']}")
    if d["error"]:
        lines.append(f"detail stopped early: {d['error']}")
    return lines


def main(argv=None):
    """Run the command line sync and return the exit code."""
    parser = argparse.ArgumentParser(description="Sync Garmin data into SQLite.")
    parser.add_argument("--start", help="first day, YYYY-MM-DD (default: since the last sync)")
    parser.add_argument("--end", help="last day, YYYY-MM-DD (default: today)")
    parser.add_argument("--db", default=os.environ.get("GARMIN_DB")
                        or Path(__file__).resolve().parent / "garmin.db")
    parser.add_argument("--detail-limit", type=int, default=DETAIL_LIMIT,
                        help="most FIT files to download for laps (default %(default)s, 0: none)")
    args = parser.parse_args(argv)
    if args.detail_limit < 0:
        parser.error("--detail-limit must be 0 or more")
    try:
        result = sync(args.db, args.start, args.end, detail_limit=args.detail_limit)
    except GarminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print("\n".join(report(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
