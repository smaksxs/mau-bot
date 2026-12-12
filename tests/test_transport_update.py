from datetime import date
from itertools import product
import json
import sqlite3
import unittest
from unittest.mock import Mock, patch

from bot import Bot, button, calendar_view
from catalog import DEFAULT
from keyboards import fits_vk, telegram_inline_rows
from platforms import vk_chat
from transport import Telegram, TelegramError, telegram
from vk import VK


class DeliveryFix(unittest.TestCase):
    def test_edit_then_plain_text_preserves_keyboard(self):
        keyboard = {"inline_keyboard": []}
        errors = [TelegramError("editMessageText", 400, "message can't be edited"),
                  TelegramError("sendMessage", 400, "can't parse entities"), {"message_id": 7}]
        with patch("transport.telegram_once", side_effect=errors) as call:
            result = Telegram("test").call("editMessageText", message_id=1, chat_id=10, reply_markup=keyboard,
                                           text="<b>Тест &amp; ответ</b>", parse_mode="HTML")
        self.assertEqual(result["message_id"], 7)
        self.assertEqual(call.call_args.args[2], dict(chat_id=10, reply_markup=keyboard, text="Тест & ответ"))

    def test_two_retries(self):
        fail = TelegramError("sendMessage", "нет связи", "TimeoutError")
        with patch("transport.sleep"), patch("transport.telegram_once", side_effect=[fail, fail, True]) as call:
            self.assertTrue(telegram("test", "sendMessage", text="тест"))
            self.assertEqual(call.call_count, 3)


class TelegramKeyboardLayout(unittest.TestCase):
    def test_related_actions_compact_at_the_telegram_transport(self):
        rows = [
            [button("📅 Сегодня", "today"), button("📆 Завтра", "tomorrow")],
            [button("🎓 Зачёты", "credits"), button("🗓 Выбрать дату", "calendar")],
            [button("👨‍🏫 Преподаватели", "tstart:p")],
            [button("👥 Подгруппа", "subgroups")],
            [button("🔁 Направления", "change")],
            [button("⚙️ Админ-панель", "admin")],
        ]
        keyboard = {"inline_keyboard": rows}
        with patch("transport.telegram_once", return_value={"message_id": 42}) as call:
            for method in ("sendMessage", "editMessageText"):
                Telegram("fixture").call(method, chat_id=9, text="Меню", reply_markup=keyboard)
                self.assertEqual(call.call_args.args[2]["reply_markup"]["inline_keyboard"],
                                 [*rows[:2], rows[2] + rows[3], rows[4] + rows[5]])
        self.assertEqual(len(keyboard["inline_keyboard"]), 6)

    def test_selection_keeps_every_item_and_long_labels(self):
        rows = [[button(f"Направление {n}", f"dir:{n}")] for n in range(13)]
        long_row = [button("Автоматизация технологических процессов и производств", "dir:long")]
        rows.insert(4, long_row)
        compact = telegram_inline_rows(rows)
        self.assertEqual([item for row in compact for item in row], [item for row in rows for item in row])
        self.assertLess(len(compact), len(rows))
        self.assertIn(long_row, compact)
        self.assertEqual(compact[0], rows[0] + rows[1])

    def test_calendar_and_existing_pagination_keep_separate_rows(self):
        calendar = calendar_view(date(2026, 12, 11))[0][1]["inline_keyboard"]
        self.assertEqual(telegram_inline_rows(calendar), calendar)
        buttons = [
            [button("Иванов И. И.", "tpick:p:abc")],
            [button("Петров П. П.", "tpick:p:def")],
            [button("◀️ Назад", "tlist:p:0")],
            [button("🔎 Ввести фамилию", "tquery:p")],
            [button("↪️ К направлениям", "change")],
        ]
        self.assertEqual(telegram_inline_rows(buttons), [buttons[0] + buttons[1], *buttons[2:]])

    def test_preview_and_homework_keep_actions_in_order(self):
        rows = [
            [button("🎓 Зачёты", "preview:cohort:1:credits")],
            [button("🗓 Выбрать дату", "preview:cohort:1:calendar")],
            [button("✅ Перейти в эту группу", "preview:cohort:1:confirm")],
            [button("↪️ К направлениям", "change")],
        ]
        self.assertEqual(telegram_inline_rows(rows), [rows[0] + rows[1], *rows[2:]])
        settings = [
            [button("📚 Домашнее задание", "hgroups:0")],
            [button("ДЗ · ВКЛ ✅", "hw_toggle")],
            [button("👤 Управление правами", "rights")],
            [button("🏠 Главное меню", "home")],
        ]
        self.assertEqual(telegram_inline_rows(settings), settings)


class SharedHomeLayout(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.api = VK("fixture", 1, self.db)

    def assert_delivery_layout(self, app, reply, expected):
        text, markup = reply[0]
        rows = markup["inline_keyboard"]
        for row in rows:
            self.assertIn(len(row), (1, 2))
        self.assertEqual([[item["callback_data"] for item in row] for row in rows], expected)
        if app.platform == "telegram":
            self.assertEqual(telegram_inline_rows(rows), rows)
            return
        self.assertTrue(markup["vk_section_page"])
        self.assertTrue(fits_vk(rows))
        body, keyboard = self.api.render(42, text, rows, section=True)
        self.assertEqual(body, text)
        rendered = json.loads(keyboard)["buttons"]
        self.assertEqual([[json.loads(item["action"]["payload"])["button"][0] for item in row]
                          for row in rendered], expected)
        self.assertIn("🗓 Ввести дату", [item["action"]["label"] for row in rendered for item in row])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vk_menus").fetchone(), (0,))

    def test_student_home_all_availability_and_permission_combinations(self):
        for platform in ("telegram", "vk"):
            app = Bot(Mock(), self.db, platform)
            chat = 42 if platform == "telegram" else vk_chat(42)
            for exams, credits, subgroup, homework, admin, steward in product((False, True), repeat=6):
                flags = (exams, credits, subgroup, homework, admin, steward)
                with (
                    self.subTest(platform=platform, flags=flags),
                    patch.object(app, "profile", return_value=DEFAULT),
                    patch.object(app, "schedule_subgroup", return_value=2 if subgroup else None),
                    patch.object(app, "student_credit_data", return_value=([1] if credits else [], None, False)),
                    patch.object(app.mau, "has_exams", return_value=exams),
                    patch.object(app.students, "homework_enabled", return_value=homework),
                    patch.object(app.students, "is_steward_for", return_value=steward),
                ):
                    self.assertEqual(app.can_edit(chat, admin), admin or steward)
                    expected = [["today", "tomorrow"], ["tstart:p", "calendar"]]
                    available = [key for key, enabled in (
                        ("exams", exams), ("credits", credits), ("change", True), ("subgroups", subgroup)
                    ) if enabled]
                    admin_in_pair = admin and len(available) % 2
                    if admin_in_pair:
                        available.append("admin")
                    expected.extend(available[i:i + 2] for i in range(0, len(available), 2))
                    if homework:
                        expected.append([f"hw:{DEFAULT.id}:0"])
                    if admin and not admin_in_pair:
                        expected.append(["admin"])
                    if steward and not admin:
                        expected.append(["editor"])
                    self.assert_delivery_layout(app, app.home(chat, admin), expected)

    def test_teacher_home_all_assessment_and_role_combinations(self):
        today = date(2026, 12, 11)
        for platform in ("telegram", "vk"):
            app = Bot(Mock(), self.db, platform)
            chat = 42 if platform == "telegram" else vk_chat(42)
            for exams, credits, homework, own, admin in product((False, True), repeat=5):
                with (
                    self.subTest(platform=platform, flags=(exams, credits, homework, own, admin)),
                    patch.object(app, "profile", return_value=DEFAULT),
                    patch.object(app.students, "teacher_role", return_value="teacher" if own else None),
                    patch.object(app.students, "homework_enabled", return_value=homework),
                    patch.object(app, "teacher_credit_data", return_value=[1] if credits else []),
                    patch.object(app, "teacher_session_data", return_value=[1] if exams else []),
                ):
                    expected = [
                        ["tday:m:teacher:today", "tday:m:teacher:tomorrow"],
                        ["tlist:m:all", "tcal:m:teacher:2026-12"],
                    ]
                    assessment = [key for key, active in (
                        ("texams:teacher", exams), ("tcredits:teacher", credits)
                    ) if active]
                    admin_in_pair = admin and len(assessment) == 1
                    if admin_in_pair:
                        assessment.append("admin")
                    if assessment:
                        expected.append(assessment)
                    if own and homework:
                        expected.append(["thw:teacher:0"])
                    if admin and not admin_in_pair:
                        expected.append(["admin"])
                    if own and not admin:
                        expected.append(["tcal:e:teacher:2026-12"])
                    if not own:
                        expected.append(["home"])
                    self.assert_delivery_layout(app, app.teacher_home(chat, "teacher", "Иванов", (), today, admin), expected)
