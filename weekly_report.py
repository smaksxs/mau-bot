"""Read-only delivery comparison. Only aggregated metrics leave the database."""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sqlite3

from analytics import Period, Report
from schedule import MOSCOW


def compare(db, end):
    report = Report(db)
    week = Period.custom(end - timedelta(days=6), end)
    for period in (week.previous(), week):
        for platform in ("telegram", "vk"):
            requests, _, _, _, success, errors, no_reply, _, _ = report.summary(period, platform)
            _, p95, _, _ = report.historical_percentiles(period, platform)
            yield dict(start=period.start.isoformat(), end_exclusive=period.stop.isoformat(),
                       platform=platform, requests=requests, success=success, errors=errors,
                       no_reply=no_reply, p95_bucket_seconds=p95,
                       error_percent=round(100 * errors / requests, 2) if requests else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сравнить две недели доставки по Москве")
    parser.add_argument("database", type=Path)
    today = datetime.now(MOSCOW).date()
    parser.add_argument("--end", type=date.fromisoformat, default=today - timedelta(days=1))
    args = parser.parse_args()
    if not date.min + timedelta(days=13) <= args.end < today:
        parser.error("Нужны две полные недели до сегодняшней даты")
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        print(json.dumps(list(compare(db, args.end)), indent=2))
