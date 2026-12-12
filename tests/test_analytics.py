from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from analytics import Analytics, MOSCOW, Period, Report, request_id


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup((folder := TemporaryDirectory()).cleanup)
        self.path = Path(folder.name) / "analytics.sqlite3"
        self.now = datetime(2026, 12, 12, 0, 3, tzinfo=MOSCOW)
        self.analytics = Analytics(self.path, clock=self.now.timestamp)
        self.addCleanup(self.analytics.close)

    def record(self, platform, chat, key, *, need=1, outcomes=("success",), stamp=None):
        start = self.now.timestamp() if stamp is None else stamp
        token = request_id(platform, key)
        self.analytics.emit("receive", token, platform, chat, "today", start)
        self.analytics.emit("handle", token, start)
        self.analytics.emit("form", token, need, False, start)
        for outcome in outcomes:
            self.analytics.emit("result", token, outcome, None, None, start + 0.125)
        return token

    def test_scoped_unique_accounts_and_deduplication_across_days(self):
        self.record("telegram", 17, "1", stamp=self.now.timestamp() - 240)
        self.record("telegram", 17, "2")
        self.record("telegram", 17, "2")
        self.record("vk", 17, "2")
        self.analytics.close()
        with closing(sqlite3.connect(self.path)) as db:
            report = Report(db)
            self.assertEqual((3, 2), report.summary(Period.preset("7", self.now), None)[:2])
            self.assertEqual((1, 1), report.summary(Period.preset("0", self.now), "telegram")[:2])

    def test_callback_acknowledgement_is_not_a_required_response(self):
        self.record("telegram", 17, "3", need=1, outcomes=())
        self.record("telegram", 17, "4", need=0, outcomes=())
        self.analytics.close()
        with closing(sqlite3.connect(self.path)) as db:
            states = dict(db.execute("SELECT id,state FROM analytics_request"))
        self.assertEqual("processing", states[request_id("telegram", "3")])
        self.assertEqual("no_reply", states[request_id("telegram", "4")])

    def test_failed_part_prevents_multi_part_success_and_records_retry(self):
        token = self.record("telegram", 17, "5", need=2, outcomes=("success",))
        self.analytics.emit("retry", token, 1, "telegram_api", "429", self.now.timestamp())
        self.analytics.emit("result", token, "delivery_error", "telegram_api", "403", self.now.timestamp())
        self.analytics.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(("delivery_error", 1, "403"), db.execute(
                "SELECT state,retries,reason FROM analytics_request WHERE id=?", (token,)
            ).fetchone())

    def test_restart_recovers_incomplete_request(self):
        token = self.record("vk", 17, "6", outcomes=())
        self.analytics.close()
        restarted = Analytics(self.path, clock=self.now.timestamp)
        restarted.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(("interrupted",), db.execute(
                "SELECT state FROM analytics_request WHERE id=?", (token,)
            ).fetchone())


if __name__ == "__main__":
    unittest.main()
