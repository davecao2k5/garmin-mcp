"""Manual check with your real key: pull 7 days into a temporary database and count fields.

Also downloads one activity file. Prints only counts and column names, never your values or
your key. garmin.db is not used.
"""

import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import garmin_db
from garmin_client import GarminClient, GarminError
from sync import COLUMNS, report, sync


def empty_counts(db_path):
    """Return lines giving each table's row count and how many values of each column are empty."""
    con = garmin_db.connect(db_path)
    try:
        lines = []
        for table, columns in COLUMNS.items():
            gaps = ", ".join(f"COUNT(*) - COUNT({c})" for c in columns)
            count, *empty = con.execute(f"SELECT COUNT(*), {gaps} FROM {table}").fetchone()
            lines.append(f"\n{table}: {count} rows")
            if count:
                lines += [f"  {c:<18} {n} empty" for c, n in zip(columns, empty)]
        for table in ("laps", "km_splits"):
            count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            lines.append(f"\n{table}: {count} rows")
        return lines
    finally:
        con.close()


def main():
    """Get a token, sync the last 7 days into a temporary database and print the counts."""
    today = date.today()
    try:
        with GarminClient() as client, tempfile.TemporaryDirectory() as folder:
            client.connect()
            print("Token: OK\n")
            db_path = Path(folder) / "check.db"
            result = sync(db_path, today - timedelta(days=6), today, client, detail_limit=1)
            print("\n".join(report(result) + empty_counts(db_path)))
    except GarminError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
