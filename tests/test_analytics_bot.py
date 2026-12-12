from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import re
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import patch

from analytics import Analytics, DAY, MOSCOW, Period, Report, apply_event, maintain, migrate, request_id
from bot import Bot, handle_update
from catalog import DEFAULT
from keyboards import fits_vk
from platforms import vk_chat
from runtime import connect, flush, initialize, process
from schedule import Mau
from sync import ScheduleStore
from transport import Telegram, TelegramError, TransportError
from vk import VK


class Fixture(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "bot.sqlite3"
        initialize(self.path)
        self.db = self.enterContext(closing(connect(self.path)))
        self.bots = {name: Bot(Mau(ScheduleStore(self.db)), self.db, name)
                     for name in ("telegram", "vk")}
        self.now = datetime.now(MOSCOW)
        self.users = {"telegram": 41, "vk": vk_chat(41)}

    @staticmethod
    def callback(chat, data, platform):
        return {"callback_query": {"id": ("cb", chat - vk_chat(1) + 1) if platform == "vk" else "cb",
                                   "data": data, "from": {"id": chat, "first_name": "Александр"},
                                   "message": {"chat": {"type": "private", "id": chat}, "message_id": 8}}}

    def seed(self):
        migrate(self.db, (self.now - timedelta(days=31)).timestamp())
        with self.db:
            for platform, bot in self.bots.items():
                for user in range(41, 49):
                    chat = user if platform == "telegram" else vk_chat(user)
                    username = f"reader{user}" if platform == "telegram" else f"id{user}"
                    bot.students.observe(chat, {"username": username, "first_name": "Александр"}, self.now)
                    self.db.execute("INSERT OR REPLACE INTO account_profiles(chat,name) VALUES (?,?)",
                                    (chat, f"Александр {user}"))
                    self.db.execute("INSERT INTO profiles VALUES(?,?)", (chat, DEFAULT.id))
                    self.db.execute("INSERT INTO cohort_subgroups VALUES(?,?,2)", (chat, DEFAULT.code))
                    token = request_id(platform, str(user))
                    stamp = self.now.timestamp() - (user - 41) * 2
                    apply_event(self.db, "receive", token, platform, chat, "today", stamp)
                    apply_event(self.db, "handle", token, stamp)
                    apply_event(self.db, "form", token, 1, True, stamp)
                    outcome = ("delivery_error", f"{platform}_api", "403") if user == 41 else (
                        "success", None, None)
                    apply_event(self.db, "result", token, *outcome, stamp + 0.1)
                self.db.execute("INSERT INTO access_roles(role,username,chat,platform) VALUES('a','fixture',?,?)",
                                (self.users[platform], platform))

    def test_both_real_transports_correlate_api_response_with_outbox(self):
        analytics = Analytics(self.path)
        self.addCleanup(analytics.close)
        tg, vk = Telegram("fixture"), VK("fixture", 5, self.db)
        for api in (tg, vk):
            platform = api.platform
            account = self.users[platform]
            bot = self.bots[platform]
            process(api, bot, "ack", self.callback(account, "noop", platform), analytics)
            process(api, bot, "ok", self.callback(account, "home", platform), analytics)
            process(api, bot, "ok", self.callback(account, "home", platform), analytics)
            with (patch("transport.telegram_once", return_value={"message_id": 101}),
                  patch.object(vk, "api", return_value=101)):
                flush(api, bot, analytics=analytics)
            process(api, bot, "fail", self.callback(account, "home", platform), analytics)
            failure = (TelegramError("editMessageText", 403, "private-secret")
                       if api is tg else TransportError(403))
            with patch("transport.telegram_once", side_effect=failure), patch.object(vk, "api", side_effect=failure):
                flush(api, bot, analytics=analytics)
            process(api, bot, "network", self.callback(account, "home", platform), analytics)
            network = TelegramError("editMessageText", "нет связи", "TimeoutError") if api is tg else TransportError("нет связи")
            with patch("transport.telegram_once", side_effect=network), patch.object(vk, "api", side_effect=network):
                flush(api, bot, analytics=analytics)
            with self.db:
                self.db.execute("UPDATE ui_delivery SET ready_at=0,queued_at=? WHERE platform=?",
                                (time() - 3601, platform))
            flush(api, bot, analytics=analytics)
        analytics.close()
        for platform in self.bots:
            for key, state in {"ack": "no_reply", "ok": "success", "fail": "delivery_error", "network": "unknown"}.items():
                row = self.db.execute("SELECT state,reason FROM analytics_request WHERE id=?",
                                      (request_id(platform, key),)).fetchone()
                self.assertEqual(state, row[0], (platform, key))
                self.assertNotIn("private-secret", row[1] or "")
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM ui_delivery").fetchone()[0])

    def test_main_menu_and_all_analytics_screens_on_both_platforms(self):
        self.seed()
        for platform, bot in self.bots.items():
            admin = self.users[platform]
            keys = bot.admin_action("admin", "", admin, self.now)[0][1]["inline_keyboard"]
            together = [(item["text"], item["callback_data"]) for item in keys[2]]
            self.assertEqual([("📣 Рассылка", "broadcast"), ("📊 Активность", "analytics")], together)
            self.assertEqual(["log", "stats"], [item["callback_data"] for item in keys[1]])
            for route, expected in {
                "root": "Запросов сегодня", "period": "Вернувшиеся", "popular": "Сегодня",
                "users": "Александр", "users:1": "Александр", "filters": "Фильтры",
                f"pick:{admin}": "неуспешных запросов", "history": "Сегодня",
                "feed": "Сегодня", "ff:func": "Функции", "trend": "DAU", "metric:hours": "00:00",
                "metric:days": "DAU", "health": "95%", "errors": "403",
                f"error:{request_id(platform, '41')}:group": "403", "attempts": "доставки",
                "platform": "Аккаунты", "ranges:period": "Выбор периода",
            }.items():
                with self.subTest(platform=platform, route=route):
                    text, keyboard = bot.action("an", route, admin, self.now, True)[0]
                    self.assertIn(expected, text)
                    if platform == "vk":
                        self.assertTrue(fits_vk(keyboard["inline_keyboard"]), route)
                        if route == "users":
                            _, vk_keyboard = VK("fixture", 5, self.db).render(
                                admin - vk_chat(1) + 1, str(text), keyboard["inline_keyboard"])
                            self.assertIn("👤", vk_keyboard)
            keyboard = bot.action("an", "errors", admin, self.now, True)[0][1]["inline_keyboard"]
            route = next(item["callback_data"] for row in keyboard for item in row
                         if re.match(r"an:group:0:[a-f0-9]{16}$", item["callback_data"]))
            text = bot.action("an", route[3:], admin, self.now, True)[0][0]
            self.assertIn("Ошибки", text)
            self.assertIn("Сегодня", text)

    def test_grants_and_revocation_are_checked_in_callbacks_and_manual_input(self):
        self.seed()
        for platform, bot in self.bots.items():
            admin = self.users[platform]
            other = admin + 1
            with self.db:
                self.db.execute("INSERT INTO access_roles(role,username,chat,platform) VALUES('s','fixture',?,?)",
                                (other, platform))
            result = bot.admin_action("an", "users", other, self.now)[0][0]
            self.assertIn("доступна администратору", result)
            transport = Telegram("fixture") if platform == "telegram" else VK("fixture", 5, self.db)
            with patch.object(transport, "call") as call:
                handle_update(transport, bot, self.callback(other, "an:feed", platform))
                self.assertEqual(["answerCallbackQuery"], [item.args[0] for item in call.call_args_list])
            bot.analytics.action(admin, "search:users", self.now)
            with self.db:
                self.db.execute("DELETE FROM access_roles WHERE role='a' AND chat=?", (admin,))
            result = bot.prompt_reply(admin, "Александр", None, False, self.now)
            self.assertIn("доступна администратору", result[0][0])

    def test_filters_sort_and_platform_scope(self):
        self.seed()
        report = Report(self.db)
        period = Period.preset("7", self.now)
        for filter_, expected in [
            ({"direction": DEFAULT.direction, "course": DEFAULT.course, "form": DEFAULT.form}, 8),
            ({"role": "a", "subgroup": 2, "active": True}, 1),
            ({"role": "t"}, 0), ({"search": "АЛЕКСАНДР 42"}, 1),
            ({"search": "id42"}, 1), ({"subgroup": 1}, 0),
        ]:
            for order in ("last", "registered", "requests", "days"):
                users = report.users("vk", period, self.now, filter_, order, 0, 20)
                self.assertEqual(expected, len(users), (filter_, order))
        tg = self.bots["telegram"]
        admin = self.users["telegram"]
        tg.analytics.action(admin, "scope:all:platform", self.now)
        self.assertEqual("telegram", tg.analytics.view(admin).platform)
        with patch.dict("os.environ", {"TELEGRAM_OWNER_ID": str(admin)}):
            text = tg.analytics.action(admin, "scope:all:platform", self.now)[0][0]
            self.assertIn("Telegram", text)
            self.assertIn("ВКонтакте", text)
            tg.analytics.action(admin, "", self.now, reset=True)
            self.assertEqual("telegram", tg.analytics.view(admin).platform)

    def test_custom_period_uses_calendar_in_telegram_and_date_input_in_vk(self):
        self.seed()
        for platform, bot in self.bots.items():
            admin = self.users[platform]
            bot.analytics.action(admin, "range:period", self.now)
            start = (self.now.date() - timedelta(days=2)).isoformat()
            stop = self.now.date().isoformat()
            if platform == "telegram":
                bot.action("an_month", f"period:{self.now:%Y-%m}", admin, self.now, True)
                bot.action("an_date", f"period:{start}", admin, self.now, True)
                bot.action("an_date", f"period:{stop}", admin, self.now, True)
            else:
                bot.prompt_reply(admin, start, None, True, self.now)
                bot.prompt_reply(admin, stop, None, True, self.now)
            period = bot.analytics.period(bot.analytics.view(admin), "period", self.now)
            self.assertEqual((self.now.date() - timedelta(days=2), self.now.date() + timedelta(days=1)),
                             (period.start, period.stop))

    def test_api_limit_retry_does_not_create_new_requests(self):
        analytics = Analytics(self.path)
        self.addCleanup(analytics.close)
        api = Telegram("fixture")
        bot = self.bots["telegram"]
        chat = self.users["telegram"]
        process(api, bot, "retry", self.callback(chat, "home", "telegram"), analytics)

        def limited(token, method, params, timeout):
            if method == "answerCallbackQuery":
                return True
            raise TelegramError(method, 429, retry_after=1)

        with patch("transport.telegram_once", side_effect=limited):
            flush(api, bot, analytics=analytics)
        with self.db:
            self.db.execute("UPDATE ui_delivery SET ready_at=0")
        with patch("transport.telegram_once", return_value={"message_id": 404}):
            flush(api, bot, analytics=analytics)
        analytics.close()
        token = request_id("telegram", "retry")
        self.assertEqual([(token, "success", 1)], self.db.execute(
            "SELECT id,state,retries FROM analytics_request").fetchall())
        self.assertEqual([("api_limit", "429", 1)], Report(self.db).attempts(token))

    def test_vk_start_responses_release_queued_messages_and_confirm_requests(self):
        analytics = Analytics(self.path)
        self.addCleanup(analytics.close)
        api = VK("fixture", 5, self.db)
        bot = self.bots["vk"]
        chat = self.users["vk"]
        update = {"message": {"chat": {"type": "private", "id": chat}, "from": {"id": chat}, "text": "/start"}}
        process(api, bot, "vk-send-0", update, analytics)
        process(api, bot, "vk-send-list", update, analytics)
        results = [{"response": 0},
                   {"response": [{"peer_id": 41, "message_id": 0, "conversation_message_id": 82}]}]
        with patch("vk.request_json", side_effect=results) as request:
            self.assertFalse(flush(api, bot, analytics=analytics))
        analytics.close()
        self.assertEqual(2, request.call_count)
        self.assertEqual([("success", 0), ("success", 0)], self.db.execute(
            "SELECT state,retries FROM analytics_request ORDER BY received").fetchall())

    def test_vk_send_rejects_recipient_errors_and_unconfirmed_edits(self):
        api = VK("fixture", 5, self.db)
        with patch("vk.request_json", return_value={"response": [{"peer_id": 41, "error": {"code": 901}}]}):
            with self.assertRaises(TransportError) as caught:
                api.api("messages.send", peer_id=41)
        self.assertEqual(403, caught.exception.code)
        for result in ({"response": False}, {"response": -1}, {"response": [{"peer_id": 42, "message_id": 12}]}, {}):
            with patch("vk.request_json", return_value=result), self.assertRaises(TransportError):
                api.api("messages.send", peer_id=41)
        with patch("vk.request_json", return_value={"response": 0}), self.assertRaises(TransportError):
            api.api("messages.edit", peer_id=41)

    def test_vk_verifies_an_ambiguous_send_by_matching_the_outgoing_random_id(self):
        api = VK("fixture", 5, self.db)
        history = {"response": {"items": [
            {"peer_id": 41, "out": 1, "from_id": -5, "random_id": 61, "conversation_message_id": 89},
            {"peer_id": 41, "out": 1, "from_id": -5, "random_id": 62, "conversation_message_id": 96},
        ]}}
        with patch("vk.request_json", side_effect=[{"response": -1}, history]) as request:
            result = api.deliver(41, "Меню", "{}", random_id=62)
        self.assertEqual(96, result)
        self.assertTrue(request.call_args.args[0].endswith("/messages.getHistory"))

    def test_vk_unconfirmed_send_releases_the_next_reply_after_final_attempt(self):
        analytics = Analytics(self.path)
        self.addCleanup(analytics.close)
        api = VK("fixture", 5, self.db)
        bot = self.bots["vk"]
        chat = self.users["vk"]
        update = {"message": {"chat": {"type": "private", "id": chat}, "from": {"id": chat}, "text": "/start"}}
        process(api, bot, "vk-unconfirmed", update, analytics)
        process(api, bot, "vk-next", update, analytics)
        with self.db:
            self.db.execute("UPDATE ui_delivery SET attempts=12 WHERE id=(SELECT MIN(id) FROM ui_delivery)")
        history = {"response": {"items": [
            {"peer_id": 41, "out": 0, "from_id": 41, "random_id": 2, "conversation_message_id": 89}
        ]}}
        with patch("vk.request_json", side_effect=[{"response": -1}, history, {"response": 24}]):
            self.assertFalse(flush(api, bot, analytics=analytics))
        analytics.close()
        self.assertEqual([("unknown", 1), ("success", 0)], self.db.execute(
            "SELECT state,retries FROM analytics_request ORDER BY received").fetchall())

    def test_startup_rechecks_only_previously_unconfirmed_vk_sends_once(self):
        migrate(self.db, self.now.timestamp())
        with self.db:
            for platform, token in (("vk", "old"), ("vk", "unrelated"), ("telegram", "tg")):
                self.db.execute("""INSERT INTO ui_delivery(platform,method,params,queued_at,ready_at,attempts)
                    VALUES(?,'sendMessage',json_object('_request',?),?,?,12)""",
                                (platform, token, time(), time() + 300))
            for token in ("old", "tg"):
                self.db.execute("""INSERT INTO analytics_attempt(request_id,stamp,category,reason)
                    VALUES(?,?,'vk_api','invalid_response')""", (token, time()))
        initialize(self.path)
        with self.db:
            self.assertEqual([("old",)], self.db.execute(
                "SELECT json_extract(params,'$._request') FROM ui_delivery WHERE ready_at=0").fetchall())
            self.db.execute("UPDATE ui_delivery SET ready_at=?", (time() + 300,))
        initialize(self.path)
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM ui_delivery WHERE ready_at=0").fetchone()[0])

    def test_percentiles_are_available_after_deleting_old_success_details(self):
        migrate(self.db, self.now.timestamp())
        stamp = self.now.timestamp() - 31 * DAY
        with self.db:
            for n in range(1, 21):
                token = request_id("telegram", str(n))
                apply_event(self.db, "receive", token, "telegram", 41, "today", stamp)
                apply_event(self.db, "handle", token, stamp)
                apply_event(self.db, "form", token, 1, False, stamp)
                apply_event(self.db, "result", token, "success", None, None, stamp + n / 8)
            maintain(self.db, self.now.timestamp())
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM analytics_request").fetchone()[0])
        p50, p95, p99, estimated = Report(self.db).health(
            Period.preset("all", self.now), "telegram", self.now.timestamp() - 30 * DAY)
        self.assertTrue(estimated)
        self.assertEqual((1.35, 2.4, 2.5), (p50, p95, p99))

    def test_migration_and_retention_on_existing_database(self):
        bot = self.bots["telegram"]
        chat = self.users["telegram"]
        old = self.now - timedelta(days=100)
        with self.db:
            bot.students.observe(chat, {"username": "prev"}, old)
            self.db.execute("INSERT INTO user_activity VALUES(?,75)", (chat,))
            self.db.execute("INSERT INTO profiles VALUES(?,?)", (chat, DEFAULT.id))
        migrate(self.db, self.now.timestamp())
        migrate(self.db, self.now.timestamp() + 1)
        self.assertEqual(old.timestamp(), self.db.execute("SELECT registered FROM analytics_account").fetchone()[0])
        with self.db:
            for key, days, state in (("old_reply", 31, "success"), ("still_error", 45, "delivery_error"),
                                     ("old_error", 91, "delivery_error")):
                stamp = self.now.timestamp() - days * DAY
                token = request_id("telegram", key)
                apply_event(self.db, "receive", token, "telegram", chat, "today", stamp)
                apply_event(self.db, "handle", token, stamp)
                apply_event(self.db, "form", token, 1, False, stamp)
                apply_event(self.db, "result", token, state, "telegram_api", "403", stamp + 0.1)
            maintain(self.db, self.now.timestamp())
        self.assertEqual([(request_id("telegram", "still_error"),)], self.db.execute(
            "SELECT id FROM analytics_request").fetchall())
        self.assertEqual((3, 1, 1, 0, 1, 2), Report(self.db).summary(
            Period.preset("all", self.now), "telegram")[:6])
        self.assertEqual((75, None), self.db.execute(
            "SELECT legacy_score,registered FROM analytics_account").fetchone())
        self.assertEqual([(DEFAULT.id,)], self.db.execute("SELECT cohort FROM profiles").fetchall())
        self.assertEqual([("Первый вход",)], self.db.execute("SELECT action FROM action_log").fetchall())

    def test_writer_overflow_is_bounded_and_number_of_dropped_events_is_persisted(self):
        analytics = Analytics(self.path, capacity=2)
        self.addCleanup(analytics.close)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda n: analytics.emit("receive", request_id("vk", str(n)), "vk",
                                                      vk_chat(n + 1), "today", time()), range(120)))
            self.assertLessEqual(analytics.queue.qsize(), 2)
            self.assertGreater(analytics.lost, 0)
        finally:
            self.db.rollback()
        analytics.close()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(analytics.lost, Report(db).coverage()["lost"])
            self.assertEqual(120, analytics.lost + db.execute("SELECT COUNT(*) FROM analytics_request").fetchone()[0])
