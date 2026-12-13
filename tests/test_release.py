from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
import json
import shutil
from threading import Event
from pathlib import Path
import sqlite3
from struct import pack_into
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

from openpyxl import Workbook

import analytics
from backup import backup_if_due, backup_before_migration
from backup_export import export_archive, verify_archive
from service_health import run_monitor
from bot import Bot
from catalog import Group, DEFAULT
from editor import Target
from notifications import Notifications
from runtime import initialize, connect, save_poll, drain_inbox, deliver_notifications
from schedule import Dated, Lesson, Mau, WORD_NS, class_tables, exam_events
from sync import MOSCOW, ScheduleStore, refresh_due, current_period
from teacher_schedule import TeacherSchedule, TeacherIndex
from source_review import approve, pending
from transport import TransportError


def archive(name, data):
    stream = BytesIO()
    with ZipFile(stream, "w") as z:
        z.writestr(name, data)
    return stream.getvalue()


def legacy_doc(story):
    # Minimal Word 97 compound document with a single UTF-16 piece.
    buf = bytearray(512 * 19)
    buf[:8] = bytes.fromhex("d0cf11e0a1b11ae1")
    end = 0xfffffffe
    pack_into("<HH", buf, 30, 9, 6)
    pack_into("<II", buf, 44, 1, 1)
    pack_into("<II", buf, 56, 4096, end)
    pack_into("<18I", buf, 512, 0xfffffffd, end, *range(3, 10), end, *range(11, 18), end)
    for i, (name, sector) in enumerate([("Root Entry", end), ("WordDocument", 2), ("0Table", 10)]):
        pos = 1024 + i * 128
        label = name.encode("utf-16le")
        buf[pos:pos+len(label)] = label
        pack_into("<HB", buf, pos+64, len(label)+2, 5 if i == 0 else 2)
        pack_into("<II", buf, pos+116, sector, 4096)
    pack_into("<I", buf, 1536+76, len(story))
    pack_into("<II", buf, 1536+418, 0, 21)
    pack_into("<BIIIHIH", buf, 5632, 2, 16, 0, len(story), 0, 512, 0)
    buf[2048:2048+len(story)*2] = story.encode("utf-16le")
    return bytes(buf)


class Release(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "test.sqlite3"
        self.enterContext(patch("service_health.RECIPIENT_FILE", self.path.parent / "unset.txt"))
        self.now = datetime.now(MOSCOW)
        initialize(self.path)
        self.db = self.enterContext(closing(connect(self.path)))
        self.store = ScheduleStore(self.db)
        self.bot = Bot(Mau(self.store), self.db)
        self.api = Mock(platform="telegram")

    def test_compact_progress_today_only(self):
        from schedule import Day, LessonEdit, day_message
        now = self.now.replace(hour=12, minute=20)
        lessons = [Lesson(i, start, end, str(i), "", "") for i, start, end in
                   [(2, 645, 740), (3, 750, 845), (5, 980, 1075)]]
        sample = Day(lessons, [], edits={lessons[1].key: LessonEdit(cancelled=True)})
        def display(stamp, offset=0):
            return day_message(now.date()+timedelta(days=offset), sample, 2, now=stamp)
        self.assertIn("▰▰▰▰▰▱▱▱▱▱ 50% · 1/2", display(now))
        self.assertIn("0% · 0/2", display(now-timedelta(minutes=1)))
        self.assertIn("100% · 2/2", display(now.replace(hour=18)))
        self.assertNotIn("%", display(now, 1))
        self.assertNotIn("%", display(now, -1))
        sample.lessons = [lessons[1]]
        self.assertNotIn("%", display(now))
        sample.lessons = [Lesson(1, 540, None, "Тест", "", "")]
        self.assertNotIn("%", display(now))

    def test_archive_changes_delivery_and_dedup(self):
        from platforms import VK_BASE
        instant = self.now.replace(minute=0, second=0, microsecond=0)
        day = instant.date()+timedelta(days=2)
        entries = {"fixture": [(DEFAULT, "classes")]}
        users = [10, 11, 12, 13, VK_BASE+10]
        with self.db:
            self.db.executemany("INSERT INTO profiles VALUES(?, ?)", [(chat, DEFAULT.id) for chat in users])
            self.bot.notifications.set_changes(12, False)
            self.bot.set_subgroup(11, DEFAULT, 2)
        def tables(data, *args):
            item = Lesson(1, 540, 635, "Анализ", "101" if data == b"a" else "202", "Тест")
            return [Dated({day: [item]})]
        def filtered(d, ts, sub, group):
            from schedule import Day
            return Day(ts[0].days[d] if sub == 1 else [], [])
        coverage = {("classes", DEFAULT.id), ("classes@fixture=1", DEFAULT.id)}
        with patch("sync.download_archive", side_effect=[b"a", b"b", b"b"]), \
                patch("sync.validate_archive", return_value=coverage), \
                patch("notifications.group_file", side_effect=lambda raw, *_: ("demo.xls", raw)), \
                patch("notifications.class_tables", side_effect=tables), \
                patch("notifications.tables_have_subgroups", return_value=True), \
                patch("notifications.classes_for", side_effect=filtered):
            for i in range(3):
                refresh_due(self.store, instant + timedelta(hours=i), entries, {})
                self.assertIsNone(self.store.state("fixture")[3])
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0],
                                 0 if i == 0 else 3)
        with self.db:
            self.bot.set_subgroup(13, DEFAULT, 2)
        for platform, target in (("telegram", 10), ("vk", VK_BASE+10)):
            api = Mock(platform=platform)
            deliver_notifications(api, self.bot.notifications)
            api.call.assert_called_once()
            sent = api.call.call_args.kwargs
            self.assertEqual(sent["chat_id"], target)
            self.assertIn("101", sent["text"])
            self.assertIn("202", sent["text"])
            self.assertEqual(sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"], f"date:{day}")
        self.bot.action("changes", "off", 10, self.now, False)
        self.assertFalse(self.bot.notifications.changes_enabled(10))
        self.bot.action("changes", "on", 10, self.now, False)
        self.assertTrue(self.bot.notifications.changes_enabled(10))

    def test_real_workbook_changes_require_approval_for_removal(self):
        def pack(rooms):
            book = Workbook()
            book.active.append(["Дата", "Время", DEFAULT.code])
            book.active.append(["", "", ""])
            day = self.now.date() + timedelta(days=7)
            for i, room in enumerate(rooms):
                book.active.append([day.strftime("%d.%m.%Y") if not i else "", f"{10+i*2}:00",
                                    f"Тест {i}", room, "Пример А. Б."])
            buf = BytesIO()
            book.save(buf)
            return archive(DEFAULT.code+".xlsx", buf.getvalue())

        with self.db:
            self.db.execute("INSERT INTO profiles VALUES(10, ?)", (DEFAULT.id,))
        first, second, partial = pack(["101", "102"]), pack(["201", "202"]), pack(["201"])
        entries = {"fixture": [(DEFAULT, "classes")]}
        with patch("sync.download_archive", side_effect=[first, second, partial, partial]):
            for hour in range(3):
                refresh_due(self.store, self.now + timedelta(hours=hour), entries, {})
            self.assertEqual(self.store.state("fixture")[3], "coverage_loss")
            rows = self.db.execute("SELECT message FROM notification_outbox").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0].count("Стало:"), 2)
            source, digest, *_ = next(pending(self.db))
            self.assertTrue(approve(self.db, source, digest))
            refresh_due(self.store, self.now + timedelta(hours=3), entries, {})
            self.assertEqual(self.db.execute("SELECT count(*) FROM notification_outbox").fetchone()[0], 2)

    def test_notification_upgrade_preserves_queue(self):
        with self.db:
            self.db.execute("ALTER TABLE notification_outbox DROP COLUMN schedule_notice")
            self.bot.notifications.enqueue_message(10, "Сообщение")
        for _ in range(2):
            initialize(self.path)
        self.assertEqual(self.db.execute("SELECT message,schedule_notice FROM notification_outbox").fetchall(),
                         [("Сообщение", None)])

    def test_future_changes(self):
        from notifications import future_lessons, differences
        now = self.now.replace(hour=12, minute=0)
        day = now.date()
        def snapshot(lessons):
            return future_lessons([Dated(lessons)], DEFAULT, None, now)
        past = Lesson(1, 540, 635, "Прошедшая", "", "")
        lesson = Lesson(3, 770, 865, "Анализ", "101", "")
        old = snapshot({day: [past, lesson]})
        self.assertFalse(differences(old, snapshot({day: [Lesson(3, 770, 865, " АНА ЛИЗ ", "101", "")]})))
        edits = differences(old, snapshot({day+timedelta(days=1): [lesson]}))
        self.assertEqual(len(edits), 1)
        self.assertIn("Перенос", edits[0][2])
        self.assertIn("Убрано", differences(old, {})[0][2])
        self.assertIn("Добавлена", differences({}, old)[0][2])

    def test_formats_and_year_rollover(self):
        group = Group("TEST", "Test", "", 1, "Очная", "demo")
        old = class_tables(Path(__file__).with_name("sample.xls").read_bytes(), group, "sample.xls")
        book = Workbook()
        book.active.append(["Дата", "Время", "TEST"])
        book.active.append(["", "", ""])
        book.active.append(["14.09.2028", "10:00", "Тест", "101", "Пример А. Б."])
        data = BytesIO()
        book.save(data)
        tables = class_tables(data.getvalue(), group)
        self.assertEqual(list(old[0].days), list(tables[0].days))
        names, days = TeacherSchedule.table_index(tables, group)
        self.assertTrue(names)
        self.assertEqual(next(iter(days)).year, 2028)
        row = ["1", "Тест", "", "", "", "15.09.2028", "10:00", "101", "Пример А. Б."]
        xml = f'<w:document xmlns:w="{WORD_NS["w"]}"><w:tr>'
        xml += "".join(f"<w:tc><w:t>{v}</w:t></w:tc>" for v in row) + "</w:tr></w:document>"
        modern = exam_events("test.docx", archive("word/document.xml", xml))
        legacy = exam_events("test.doc", legacy_doc("Дисциплина\x07" + "\x07".join(row)))
        self.assertEqual(modern, legacy)
        self.assertEqual(modern[0][0].year, 2028)

    def test_calendar_reduction_and_improvement(self):
        from sync import add_counts, class_counts, reduced
        from schedule import Dated
        day = self.now.date()
        full, partial = set(), set()
        for result, size in [(full, 2), (partial, 1)]:
            add_counts(result, "classes", DEFAULT.id, class_counts([Dated({day: [1] * size})]))
        self.assertEqual(reduced(full, partial), {("classes", DEFAULT.id)})
        self.assertFalse(reduced(partial, full))

    def test_first_incomplete_and_truncated_download(self):
        other = Group("OTHER", "Test", "", 1, "Очная", "demo")
        entries = {"demo": [(DEFAULT, "exams"), (other, "exams")]}
        with patch("sync.download_archive", return_value=b"incomplete"), patch(
                "sync.validate_archive", return_value={("exams", DEFAULT.id)}):
            refresh_due(self.store, self.now, entries, {})
        self.assertEqual(self.store.state("demo")[3], "coverage_loss")
        self.assertIsNone(self.store.read("demo"))
        with patch("sync.download_archive", return_value=b"not a zip"):
            refresh_due(self.store, self.now, entries, {})
        self.assertIsNone(self.store.read("demo"))

    def test_monitor_probe_is_private_and_once(self):
        import service_health as health
        with patch.dict("os.environ", {"MONITOR_TEST_ONCE": "1"}), patch.object(health, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"ok":true,"result":{"chat":{"type":"private","id":12345}}}'
            health.test_notification_once(self.path.parent, None, None)
            for _ in range(2):
                health.test_notification_once(self.path.parent, "fixture", 12345)
            opener.return_value.open.assert_called_once()
            payload = json.loads(opener.return_value.open.call_args.args[0].data)
            self.assertEqual(payload["chat_id"], 12345)
            self.assertIn("Проверка связи", payload["text"])
            self.assertTrue(payload["protect_content"])

    def test_upload_grace(self):
        import service_health as health
        path = backup_if_due(self.path, self.now)
        start = time()
        with patch.dict("os.environ", {"BACKUP_REMOTE": "demo:private"}):
            def issues(delay):
                return health.conditions(self.db, self.path.parent, [], start + delay, start)
            self.assertNotIn("backup.external", issues(60))
            self.assertIn("backup.external", issues(610))
            path.with_suffix(".gz.exported").touch()
            self.assertNotIn("backup.external", issues(620))

    def test_owner_only_monitor(self):
        import service_health as health
        from urllib.error import URLError
        pin = self.path.parent / "recipient.txt"
        pin.write_text("12345", encoding="ascii")
        env = {"MONITOR_WEBHOOK_URL":"https://example.invalid/health",
               "MONITOR_TELEGRAM_TOKEN":"fixture", "MONITOR_TELEGRAM_CHAT":""}
        with patch.object(health, "RECIPIENT_FILE", pin), patch.dict("os.environ", env), \
                patch.object(health, "build_opener") as opener, patch.object(health, "deliver") as hook:
            result = opener.return_value.open.return_value.__enter__.return_value
            result.read.return_value = b'{"ok":true,"result":{"chat":{"type":"private","id":12345}}}'
            route = health.monitor_route()
            health.notify(*route, "telegram.poll", "open", time())
            req = opener.return_value.open.call_args.args[0]
            payload = json.loads(req.data)
            self.assertEqual(payload["chat_id"], 12345)
            self.assertTrue(payload["protect_content"])
            self.assertIn("Telegram", payload["text"])
            self.assertNotIn("fixture", payload["text"])
            for invalid in (b'{"ok":true,"result":null}',
                            b'{"ok":true,"result":{"chat":{"type":"group","id":12345}}}',
                            b'{"ok":true,"result":{"chat":{"type":"private","id":12346}}}'):
                result.read.return_value = invalid
                with self.assertRaises(OSError):
                    health.notify(*route, "telegram.poll", "open", time())
            opener.return_value.open.side_effect = URLError("unavailable")
            with self.assertRaises(OSError):
                health.notify(*route, "telegram.poll", "open", time())
            hook.assert_not_called()
            for wrong in ("-1234", "0", "01234", "12346", "@other", "1,2", str(1 << 52)):
                with patch.dict("os.environ", MONITOR_TELEGRAM_CHAT=wrong):
                    with self.assertRaises(ValueError):
                        health.monitor_route()
            with patch.dict("os.environ", MONITOR_TELEGRAM_TOKEN=""):
                self.assertEqual(health.monitor_route(), (None, None, None))
            with patch.dict("os.environ", TELEGRAM_BOT_TOKEN="fixture"):
                with self.assertRaises(ValueError):
                    health.monitor_route()
            pin.write_text("invalid", encoding="ascii")
            with self.assertRaises(ValueError):
                health.monitor_route()

    def test_private_monitor_retry_and_recovery(self):
        import service_health as health
        stop = Event()
        states = iter([{"backup.local"}, {"backup.local"}, {"backup.local"}, set()])
        def tick(*args):
            issues = next(states)
            if not issues:
                stop.set()
            return issues
        pin = self.path.parent / "recipient.txt"
        pin.write_text("12345", encoding="ascii")
        with patch.object(health, "RECIPIENT_FILE", pin), patch.dict("os.environ", {
                "MONITOR_TELEGRAM_TOKEN":"fixture", "MONITOR_TELEGRAM_CHAT":"",
                "MONITOR_WEBHOOK_URL":"https://example.invalid", "MONITOR_HEARTBEAT_URL":""}), \
                patch.object(health, "conditions", side_effect=tick), patch.object(stop, "wait"), \
                patch.object(health, "deliver") as hook, \
                patch.object(health, "telegram_alert", side_effect=[OSError(), None, None]) as send:
            run_monitor(self.path, ["telegram"], stop)
        hook.assert_not_called()
        self.assertEqual([(c.args[1], c.args[3]) for c in send.call_args_list],
                         [(12345, "open"), (12345, "open"), (12345, "resolved")])

    def test_monitor_telegram_and_heartbeat(self):
        stop = Event()
        states = iter([{"backup.repair"}, {"backup.repair"}, set()])
        def tick(*args):
            result = next(states)
            if not result:
                stop.set()
            return result
        env = {"MONITOR_TELEGRAM_TOKEN": "fixture", "MONITOR_TELEGRAM_CHAT": "12345",
               "MONITOR_HEARTBEAT_URL": "https://example.invalid/health", "MONITOR_WEBHOOK_URL": ""}
        with patch.dict("os.environ", env), patch("service_health.conditions", side_effect=tick), \
                patch.object(stop, "wait"), patch("service_health.deliver") as ping, \
                patch("service_health.telegram_alert") as send:
            run_monitor(self.path, ["telegram"], stop)
        self.assertEqual([x.args[3] for x in send.call_args_list], ["open", "resolved"])
        self.assertEqual([x.args[2] for x in ping.call_args_list], ["degraded", "degraded", "ok"])

    def test_recheck_legacy_period_after_restart(self):
        from service_health import schedule_issues
        now = self.now
        entries = {"demo": [(DEFAULT, "classes")]}
        period = current_period(now)
        self.store.save("demo", period, now, b"saved")
        with self.db:
            self.db.execute("DELETE FROM schedule_source_state WHERE share='demo'")
        stamp = now.timestamp()
        with patch("service_health.catalog_sources", return_value=entries), \
                patch("sync.download_archive", return_value=b"saved") as fetch, \
                patch("sync.validate_archive", return_value={("classes", DEFAULT.id)}):
            self.assertFalse(schedule_issues(self.db, stamp, stamp, {}, {}))
            self.assertIn("schedule.stale", schedule_issues(self.db, stamp, stamp, {}, {"schedule.stale": 1}))
            for _ in range(2):
                refresh_due(self.store, now, entries, {})
            fetch.assert_called_once()
            self.assertEqual(self.store.state("demo")[2], now.isoformat())
            self.assertFalse(schedule_issues(self.db, stamp+3601, stamp, {}, {}))

    def test_existing_schedule_incident_gets_details_once(self):
        import service_health as health
        stop = Event()
        with self.db:
            self.db.execute("CREATE TABLE monitor_incidents(name TEXT PRIMARY KEY, opened REAL, alerted INTEGER)")
            self.db.execute("INSERT INTO monitor_incidents VALUES('schedule.stale', 1, 1)")
        def tick(db, directory, platforms, stamp, started, details, retries, active):
            if stamp >= 300:
                stop.set()
                return set()
            details["schedule.stale"] = ["Подробности"]
            return {"schedule.stale"}
        with patch.object(health, "monitor_route", return_value=(None, "fixture", 12345)), \
                patch.object(health, "time", side_effect=[0, 0, 120, 180, 300]), \
                patch.object(health, "conditions", side_effect=tick), patch.object(stop, "wait"), \
                patch.object(health, "telegram_alert") as send, patch.object(health, "deliver"):
            run_monitor(self.path, ["telegram"], stop)
        self.assertEqual([call.args[3] for call in send.call_args_list], ["open", "resolved"])
        self.assertEqual(send.call_args_list[0].args[5], ["Подробности"])

    def test_schedule_alert_context_and_recovery(self):
        import service_health as health
        now = self.now
        last = now - timedelta(hours=15)
        entries = {"private_share": [(DEFAULT, "classes")]}
        self.store.save("private_share", current_period(last), last, b"saved")
        retry = {}
        stamp = now.timestamp()
        with patch("service_health.catalog_sources", return_value=entries), \
                patch("sync.download_archive", side_effect=TimeoutError("secret URL")):
            refresh_due(self.store, now, entries, retry)
            self.assertFalse(health.schedule_issues(self.db, stamp, stamp, retry, {}))
            issues = health.schedule_issues(self.db, stamp, stamp-1000, retry, {})
            detail = issues["schedule.stale"][0]
            for value in (DEFAULT.name, DEFAULT.code, f"{DEFAULT.course} курс", "истекло время",
                          last.strftime("%d.%m.%Y %H:%M"), (now+timedelta(hours=1)).strftime("%d.%m %H:%M")):
                self.assertIn(value, detail)
            self.assertNotIn("secret", detail)
            self.assertNotIn("private_share", detail)
            self.assertEqual(self.store.read("private_share")[1], b"saved")
            self.store.failure("private_share", now, "coverage_loss", "digest", [("classes", DEFAULT.id)])
            self.assertEqual(set(health.schedule_issues(self.db, stamp, stamp-1000, retry, {})), {"schedule.coverage"})
            self.store.save("private_share", current_period(now), now, b"saved")
            self.assertFalse(health.schedule_issues(self.db, stamp, stamp-1000, retry, {}))

    def test_free_day_keeps_two_dates_in_one_row(self):
        from schedule import Day
        now = datetime(2026, 12, 13, tzinfo=MOSCOW)
        before, after = now.date() - timedelta(days=1), now.date() + timedelta(days=1)
        with patch.object(self.bot.mau, "classes", return_value=[]), \
                patch.object(self.bot, "day_schedule", return_value=Day([], [])), \
                patch("bot.adjacent_class_days", return_value=(before, after)):
            text, keyboard = self.bot.schedule("today", 10, now, DEFAULT, subgroup=2)[0]
        self.assertIn("Ближайшие занятия", text)
        row = keyboard["inline_keyboard"][0]
        self.assertEqual([x["text"] for x in row], ["← 12 дек", "14 дек →"])
        self.assertEqual([x["callback_data"] for x in row], ["date:2026-12-12", "date:2026-12-14"])
        with patch.object(self.bot.teachers, "lessons", return_value=[]), \
                patch.object(self.bot.teachers, "neighbours", return_value=(None, after)), \
                patch.object(self.bot.teachers, "updated_at", return_value=None), \
                patch.object(self.bot, "teacher_credit_data", return_value=[]), \
                patch.object(self.bot, "teacher_session_data", return_value=[]):
            _, keys = self.bot.teacher_day("p", "abc", "Тест", [], now.date(), 10, now.date())[0]
        self.assertEqual(keys["inline_keyboard"][0][0]["callback_data"], "tday:p:abc:2026-12-14")
        self.assertEqual(keys["inline_keyboard"][0][0]["text"], "14 дек →")

    def test_week_single_send_and_edit(self):
        from bot import send_replies
        from schedule import Day, LessonEdit, SCHEDULE_DIVIDER
        from message_format import utf16_length
        lessons = [Lesson(i, 540+i*100, 635+i*100, "Анализ <А> & теория вероятностей", "101", "Пример А.А.")
                   for i in range(1, 5)]
        sample = Day(lessons, [])
        with patch.object(self.bot.mau, "classes", return_value=[]), \
                patch.object(self.bot, "day_schedule", return_value=sample):
            for mode in ("full", "notes", "extreme"):
                if mode == "notes":
                    sample.edits[lessons[0].key] = LessonEdit(cancelled=True, note="📝" * 800)
                if mode == "extreme":
                    sample.notes = ["x" * 10000]
                    sample.lessons = lessons * 12
                replies = self.bot.schedule("week", 10, self.now, DEFAULT, subgroup=2)
                self.assertEqual(len(replies), 1)
                text, keyboard = replies[0]
                self.assertLessEqual(utf16_length(text), 4000)
                self.assertGreaterEqual(text.count(SCHEDULE_DIVIDER), 7)
                if mode == "full":
                    self.assertGreater(len(text), 1800)
                    self.assertEqual(text.count("Пример А.А."), 28)
                else:
                    self.assertIn("❌", text)
                    self.assertIn("📝", text)
                    self.assertEqual(sum(len(row) for row in keyboard["inline_keyboard"][:-1]), 7)
                for message_id, method in ((None, "sendMessage"), (42, "editMessageText")):
                    self.api.reset_mock()
                    send_replies(self.api, 10, replies, message_id)
                    self.api.call.assert_called_once()
                    self.assertEqual(self.api.call.call_args.args[0], method)
                    if mode == "full":
                        self.assertIn("&lt;А&gt; &amp;", self.api.call.call_args.kwargs["text"])

    def test_weekly_metrics(self):
        from weekly_report import compare
        analytics.migrate(self.db, time())
        rows = list(compare(self.db, self.now.date()))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["end_exclusive"], rows[2]["start"])
        self.assertTrue(all(r["p95_bucket_seconds"] is None for r in rows))

    def test_partial_session_and_first_empty_source(self):
        def session(days):
            xml = f'<w:document xmlns:w="{WORD_NS["w"]}">'
            for day in days:
                row = ["1", "Тест", "", "", "", day, "10:00", "101", ""]
                xml += "<w:tr>" + "".join(f"<w:tc><w:t>{v}</w:t></w:tc>" for v in row) + "</w:tr>"
            return archive(DEFAULT.code + ".docx", archive("word/document.xml", xml + "</w:document>"))

        entries = {"demo": [(DEFAULT, "exams")]}
        full = session(["15.09.2028", "16.09.2028"])
        partial = session(["15.09.2028"])
        with patch("sync.download_archive", side_effect=[archive("readme.txt", "empty"), full,
                                                         OSError(), partial]):
            for i in range(4):
                refresh_due(self.store, self.now + timedelta(days=i), entries, {})
                if not i:
                    self.assertIsNone(self.store.read("demo"))
                else:
                    self.assertEqual(self.store.read("demo")[1], full)
        self.assertEqual(self.store.state("demo")[3], "coverage_loss")

    def test_corruption_repair_keeps_prior_copy(self):
        from service_health import conditions
        prior = backup_if_due(self.path, self.now - timedelta(days=1))
        saved = prior.read_bytes()
        path = backup_if_due(self.path, self.now)
        path.write_bytes(b"broken")
        marker = path.with_suffix(".gz.exported")
        marker.write_text("obsolete")
        self.assertIn("backup.local", conditions(self.db, self.path.parent, [], time(), time()))
        backup_if_due(self.path, self.now)
        self.assertIn("profiles", verify_archive(path))
        self.assertEqual(prior.read_bytes(), saved)
        self.assertFalse(marker.exists())

    def test_hourly_classes_and_exams(self):
        start = datetime(2026, 12, 31, 23, 59, tzinfo=MOSCOW)
        midnight = start + timedelta(minutes=1)
        self.assertEqual(current_period(midnight), "2027-01-01T00:00:00+03:00")
        self.assertEqual(len({current_period(midnight + timedelta(hours=i)) for i in range(24)}), 24)
        for kind in ("classes", "exams"):
            entries = {kind: [(DEFAULT, kind)]}
            with patch("sync.download_archive", return_value=b"same") as fetch, patch(
                    "sync.validate_archive", return_value={(kind, DEFAULT.id)}):
                for moment in (start, midnight, midnight + timedelta(minutes=59)):
                    refresh_due(self.store, moment, entries, {})
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(self.store.state(kind)[2], midnight.isoformat())
                self.assertEqual(self.store.revision(kind), start.isoformat())

    def test_source_disappearance_and_revision(self):
        now = self.now.replace(hour=4, minute=0)
        self.assertIn("T04:00", current_period(now))
        entries = {"demo": [(DEFAULT, "exams")]}
        with patch("sync.download_archive", side_effect=[b"old", b"old", b"empty"]), \
                patch("sync.validate_archive", side_effect=[{("exams", DEFAULT.id), ("exams@fixture=1", DEFAULT.id)}, set()]) as validate:
            for i in range(3):
                refresh_due(self.store, now + timedelta(days=i), entries, {})
            self.assertEqual(validate.call_count, 2)
        self.assertEqual(self.store.read("demo"), (now.isoformat(), b"old"))
        self.assertEqual(self.store.state("demo")[3], "coverage_loss")
        source, digest, _, missing, _ = next(pending(self.db))
        self.assertTrue(missing)
        self.assertFalse(approve(self.db, source, "stale"))
        self.assertTrue(approve(self.db, source, digest))
        with patch("sync.download_archive", return_value=b"empty"), patch("sync.validate_archive", return_value=set()):
            refresh_due(self.store, now + timedelta(days=3), entries, {})
        self.assertEqual(self.store.read("demo")[1], b"empty")
        self.assertFalse(approve(self.db, source, digest))

    def test_background_index_uses_published_snapshot(self):
        shared = TeacherIndex()
        reader = TeacherSchedule(self.bot.mau, shared)
        with patch.object(reader, "build_catalog", side_effect=AssertionError):
            self.assertEqual(reader.catalog(), {})
            shared.snapshot = ((), {"x": ("label", [])}, {}, {})
            self.assertIn("x", reader.catalog())

    def test_card_cannot_overwrite_newer_edit(self):
        target = Target(Lesson(1, 600, 690, "Тест", "", ""), (1,), True)
        day = self.now.date()
        rows = self.bot.edit_lesson(DEFAULT, day, target)[0][1]["inline_keyboard"]
        kind, token = rows[0][0]["callback_data"].split(":", 1)
        self.assertTrue(self.bot.edit_guard.resolve(kind, token))
        self.bot.edits.save(DEFAULT, day, target, note="Правка")
        self.assertIsNone(self.bot.edit_guard.resolve(kind, token))

    def test_restart_and_retention(self):
        stamp = self.now.timestamp()
        analytics.migrate(self.db, stamp)
        with self.db:
            for age in (89, 90):
                analytics.apply_event(self.db, "receive", str(age), "telegram", 10, "today", stamp-age*86400)
            self.db.execute("INSERT INTO ui_delivery(platform,method,params) VALUES('telegram','sendMessage',?)",
                            (json.dumps({"_request":"89"}),))
            analytics.maintain(self.db, stamp, startup=True)
        self.assertEqual(self.db.execute("SELECT id,state FROM analytics_request").fetchall(), [("89", "processing")])
        self.assertEqual(self.db.execute("SELECT count(*) FROM analytics_user_day").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM analytics_day").fetchone()[0], 2)

    def test_inbox_isolates_failed_event_and_persists_cursor(self):
        events = [(str(i), {"message": {"chat": {"id": i}}}) for i in (1, 2)]
        save_poll(self.db, "telegram", events, "next", time())
        with patch("runtime.process", side_effect=[ValueError(), None, ValueError(), ValueError()]) as process:
            for _ in range(3):
                with self.db:
                    self.db.execute("UPDATE incoming_event SET ready_at=0")
                drain_inbox(self.api, self.bot)
        self.assertEqual(process.call_count, 4)
        self.assertEqual(self.db.execute("SELECT position FROM platform_cursor").fetchone()[0], "next")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM incoming_event").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count FROM delivery_outcome WHERE state='quarantined'").fetchone()[0], 1)

    def test_bad_notification_releases_next(self):
        queue = Notifications(self.db)
        with self.db:
            for text in ("bad", "ok"):
                queue.enqueue_message(10, text)
        self.api.call.side_effect = [TransportError(403), 1]
        deliver_notifications(self.api, queue)
        deliver_notifications(self.api, queue)
        self.assertEqual(self.api.call.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM notification_outbox").fetchone()[0], 0)

    def test_snapshot_and_rollback(self):
        saved = backup_before_migration(self.path, "fixture", lambda db: False)
        with closing(sqlite3.connect(saved)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        self.assertIn("profiles", verify_archive(backup_if_due(self.path, self.now)))

    def test_external_copy_verification_and_no_repeat(self):
        path = backup_if_due(self.path, self.now)
        remote_copy = self.path.parent / "remote.age"

        def fake_command(args, **opts):
            if args[0] == "age":
                Path(args[4]).write_bytes(b"synthetic ciphertext")
            elif args[2].startswith("demo:"):
                shutil.copyfile(remote_copy, args[3])
            else:
                shutil.copyfile(args[2], remote_copy)

        with patch("backup_export.subprocess.run", side_effect=fake_command) as command:
            export_archive(path, "demo:private", "demo-public")
            export_archive(path, "demo:private", "demo-public")
        self.assertEqual(command.call_count, 3)
        self.assertEqual(remote_copy.read_bytes(), b"synthetic ciphertext")

    def test_health_open_and_resolved_only_once(self):
        stop = Event()
        stale = {"telegram.poll"}
        def states(*args):
            if states.steps:
                return states.steps.pop(0)
            stop.set()
            return set()
        states.steps = [stale, stale, set()]
        with patch.dict("os.environ", {"MONITOR_WEBHOOK_URL":"https://example.invalid/health"}), \
                patch("service_health.conditions", side_effect=states), patch.object(stop, "wait"), \
                patch("service_health.deliver") as send:
            run_monitor(self.path, ["telegram"], stop)
        self.assertEqual([x.args[2] for x in send.call_args_list], ["open", "resolved"])

    def test_no_blind_retry_after_ambiguous_send(self):
        queue = Notifications(self.db)
        with self.db:
            queue.enqueue_message(7, "test")
            self.db.execute("UPDATE notification_outbox SET in_flight=1")
        deliver_notifications(self.api, queue)
        self.api.call.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM delivery_outcome").fetchone()[0], "unknown")
