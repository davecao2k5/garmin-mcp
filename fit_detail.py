"""Turn Garmin FIT files into laps and km splits, and import them from an export zip."""

import argparse
import io
import json
import os
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from fnmatch import fnmatchcase
from pathlib import Path

from garmin_fit_sdk import Decoder, Stream

import garmin_db

MOVING_SPEED_MPS = 0.3  # faster than this counts as moving, which matches Garmin's own total
ELEVATION_NOISE_M = 1.0  # altitude must rise this much before it counts as climbing
MATCH_SECONDS = 2  # between a FIT session's start and the activity's beginTimestamp
MAX_SWIM_MPS = 2.0  # near world record sprint speed: a faster pool length was mistimed
MAX_SWIM_RATIO = 2.0  # as was one this many times faster than the swim's median length
MAX_FIT_BYTES = 50_000_000
STEP_SPORTS = ("running", "walking", "hiking")  # FIT cadence counts one leg for these

LAP_COLUMNS = (
    "lap_index", "start_offset_s", "duration_s", "moving_time_s", "distance_m", "avg_hr_bpm",
    "max_hr_bpm", "avg_pace_s_per_km", "avg_speed_mps", "avg_cadence_spm", "elevation_gain_m",
    "avg_power_w", "swim_strokes", "swolf", "stroke_type", "is_rest", "raw")
SPLIT_COLUMNS = (
    "split_index", "start_offset_s", "duration_s", "moving_time_s", "distance_m", "avg_hr_bpm",
    "avg_pace_s_per_km", "avg_cadence_spm", "elevation_gain_m", "avg_power_w")


class FitError(Exception):
    """Why an activity file gives no detail; safe to show."""


def decode(data):
    """Return the messages of a FIT file, checking that it is complete and undamaged."""
    try:
        decoder = Decoder(Stream.from_byte_array(bytearray(data)))
        if not (decoder.is_fit() and decoder.check_integrity()):
            raise FitError("file is not a complete FIT file")
        messages, errors = Decoder(Stream.from_byte_array(bytearray(data))).read()
    except FitError:
        raise
    except Exception:
        raise FitError("file could not be decoded") from None
    if errors or not messages.get("session_mesgs"):
        raise FitError("file could not be decoded")
    return messages


def file_type(data):
    """Return the FIT file type from its first file_id message, without decoding the rest."""
    found = []

    def listen(number, message):
        if number == 0:  # file_id comes first, so stop there
            found.append(message.get("type"))
            raise StopIteration

    try:
        Decoder(Stream.from_byte_array(bytearray(data))).read(mesg_listener=listen)
    except Exception:
        return None
    return found[0] if found else None


def read_member(archive, info):
    """Read one zip member into memory, refusing anything implausibly large."""
    if info.file_size > MAX_FIT_BYTES:
        raise FitError("file is too large")
    with archive.open(info) as member:
        data = member.read(MAX_FIT_BYTES + 1)
    if len(data) > MAX_FIT_BYTES:
        raise FitError("file is too large")
    return data


def fit_from_zip(blob):
    """Return the FIT file inside a downloaded zip, without extracting it to disk."""
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            for info in archive.infolist():
                if info.filename.lower().endswith(".fit"):
                    return read_member(archive, info)
    except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, OSError):
        raise FitError("download was not a readable zip") from None
    raise FitError("no FIT file in the download")


def file_id(activity_id, raw):
    """Return the id the original file is stored under: the parent's for a multisport leg."""
    parent = raw.get("parentId")
    return parent if isinstance(parent, int) and parent > 0 else activity_id


def fit_path(db_path, ident):
    """Return where a FIT file lives: in fit/ next to the database."""
    return Path(db_path).resolve().parent / "fit" / f"{int(ident)}.fit"


def save_fit(path, data):
    """Write a FIT file in one step, so a stopped run never leaves half a file."""
    path.parent.mkdir(exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def find_session(messages, begin_ms, only_one):
    """Return the session that starts at begin_ms; with only_one, a lone session will do."""
    sessions = messages["session_mesgs"]
    if only_one and len(sessions) == 1:
        return sessions[0]
    if isinstance(begin_ms, (int, float)):
        near = [(abs(s["start_time"].timestamp() - begin_ms / 1000), i)
                for i, s in enumerate(sessions) if s.get("start_time")]
        if near and min(near)[0] <= MATCH_SECONDS:
            return sessions[min(near)[1]]
    raise FitError("no session in the file starts at this activity's time")


def pauses(messages):
    """Return (from, to) epoch seconds for each time the timer was stopped."""
    found, stopped = [], None
    for event in sorted((e for e in messages.get("event_mesgs", []) if e.get("event") == "timer"),
                        key=lambda e: e["timestamp"]):
        stop = str(event.get("event_type")).startswith("stop")
        if stop and stopped is None:
            stopped = event["timestamp"].timestamp()
        elif not stop and stopped is not None:
            found.append((stopped, event["timestamp"].timestamp()))
            stopped = None
    if stopped is not None:
        found.append((stopped, float("inf")))
    return found


def overlap(a, b, c, d):
    """Return how many seconds the spans a-b and c-d share."""
    return max(0.0, min(b, d) - max(a, c))


def segments(messages, start, end):
    """Return the stretches between records: times, distances, timer seconds and readings."""
    records = [r for r in messages.get("record_mesgs", []) if r.get("timestamp")]
    base = 0.0  # in a multisport file, distance keeps counting across the legs
    if len(messages["session_mesgs"]) > 1:
        before = [r["distance"] for r in records
                  if r["timestamp"].timestamp() < start and r.get("distance") is not None]
        base = before[-1] if before else 0.0
        records = [r for r in records if start <= r["timestamp"].timestamp() <= end + 1]
    stops = pauses(messages)
    found, then, reached = [], start, 0.0
    for r in records:
        now = max(r["timestamp"].timestamp(), then)
        distance = r.get("distance")
        further = reached if distance is None else max(reached, distance - base)
        timer = (now - then) - sum(overlap(then, now, a, b) for a, b in stops)
        speed = r.get("enhanced_speed", r.get("speed"))
        if speed is None and distance is not None and timer > 0:
            speed = (further - reached) / timer
        found.append({
            "from": then, "to": now, "d0": reached, "d1": further, "timer": max(0.0, timer),
            "moving": None if speed is None else speed > MOVING_SPEED_MPS, "record": r})
        then, reached = now, further
    return found


def cadence(sport, value, fraction=0):
    """Return steps per minute for runs and walks, rpm for rides, otherwise None."""
    if not value:
        return None
    if sport in STEP_SPORTS:
        return (value + (fraction or 0)) * 2
    return value if sport == "cycling" else None


def weighted(pairs):
    """Average (value, weight) pairs, ignoring missing values; None if nothing weighs."""
    known = [(v, w) for v, w in pairs if v is not None and w > 0]
    weight = sum(w for _, w in known)
    return round(sum(v * w for v, w in known) / weight, 2) if weight else None


def pace(seconds, metres):
    """Return seconds per km, or None without both."""
    return round(seconds / metres * 1000, 2) if seconds and metres else None


def moving_between(parts, start, end):
    """Return the moving seconds inside a time window, or None if speed was never recorded."""
    moving, known = 0.0, False
    for part in parts:
        span = part["to"] - part["from"]
        shared = overlap(part["from"], part["to"], start, end)
        if shared and part["moving"] is not None:
            known = True
            moving += part["timer"] * shared / span * part["moving"]
    return round(moving, 2) if known else None


def raw_json(message):
    """Keep a whole message as JSON."""
    return json.dumps(message, default=str, ensure_ascii=False)


def lap_row(lap, sport, start, parts):
    """Return one row for a FIT lap message."""
    begin = lap["start_time"].timestamp()
    duration, distance = lap.get("total_timer_time"), lap.get("total_distance")
    moving = moving_between(parts, begin, begin + (lap.get("total_elapsed_time") or 0))
    if moving is not None and duration is not None:
        moving = min(moving, duration)
    speed = lap.get("enhanced_avg_speed", lap.get("avg_speed"))
    return {
        "start_offset_s": round(begin - start, 2), "duration_s": duration,
        "moving_time_s": moving, "distance_m": distance,
        "avg_hr_bpm": lap.get("avg_heart_rate"), "max_hr_bpm": lap.get("max_heart_rate"),
        "avg_pace_s_per_km": pace(moving or duration, distance), "avg_speed_mps": speed,
        "avg_cadence_spm": cadence(
            sport, lap.get("avg_running_cadence", lap.get("avg_cadence")),
            lap.get("avg_fractional_cadence")),
        "elevation_gain_m": lap.get("total_ascent"), "avg_power_w": lap.get("avg_power"),
        "is_rest": 0, "raw": raw_json(lap)}


def length_times(group, total):
    """Return the seconds of each length in one lap, adding up to the lap's timer time.

    Some watches write length times that overrun the lap, or negative ones that wrap to
    about 4294967 s. The lap time is sound, so then use the gaps between length starts.
    """
    written = [x.get("total_timer_time") or 0 for x in group]
    if total is None or abs(sum(written) - total) < 1:
        return written
    times = [(b["start_time"] - a["start_time"]).total_seconds() for a, b in zip(group, group[1:])]
    times.append(total - sum(times))
    if min(times) <= 0:
        times = [total / len(group)] * len(group)
    return [round(t, 3) for t in times]


def length_row(length, duration, pool_m, start, records):
    """Return one row for a pool length; an idle length is a rest."""
    begin = length["start_time"].timestamp()
    heart = [r["heart_rate"] for t, r in records
             if begin <= t < begin + duration and r.get("heart_rate")]
    rest = length.get("length_type") != "active"
    strokes = length.get("total_strokes")
    distance = 0.0 if rest else pool_m
    stroke = length.get("swim_stroke")
    return {
        "start_offset_s": round(begin - start, 2), "duration_s": duration,
        "distance_m": distance, "avg_hr_bpm": weighted((h, 1) for h in heart),
        "max_hr_bpm": max(heart, default=None),
        "avg_pace_s_per_km": pace(duration, distance),
        "avg_speed_mps": round(distance / duration, 3) if distance and duration else None,
        "swim_strokes": None if rest else strokes,
        "swolf": None if rest or strokes is None or not duration else round(duration + strokes),
        "stroke_type": None if rest or stroke is None else str(stroke),
        "is_rest": int(rest), "raw": raw_json(length)}


def drop_mistimed(groups):
    """Clear pace, speed and SWOLF for each lap that holds an impossibly fast length.

    The watch can split a lap's time wrongly between its lengths, so the others in that lap
    are wrong too. The recorded duration stays.
    """
    speeds = sorted(r["avg_speed_mps"] for rows in groups for r in rows if r["avg_speed_mps"])
    if not speeds:
        return
    limit = min(MAX_SWIM_MPS, MAX_SWIM_RATIO * speeds[len(speeds) // 2])
    for rows in groups:
        if any((r["avg_speed_mps"] or 0) > limit for r in rows):
            for r in rows:
                r.update(avg_pace_s_per_km=None, avg_speed_mps=None, swolf=None)


def pool_rows(messages, session, laps, start):
    """Return a pool swim's rows: each lap's lengths, or the lap itself if it has none."""
    lengths = messages.get("length_mesgs", [])
    records = [(r["timestamp"].timestamp(), r)
               for r in messages.get("record_mesgs", []) if r.get("timestamp")]
    pool_m = session.get("pool_length")
    rows, groups = [], []
    for lap in laps:
        first, count = lap.get("first_length_index"), lap.get("num_lengths") or 0
        distance = lap.get("total_distance")
        if first is None or (distance and not count):  # a drill, or a rest with no length
            rows.append({**lap_row(lap, "swimming", start, ()), "is_rest": int(not distance)})
            continue
        group = lengths[first:first + max(1, count)]  # a rest lap holds one idle length
        times = length_times(group, lap.get("total_timer_time"))
        groups.append([length_row(length, duration, pool_m, start, records)
                       for length, duration in zip(group, times)])
        rows += groups[-1]
    drop_mistimed(groups)
    return rows


def lap_rows(messages, session, start, parts):
    """Return the session's laps in time order: one per length in a pool, else one per lap."""
    first = session.get("first_lap_index") or 0
    count = session.get("num_laps")
    laps = messages.get("lap_mesgs", [])[first:None if count is None else first + count]
    if session.get("sub_sport") == "lap_swimming":
        rows = pool_rows(messages, session, laps, start)
    else:
        rows = [lap_row(lap, session.get("sport"), start, parts) for lap in laps]
    return [{**row, "lap_index": index} for index, row in enumerate(rows)]


def new_split(start):
    """Return an empty running total for one split."""
    return {"start": start, "timer": 0.0, "moving": 0.0, "speed_known": False, "distance": 0.0,
            "gain": 0.0, "hr": [], "cadence": [], "power": []}


def km_splits(session, start, parts):
    """Cut the records into 1 km splits, interpolating at each boundary; the last is partial."""
    if session.get("sub_sport") == "lap_swimming" or not parts or parts[-1]["d1"] <= 0:
        return []
    sport = session.get("sport")
    splits, split = [], new_split(start)
    reference, climbed = None, False
    for part in parts:
        r, length = part["record"], part["d1"] - part["d0"]
        done = 0.0  # share of this stretch already handed out
        while done < 1:
            boundary = (len(splits) + 1) * 1000
            share = 1 - done
            if length > 0 and part["d1"] > boundary:
                share = max(0.0, (boundary - part["d0"]) / length - done)
            seconds = part["timer"] * share
            split["timer"] += seconds
            split["distance"] += length * share
            if part["moving"] is not None:
                split["speed_known"] = True
                split["moving"] += seconds * part["moving"]
            split["hr"].append((r.get("heart_rate"), seconds))
            split["cadence"].append(
                (cadence(sport, r.get("cadence"), r.get("fractional_cadence")), seconds))
            split["power"].append((r.get("power"), seconds))
            done += share
            if done < 1 - 1e-9:  # the boundary falls inside this stretch
                splits.append(split)
                split = new_split(part["from"] + (part["to"] - part["from"]) * done)
            else:
                break
        altitude = r.get("enhanced_altitude", r.get("altitude"))
        if altitude is not None:
            climbed = True
            if reference is None or reference - altitude > ELEVATION_NOISE_M:
                reference = altitude
            elif altitude - reference > ELEVATION_NOISE_M:
                split["gain"] += altitude - reference
                reference = altitude
    if split["distance"] >= 1 or not splits:
        splits.append(split)
    else:  # under a metre past the last full km: not worth its own split
        for key in ("timer", "moving", "distance", "gain"):
            splits[-1][key] += split[key]

    rows = []
    for index, s in enumerate(splits):
        duration = round(s["timer"], 2)
        moving = round(s["moving"], 2) if s["speed_known"] else None
        rows.append({
            "split_index": index, "start_offset_s": round(s["start"] - start, 2),
            "duration_s": duration, "moving_time_s": moving,
            "distance_m": round(s["distance"], 2), "avg_hr_bpm": weighted(s["hr"]),
            "avg_pace_s_per_km": pace(moving or duration, s["distance"]),
            "avg_cadence_spm": weighted(s["cadence"]),
            "elevation_gain_m": round(s["gain"], 1) if climbed else None,
            "avg_power_w": weighted(s["power"])})
    return rows


def detail_rows(messages, begin_ms, only_one=False):
    """Return (laps, km splits) for the activity that starts at begin_ms."""
    session = find_session(messages, begin_ms, only_one)
    try:
        start = session["start_time"].timestamp()
        end = start + session["total_elapsed_time"]
        parts = segments(messages, start, end)
        return lap_rows(messages, session, start, parts), km_splits(session, start, parts)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise FitError("file is missing data needed for laps") from None


def store(con, activity_id, status, reason=None, laps=(), splits=()):
    """Replace one activity's detail; the caller holds the transaction."""
    for table, columns, rows in (("laps", LAP_COLUMNS, laps),
                                 ("km_splits", SPLIT_COLUMNS, splits)):
        con.execute(f"DELETE FROM {table} WHERE activity_id = ?", (activity_id,))
        con.executemany(
            f"INSERT INTO {table}(activity_id, {', '.join(columns)}) "
            f"VALUES(?, {', '.join('?' * len(columns))})",
            [(activity_id, *(row.get(c) for c in columns)) for row in rows])
    con.execute("INSERT OR REPLACE INTO detail_status VALUES(?, ?, ?)",
                (activity_id, status, reason))


def export_files(archive):
    """Yield the bytes of each activity FIT file in an export zip."""
    for name in sorted(archive.namelist()):
        if not fnmatchcase(name.rsplit("/", 1)[-1], "*UploadedFiles*.zip"):
            continue
        with zipfile.ZipFile(io.BytesIO(archive.read(name))) as inner:
            for info in inner.infolist():
                if not info.filename.lower().endswith(".fit"):
                    continue
                try:
                    data = read_member(inner, info)
                except FitError:
                    continue
                if file_type(data) == "activity":
                    yield data


def import_export(zip_path, db_path):
    """Store detail from the export's FIT files for every activity that has none yet."""
    with zipfile.ZipFile(zip_path) as archive:
        con = garmin_db.connect(db_path)
        try:
            done = {r[0] for r in con.execute(
                "SELECT activity_id FROM detail_status WHERE status = 'done'")}
            waiting = {}
            for activity_id, text in con.execute("SELECT activity_id, raw FROM activities"):
                raw = json.loads(text)
                if isinstance(raw.get("beginTimestamp"), (int, float)):
                    waiting[activity_id] = raw
            total = con.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
            already, stored, unreadable = len(done), 0, 0
            for data in export_files(archive):
                try:
                    messages = decode(data)
                except FitError:
                    unreadable += 1
                    continue
                starts = [s["start_time"].timestamp() for s in messages["session_mesgs"]
                          if s.get("start_time")]
                for activity_id, raw in waiting.items():
                    begin = raw["beginTimestamp"]
                    if activity_id in done or not any(
                            abs(t - begin / 1000) <= MATCH_SECONDS for t in starts):
                        continue
                    try:
                        laps, splits = detail_rows(messages, begin)
                    except FitError:
                        unreadable += 1
                        continue
                    path = fit_path(db_path, file_id(activity_id, raw))
                    if not path.is_file():
                        save_fit(path, data)
                    with con:
                        store(con, activity_id, "done", laps=laps, splits=splits)
                    done.add(activity_id)
                    stored += 1
        finally:
            con.close()
    return {"stored": stored, "already done": already, "unmatched": total - len(done),
            "unreadable": unreadable}


def main(argv=None):
    """Import laps and splits from an export zip and return the exit code."""
    parser = argparse.ArgumentParser(description="Import activity detail from a Garmin export.")
    parser.add_argument("export_zip")
    parser.add_argument("--db", default=os.environ.get("GARMIN_DB")
                        or Path(__file__).resolve().parent / "garmin.db")
    args = parser.parse_args(argv)
    if not Path(args.db).is_file():
        print(f"Error: database not found at {args.db}. Load the export with garmin_db.py first.",
              file=sys.stderr)
        return 1
    try:
        counts = import_export(args.export_zip, args.db)
    except (OSError, zipfile.BadZipFile, zlib.error, sqlite3.Error, ValueError) as error:
        print(f"Error: could not import the detail ({type(error).__name__})", file=sys.stderr)
        return 1
    print("\n".join(f"{name:<13} {count}" for name, count in counts.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
