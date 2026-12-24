"""Tests for the Garmin client and sync, against a fake Garmin server on this computer."""

import base64
import json
import logging
import sqlite3
import sys
import threading
import time
import traceback
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import anyio
import pytest
from mcp import Client, StdioServerParameters

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import check  # noqa: E402
import garmin_client  # noqa: E402
import garmin_db  # noqa: E402
import server  # noqa: E402
import sync  # noqa: E402

KEY = "fake-key-SECRET123"
BODY = "secret-response-body"
START, END = "2025-03-01", "2025-03-10"
ACTIVITIES = "/activitylist-service/activities/search/activities"
SLEEP = "/sleep-service/sleep/dailySleepSummariesByDate"
DAILY = "/usersummary-service/v2/dailysummaries"
HRV = "/hrv-service/hrv/daily"
VO2 = "/metrics-service/metrics/maxmet/daily"
TYPES = "/activity-service/activity/activityTypes/simple"


class FakeGarmin:
    """Invented data plus a record of every request; queued failures are served first."""

    def __init__(self):
        self.data = {"activities": [], "sleep": [], "daily": [], "hrv": [], "vo2max": []}
        self.types = [{"key": "running", "parent": "all"}, {"key": "cycling", "parent": "all"},
                      {"key": "swimming", "parent": "all"},
                      {"key": "trail_running", "parent": "running"},
                      {"key": "gravel", "parent": "cycling"},
                      {"key": "lap_swimming", "parent": "swimming"},
                      {"key": "motorcycling", "parent": "all"},
                      {"key": "loop_a", "parent": "loop_b"}, {"key": "loop_b", "parent": "loop_a"}]
        self.requests = []
        self.failures = {}  # path prefix -> list of (status, headers)
        self.tokens = []
        self.gate = None
        self.files = {}  # activity id -> download body; others answer 404

    def fail(self, prefix, *responses):
        self.failures[prefix] = [r if isinstance(r, tuple) else (r, {}) for r in responses]

    def calls(self, prefix):
        return [r for r in self.requests if r["path"].startswith(prefix)]

    def token(self):
        def part(value):
            return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
        claims = {"exp": time.time() + 36000, "n": len(self.tokens)}
        self.tokens.append(f"{part({'alg': 'none'})}.{part(claims)}.sig")
        return self.tokens[-1]

    def answer(self, path, query):
        if path == TYPES:
            return self.types
        parts = path.split("/")
        first = query.get("startDate", parts[-2])
        last = query.get("endDate", parts[-1])

        def within(day):
            return day is None or first <= day[:10] <= last

        if path == ACTIVITIES:
            found = [a for a in self.data["activities"] if within(a.get("startTimeLocal"))]
            offset = int(query["start"])
            return found[offset:offset + int(query["limit"])]
        if path == SLEEP:
            return [r for r in self.data["sleep"] if within(r.get("calendarDate"))]
        if path == DAILY:
            return {"data": [r for r in self.data["daily"] if within(r.get("calendarDate"))]}
        if path.startswith(HRV):
            found = [r for r in self.data["hrv"] if within(r.get("calendarDate"))]
            return {"hrvSummaries": found} if found else None
        return [r for r in self.data["vo2max"]
                if within((r.get("generic") or r.get("cycling") or r.get("rowing") or {})
                          .get("calendarDate"))]


@pytest.fixture(autouse=True)
def fake(tmp_path, monkeypatch):
    """Run the fake server and make sure no real key, token cache or database is reachable."""
    garmin = FakeGarmin()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, body=b"", headers=None):
            self.send_response(status)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def handle_any(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            garmin.requests.append({"method": self.command, "path": url.path, "query": query,
                                    "auth": self.headers.get("Authorization")})
            for prefix, queued in garmin.failures.items():
                if url.path.startswith(prefix) and queued:
                    status, headers = queued.pop(0)
                    return self.send(status, BODY.encode(), headers)
            if self.command == "POST":
                return self.send(200, garmin.token().encode())
            if garmin.gate:
                garmin.gate.wait(10)
            if url.path.startswith("/download-service/"):
                body = garmin.files.get(int(url.path.rsplit("/", 1)[1]))
                return self.send(404 if body is None else 200, body or b"")
            answer = garmin.answer(url.path, query)
            if answer is None:
                return self.send(204)
            self.send(200, json.dumps(answer).encode())

        do_GET = do_POST = handle_any

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True).start()
    garmin.url = f"http://127.0.0.1:{httpd.server_port}"
    home = tmp_path / "home"
    garmin.env = {"GARMIN_PERSONAL_API_KEY": KEY, "GARMIN_PERSONAL_API_BASE_URL": garmin.url,
                  "HOME": str(home), "USERPROFILE": str(home), "NO_PROXY": "127.0.0.1",
                  "GARMIN_DB": str(tmp_path / "test.db")}
    for name, value in garmin.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(garmin_client, "ENV_FILE", tmp_path / ".env")
    garmin.cache = tmp_path / "token.json"
    garmin.db = tmp_path / "test.db"
    yield garmin
    httpd.shutdown()
    httpd.server_close()


def client(fake, waits=None):
    """A client that records waits instead of sleeping."""
    waits = [] if waits is None else waits
    return garmin_client.GarminClient(sleep=waits.append, token_cache=fake.cache)


def run(fake, start=START, end=END, waits=None):
    """Sync the fake data into the temporary database."""
    return sync.sync(fake.db, start, end, client(fake, waits))


def rows(fake, sql):
    con = sqlite3.connect(fake.db)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def dump(fake):
    return {t: rows(fake, f"SELECT * FROM {t} ORDER BY 1, 2") for t in garmin_db.TABLES}


def activity(activity_id, kind="running", start="2025-03-02 07:00:00", **extra):
    return {"activityId": activity_id, "activityName": "invented", "startTimeLocal": start,
            "activityType": {"typeKey": kind}, **extra}


def fill(fake):
    """One record for every table."""
    fake.data = {
        "activities": [activity(1, duration=100.5, distance=1000.0, averageHR=140.0,
                                maxHR=170.0, calories=90.0, activityTrainingLoad=50.0,
                                aerobicTrainingEffect=3.0, trainingEffectLabel="TEMPO")],
        "sleep": [{"calendarDate": "2025-03-02", "sleepTimeSeconds": 25000,
                   "deepSleepSeconds": 5000, "lightSleepSeconds": 15000,
                   "remSleepSeconds": 5000, "sleepScores": {"overall": {"value": 80}}}],
        "daily": [{"calendarDate": "2025-03-02", "heartRate": {"restingValue": 50},
                   "stress": {"avgLevel": 30}}],
        "hrv": [{"calendarDate": "2025-03-02", "lastNightAvg": 55, "weeklyAvg": 60,
                 "status": "BALANCED"}],
        "vo2max": [{"generic": {"calendarDate": "2025-03-02", "vo2MaxValue": 50.0},
                    "cycling": None}],
    }


def test_headers_query_and_mapping(fake):
    fill(fake)
    result = run(fake)
    first = fake.requests[0]
    assert (first["method"], first["auth"]) == ("POST", f"ApiKey {KEY}")
    assert all(r["auth"] == f"Bearer {fake.tokens[0]}" for r in fake.requests[1:])
    query = fake.calls(ACTIVITIES)[0]["query"]
    assert query == {"start": "0", "limit": "99", "startDate": START, "endDate": END,
                     "sortOrder": "asc", "excludeChildren": "false"}
    stored = dump(fake)
    assert stored["activities"][0][:13] == (
        1, "2025-03-02 07:00:00", "running", "invented", 100.5, 1000.0, 140.0, 170.0, 90.0,
        50.0, 3.0, "TEMPO", "personal_api")
    assert json.loads(stored["activities"][0][13]) == fake.data["activities"][0]
    assert stored["sleep"] == [("2025-03-02", 25000, 5000, 15000, 5000, 80)]
    assert stored["daily"] == [("2025-03-02", 50, 30)]
    assert stored["hrv"] == [("2025-03-02", 55, 60, "BALANCED")]
    assert stored["vo2max"] == [("2025-03-02", "generic", 50.0)]
    assert result["sleep"] == {"fetched": 1, "skipped": 0, "start": START, "end": END,
                               "added": 1, "updated": 0, "unchanged": 0}


def test_variants_and_skipped_records(fake):
    day = "2025-03-0{}".format
    fake.data["sleep"] = [
        {"calendarDate": day(1), "deepSleepSeconds": 10, "lightSleepSeconds": 20,
         "sleepScores": {"overallScore": 70}},
        {"calendarDate": day(2), "sleepTimeSeconds": 100, "sleepScores": {"overall": 65}},
        {"calendarDate": day(3)},
        {"sleepTimeSeconds": 100},
    ]
    fake.data["daily"] = [{"calendarDate": day(1), "stress": {"avgLevel": -1},
                           "heartRate": {"restingValue": 48}},
                          {"calendarDate": day(2), "stress": {"avgLevel": -2}}]
    fake.data["vo2max"] = [{"generic": None,
                            "cycling": {"calendarDate": day(1), "vo2MaxValue": 44.0},
                            "rowing": {"calendarDate": day(1), "vo2MaxValue": 40.0}}]
    fake.data["activities"] = [activity(1, start="2025-03-02T07:00:00.0"),
                               {"activityName": "no id", "startTimeLocal": "2025-03-02 07:00:00"}]
    result = run(fake)
    assert rows(fake, "SELECT day, total_s, score FROM sleep") == [
        (day(1), 30, 70), (day(2), 100, 65)]
    assert rows(fake, "SELECT * FROM daily") == [(day(1), 48, None)]
    assert rows(fake, "SELECT sport, value FROM vo2max ORDER BY sport") == [
        ("cycling", 44.0), ("rowing", 40.0)]
    assert rows(fake, "SELECT start_local FROM activities") == [("2025-03-02 07:00:00",)]
    assert [result[t]["skipped"] for t in ("activities", "sleep", "daily")] == [1, 2, 1]


def test_sports_legs_kept_parents_and_transitions_skipped(fake):
    kinds = ["trail_running", "gravel", "lap_swimming", "strength_training", "motorcycling",
             "loop_a", "new_mountain_biking", "yoga"]
    fake.data["activities"] = [activity(i, kind) for i, kind in enumerate(kinds, 1)] + [
        activity(20, "multi_sport"), activity(21, isParent=True), activity(22, parent=True),
        activity(23, "transition_v2"), activity(24, "cycling", parentId=20, parent=False)]
    result = run(fake)
    assert [r[0] for r in rows(fake, "SELECT sport FROM activities ORDER BY activity_id")] == [
        "running", "cycling", "swimming", "strength", "motorcycling", "loop_a", "cycling",
        "yoga", "cycling"]
    assert result["activities"]["skipped"] == 4


def test_paging_and_dedupe(fake):
    fake.data["activities"] = [activity(i) for i in range(1, 200)]
    fake.data["activities"][150] = activity(1)  # the same activity on two pages
    result = run(fake)
    assert [c["query"]["start"] for c in fake.calls(ACTIVITIES)] == ["0", "99", "198"]
    assert result["activities"]["fetched"] == result["activities"]["added"] == 198
    assert len(fake.calls(TYPES)) == 1


@pytest.mark.parametrize("prefix, size", [(SLEEP, 31), (DAILY, 365), (HRV, 31), (VO2, 31)])
def test_chunks(fake, prefix, size):
    start, end = date(2023, 1, 1), date(2025, 3, 10)
    run(fake, start, end)
    spans = []
    for call in fake.calls(prefix):
        parts = call["path"].split("/")
        spans.append((date.fromisoformat(call["query"].get("startDate", parts[-2])),
                      date.fromisoformat(call["query"].get("endDate", parts[-1]))))
    assert spans[0][0] == start and spans[-1][1] == end
    assert all((b - a).days + 1 == size for a, b in spans[:-1])
    assert 1 <= (spans[-1][1] - spans[-1][0]).days + 1 <= size
    assert all(spans[i + 1][0] == spans[i][1] + timedelta(days=1) for i in range(len(spans) - 1))


def test_401_refreshes_once(fake):
    fill(fake)
    fake.fail(SLEEP, 401)
    run(fake)
    sleep_calls = fake.calls(SLEEP)
    assert [c["auth"] for c in sleep_calls] == [f"Bearer {t}" for t in fake.tokens]
    assert len(fake.tokens) == 2


def test_401_does_not_loop(fake):
    fake.fail(SLEEP, 401, 401, 401, 401)
    with pytest.raises(garmin_client.GarminError, match="HTTP 401"):
        run(fake)
    assert len(fake.calls(SLEEP)) == 2 and len(fake.tokens) == 2


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_retry_waits(fake, status):
    waits = []
    fake.fail(SLEEP, (status, {"Retry-After": "7"}), (status, {"Retry-After": "999"}),
              (status, {"Retry-After": "soon"}))
    run(fake, waits=waits)
    assert waits == [7, 60, 8]


def test_retry_gives_up(fake):
    waits = []
    fake.fail(SLEEP, 429, 429, 429, 429, 429)
    with pytest.raises(garmin_client.GarminError, match=f"HTTP 429 from {SLEEP}"):
        run(fake, waits=waits)
    assert waits == [2, 4, 8] and len(fake.calls(SLEEP)) == 4


def test_204_is_no_data(fake):
    result = run(fake)  # the fake answers 204 for HRV when there is nothing
    assert result["hrv"]["fetched"] == 0


@pytest.mark.parametrize("value", ["text", 5, {"other": []}])
def test_unexpected_shape(value):
    with pytest.raises(garmin_client.GarminError, match="Unexpected response"):
        garmin_client.unwrap(value, DAILY, "data")


def test_running_twice_changes_nothing(fake):
    fill(fake)
    run(fake)
    before = dump(fake)
    again = run(fake)
    assert dump(fake) == before
    assert again.pop("detail")["added"] == 0
    for counts in again.values():
        assert (counts["added"], counts["updated"], counts["unchanged"]) == (0, 0, 1)


def test_api_replaces_export_rows_but_missing_values_keep_stored_ones(fake):
    con = garmin_db.connect(fake.db)
    with con:
        con.execute("INSERT INTO activities(activity_id, start_local, sport, name, calories,"
                    " source, raw) VALUES(1, '2025-03-02 07:00:00', 'running', 'old', 5,"
                    " 'bulk_export', '{}')")
        con.execute("INSERT INTO sleep VALUES('2025-03-02', 100, 1, 2, 3, 90)")
        con.execute("INSERT INTO daily VALUES('2025-03-02', 40, 20)")
    con.close()
    fake.data["activities"] = [activity(1)]
    fake.data["sleep"] = [{"calendarDate": "2025-03-02", "sleepTimeSeconds": 200}]
    fake.data["daily"] = [{"calendarDate": "2025-03-02", "heartRate": {"restingValue": 40}}]
    result = run(fake)
    assert rows(fake, "SELECT name, calories, source FROM activities") == [
        ("invented", None, "personal_api")]
    assert rows(fake, "SELECT * FROM sleep") == [("2025-03-02", 200, 1, 2, 3, 90)]
    assert rows(fake, "SELECT * FROM daily") == [("2025-03-02", 40, 20)]
    assert (result["sleep"]["updated"], result["daily"]["unchanged"]) == (1, 1)


def test_each_table_starts_from_its_own_latest_day(fake):
    con = garmin_db.connect(fake.db)
    with con:
        con.execute("INSERT INTO sleep(day) VALUES('2025-03-08')")
        con.execute("INSERT INTO daily(day) VALUES('2025-02-20')")
        con.execute("INSERT INTO hrv(day) VALUES('2025-04-30')")
    con.close()
    result = sync.sync(fake.db, end=END, client=client(fake))
    del result["detail"]
    assert {t: c["start"] for t, c in result.items()} == {
        "activities": "2025-02-08", "sleep": "2025-03-05", "daily": "2025-02-17",
        "hrv": None, "vo2max": "2025-02-08"}
    assert not fake.calls(HRV)


def test_default_end_is_today(fake):
    result = sync.sync(fake.db, client=client(fake))
    assert result["sleep"]["end"] == date.today().isoformat()
    assert result["sleep"]["start"] == (date.today() - timedelta(days=30)).isoformat()


@pytest.mark.parametrize("start, end, message", [
    ("2025-02-30", END, "start must be a real date"),
    (START, "20250310", "end must be a real date"),
    (END, START, "must not be after"),
    (START, "2999-01-01", "future"),
])
def test_bad_dates(fake, start, end, message):
    with pytest.raises(garmin_client.GarminError, match=message):
        run(fake, start, end)
    assert not fake.requests and not fake.db.exists()


def test_failed_download_changes_nothing(fake):
    fill(fake)
    run(fake)
    before = fake.db.read_bytes()
    fake.data["activities"].append(activity(2))
    fake.fail(VO2, 500)
    with pytest.raises(garmin_client.GarminError, match="HTTP 500"):
        run(fake)
    assert fake.db.read_bytes() == before


def test_failed_write_rolls_back(fake, monkeypatch):
    fill(fake)
    run(fake)
    before = dump(fake)
    fake.data["activities"].append(activity(2))
    real = sync.store

    def broken(con, table, records):
        if table == "vo2max":
            raise sqlite3.OperationalError("disk full")
        return real(con, table, records)

    monkeypatch.setattr(sync, "store", broken)
    with pytest.raises(garmin_client.GarminError, match="Could not update the database"):
        run(fake)
    assert dump(fake) == before


def test_failure_does_not_create_a_database(fake):
    fake.fail(SLEEP, 500)
    with pytest.raises(garmin_client.GarminError):
        run(fake)
    assert not fake.db.exists()


def test_key_from_env_file_and_missing_key(fake, monkeypatch):
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY")
    with pytest.raises(garmin_client.GarminError, match=r"\.env"):
        garmin_client.load_key()
    garmin_client.ENV_FILE.write_text("GARMIN_PERSONAL_API_KEY=from-file\n", "utf-8-sig")
    assert garmin_client.load_key() == "from-file"
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", KEY)
    assert garmin_client.load_key() == KEY


def test_network_error(fake, monkeypatch):
    monkeypatch.setenv("GARMIN_PERSONAL_API_BASE_URL", "http://127.0.0.1:1")
    with pytest.raises(garmin_client.GarminError, match="Network error"):
        client(fake).connect()


@pytest.mark.parametrize("prefix, status, message", [
    ("/personalapitoken-service", 401, "invalid or expired"),
    ("/personalapitoken-service", 403, "invalid or expired"),
    ("/personalapitoken-service", 500, "HTTP 500"),
    (SLEEP, 500, "HTTP 500"),
])
def test_no_secrets_in_errors_logs_or_output(fake, caplog, capsys, prefix, status, message):
    caplog.set_level(logging.DEBUG)
    fake.fail(prefix, status)
    try:
        run(fake)
    except garmin_client.GarminError:
        shown = traceback.format_exc()
    assert message in shown
    fake.fail(prefix, status)
    assert sync.main(["--start", START, "--end", END]) == 1
    fake.fail(prefix, status)
    result = call("sync_now", start=START, end=END)
    assert result.is_error and message in result.content[0].text
    output = capsys.readouterr()
    everything = shown + output.out + output.err + caplog.text + result.content[0].text
    for secret in (KEY, BODY, *fake.tokens):
        assert secret not in everything


def test_key_with_bad_characters_is_not_echoed(fake, monkeypatch):
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", "bad\nSECRET123")
    try:
        client(fake).connect()
    except garmin_client.GarminError:
        shown = traceback.format_exc()
    assert "SECRET123" not in shown


def test_cli(fake, capsys):
    fill(fake)
    assert sync.main(["--start", START, "--end", END]) == 0
    out = capsys.readouterr().out
    assert f"activities {START} to {END}: fetched 1, added 1" in out
    assert KEY not in out and fake.tokens[0] not in out


def test_check_prints_only_counts(fake, capsys):
    today = date.today().isoformat()
    fake.data["daily"] = [{"calendarDate": today, "heartRate": {"restingValue": 4321}}]
    assert check.main() == 0
    out = capsys.readouterr().out
    assert "daily: 1 rows" in out and "avg_stress         1 empty" in out
    assert "4321" not in out and KEY not in out and fake.tokens[0] not in out
    assert not fake.db.exists()


def call(tool, **arguments):
    """Call one server tool through the in-memory MCP client."""
    async def go():
        async with Client(server.server) as mcp:
            return await mcp.call_tool(tool, arguments)
    return anyio.run(go)


def test_sync_now_creates_the_database(fake):
    fill(fake)
    result = call("sync_now", start=START, end=END)
    assert not result.is_error, result.content[0].text
    data = result.structured_content
    assert data["tables"]["activities"]["added"] == 1
    assert data["data_through"] == {
        "activities": "2025-03-02", "sleep": "2025-03-02", "daily": "2025-03-02"}


def test_sync_now_range_limits(fake):
    result = call("sync_now", start="2024-01-01", end="2025-03-01")
    assert result.is_error and "at most 366 days" in result.content[0].text
    con = garmin_db.connect(fake.db)
    with con:
        con.execute("INSERT INTO daily(day) VALUES('2020-01-01')")
    con.close()
    result = call("sync_now")
    assert result.is_error and "Run sync.py" in result.content[0].text
    # One old table next to current ones is just limited to a year.
    con = garmin_db.connect(fake.db)
    with con:
        con.execute("INSERT INTO sleep(day) VALUES(?)", (date.today().isoformat(),))
    con.close()
    tables = call("sync_now").structured_content["tables"]
    assert tables["daily"]["start"] == (date.today() - timedelta(days=365)).isoformat()


def test_other_tools_answer_during_a_sync_and_a_second_sync_is_refused(fake):
    garmin_db.connect(fake.db).close()
    fake.gate = threading.Event()

    async def go():
        results = {}
        with anyio.fail_after(8):
            async with Client(server.server) as mcp, anyio.create_task_group() as tasks:
                async def first():
                    results["first"] = await mcp.call_tool(
                        "sync_now", {"start": START, "end": END})

                tasks.start_soon(first)
                while not fake.calls(ACTIVITIES):
                    await anyio.sleep(0.01)
                results["second"] = await mcp.call_tool("sync_now", {})
                results["read"] = await mcp.call_tool("weekly_summary", {"week_start": START})
                assert "first" not in results
                fake.gate.set()
        return results

    try:
        results = anyio.run(go)
    finally:
        fake.gate.set()
    assert "already running" in results["second"].content[0].text
    assert not results["read"].is_error and not results["first"].is_error


def test_sync_now_over_stdio(fake):
    fill(fake)

    async def go():
        params = StdioServerParameters(
            command=sys.executable, args=[str(ROOT / "server.py")], env=fake.env)
        with anyio.fail_after(30):
            async with Client(params) as mcp:
                tools = (await mcp.list_tools()).tools
                return tools, await mcp.call_tool("sync_now", {"start": START, "end": END})

    tools, result = anyio.run(go)
    notes = next(t for t in tools if t.name == "sync_now").annotations
    assert (notes.read_only_hint, notes.destructive_hint,
            notes.idempotent_hint, notes.open_world_hint) == (False, False, True, True)
    assert result.structured_content["tables"]["activities"]["added"] == 1


def test_key_order_does_not_count_as_a_change():
    record = {"activityId": 1, "startTimeLocal": "2026-01-02 03:04:05",
              "activityType": {"typeKey": "running"}, "duration": 60}
    assert sync.activity_rows({}, record) == sync.activity_rows(
        {}, dict(reversed(record.items())))
