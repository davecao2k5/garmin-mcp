"""Thin wrapper around Garmin's official Personal API package, with safe errors."""

import os
import re
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests
from dotenv import dotenv_values
from garmin_personal_api import (DEFAULT_BEARER_TOKEN_CACHE_FILE, GarminPersonalApiClient,
                                 GarminPersonalApiError, HttpError, PersonalApiAuthenticator)
from garmin_personal_api.constants import TOKEN_PATH

KEY_VAR = "GARMIN_PERSONAL_API_KEY"
ENV_FILE = Path(__file__).resolve().parent / ".env"
KEY_PAGE = "https://connect.garmin.com/app/settings/personalApiToken"
ACTIVITIES_PATH = "/activitylist-service/activities/search/activities"
PAGE_SIZE = 99
RETRY_STATUSES = (429, 502, 503, 504)
BACKOFF_SECONDS = (2, 4, 8)
MAX_WAIT_SECONDS = 60


class GarminError(Exception):
    """A problem that is safe to show: it never holds the key, token or response body."""

    def __init__(self, message, status=None):
        """Keep the HTTP status, so callers can tell a 404 from other failures."""
        super().__init__(message)
        self.status = status


def load_key():
    """Return the API key from the environment, or else from .env beside this file."""
    key = os.environ.get(KEY_VAR)
    if not key:
        try:
            key = dotenv_values(ENV_FILE, encoding="utf-8-sig").get(KEY_VAR)
        except (OSError, UnicodeError):
            raise GarminError(f"Could not read {ENV_FILE}. Save it as plain UTF-8 text.") from None
    if not key or not key.strip():
        raise GarminError(f"{KEY_VAR} is not set. Copy .env.example to {ENV_FILE} and paste "
                          f"your key there. Create a key at {KEY_PAGE}")
    return key.strip()


def chunks(start, end, days):
    """Split an inclusive date range into consecutive ranges of at most this many days."""
    while start <= end:
        last = min(start + timedelta(days=days - 1), end)
        yield start, last
        start = last + timedelta(days=1)


def unwrap(value, path, key=None):
    """Return the list inside a response, treating an empty response as no records."""
    if key and isinstance(value, dict) and (not value or key in value):
        value = value.get(key)
    elif key and value is not None:
        raise GarminError(f"Unexpected response shape from {path}")
    if value is None:
        return []
    if not isinstance(value, list):
        raise GarminError(f"Unexpected response shape from {path}")
    return value


class GarminClient:
    """Fetch the data this project needs, retrying and refreshing the token as needed."""

    def __init__(self, sleep=None, token_cache=DEFAULT_BEARER_TOKEN_CACHE_FILE):
        """Load the key; the token is only requested when first needed."""
        self._key = load_key()
        self._sleep = sleep or time.sleep
        self._retry_after = None
        self._has_token = False
        self._session = requests.Session()
        # The package's errors carry no headers, so note Retry-After as responses arrive.
        self._session.hooks["response"].append(self._note_retry_after)
        self._auth = PersonalApiAuthenticator(session=self._session,
                                              bearer_token_cache_file=token_cache)
        self._api = GarminPersonalApiClient("", session=self._session)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._session.close()

    def _note_retry_after(self, response, **kwargs):
        """Remember the Retry-After header of the latest response."""
        self._retry_after = response.headers.get("Retry-After")

    def connect(self, force_refresh=False):
        """Get a bearer token, from the cache unless a fresh one is asked for."""
        try:
            token = self._auth.obtain_token(self._key, force_refresh=force_refresh)
        except HttpError as error:
            if error.status_code in (401, 403):
                raise GarminError(
                    f"HTTP {error.status_code} from {TOKEN_PATH}: your API key is invalid or "
                    f"expired. Create a new one at {KEY_PAGE} and put it in {ENV_FILE} "
                    f"(or the {KEY_VAR} environment variable).") from None
            raise GarminError(f"HTTP {error.status_code} from {TOKEN_PATH}. "
                              "Try again later.") from None
        except requests.RequestException:
            raise GarminError(f"Network error or timeout calling {TOKEN_PATH}. "
                              "Check your connection and try again.") from None
        except Exception as error:  # other messages could quote the key, so drop them
            raise GarminError(f"Could not get a token from {TOKEN_PATH} "
                              f"({type(error).__name__})") from None
        self._api.update_bearer_token(token.access_token)
        self._has_token = True

    def _call(self, path, fetch):
        """Run one data request with the 401 refresh and the busy-server retries."""
        if not self._has_token:
            self.connect()
        refreshed, retries = False, 0
        while True:
            self._retry_after = None
            try:
                return fetch()
            except HttpError as error:
                status, failed = error.status_code, urlsplit(error.url).path
            except requests.exceptions.JSONDecodeError:
                raise GarminError(f"Response from {path} was not valid JSON") from None
            except requests.RequestException:
                raise GarminError(f"Network error or timeout calling {path}. "
                                  "Check your connection and try again.") from None
            except Exception as error:
                raise GarminError(f"Request to {path} failed ({type(error).__name__})") from None
            if status == 401 and not refreshed:
                refreshed = True
                self.connect(force_refresh=True)
            elif status in RETRY_STATUSES and retries < len(BACKOFF_SECONDS):
                asked = self._retry_after or ""
                self._sleep(min(int(asked), MAX_WAIT_SECONDS) if re.fullmatch(r"\d{1,9}", asked)
                            else BACKOFF_SECONDS[retries])
                retries += 1
            else:
                raise GarminError(f"HTTP {status} from {failed}", status)

    def activities(self, start, end):
        """Return all activities in the date range, including the legs of multisport races."""
        found, seen, previous, offset = [], set(), None, 0
        while True:
            params = {"start": offset, "limit": PAGE_SIZE, "startDate": start.isoformat(),
                      "endDate": end.isoformat(), "sortOrder": "asc",
                      "excludeChildren": "false"}
            page = unwrap(self._call(ACTIVITIES_PATH, lambda: self._api.get(
                ACTIVITIES_PATH, params=params)), ACTIVITIES_PATH)
            if page and page == previous:
                raise GarminError(f"Paging did not advance on {ACTIVITIES_PATH}")
            for item in page:
                key = item.get("activityId") if isinstance(item, dict) else None
                if not isinstance(key, (int, str)):
                    found.append(item)
                elif key not in seen:
                    seen.add(key)
                    found.append(item)
            if len(page) < PAGE_SIZE:
                return found
            previous, offset = page, offset + PAGE_SIZE

    def _ranged(self, path, method, start, end, days, key=None):
        """Call a date-range method chunk by chunk and join the records."""
        found = []
        for first, last in chunks(start, end, days):
            found += unwrap(self._call(path, lambda: method(first, last)), path, key)
        return found

    def sleep(self, start, end):
        """Return daily sleep summaries."""
        return self._ranged("/sleep-service/sleep/dailySleepSummariesByDate",
                            self._api.get_daily_sleep_summaries, start, end, 31)

    def daily(self, start, end):
        """Return daily wellness summaries (resting heart rate and stress)."""
        return self._ranged("/usersummary-service/v2/dailysummaries",
                            self._api.get_daily_summaries, start, end, 365, "data")

    def hrv(self, start, end):
        """Return daily heart rate variability summaries."""
        return self._ranged("/hrv-service/hrv/daily",
                            self._api.get_daily_hrv_summaries, start, end, 31, "hrvSummaries")

    def vo2max(self, start, end):
        """Return daily VO2 max entries."""
        return self._ranged("/metrics-service/metrics/maxmet/daily",
                            self._api.get_daily_vo2_max, start, end, 31)

    def pause(self, seconds):
        """Wait between requests."""
        self._sleep(seconds)

    def download(self, activity_id):
        """Return the original activity file as zip bytes; empty if Garmin sent nothing."""
        def fetch():
            try:
                return self._api.download_activity(activity_id)
            except HttpError:
                raise
            except GarminPersonalApiError:  # how the package reports an empty response
                return b""

        return self._call(f"/download-service/files/activity/{activity_id}", fetch)

    def activity_types(self):
        """Return Garmin's activity types as key and parent pairs."""
        path = "/activity-service/activity/activityTypes/simple"
        return unwrap(self._call(path, self._api.get_activity_types), path)
