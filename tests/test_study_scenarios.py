from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
from unittest import TestCase
from unittest.mock import Mock, patch

from bot import Bot, handle_update, profile_key
from catalog import Group
from editor import Target
from keyboards import fits_vk
from platforms import vk_chat
from schedule import Lesson
from sync import MOSCOW
from teacher_schedule import TeachingLesson


def buttons(replies):
    return {item["text"]: item["callback_data"]
            for _, keyboard in replies if keyboard
            for row in keyboard["inline_keyboard"] for item in row}


class StudyScenarios(TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.mau = Mock(store=None)
        self.mau.has_subgroups.return_value = True
        self.bots = {name: Bot(self.mau, self.db, name) for name in ("telegram", "vk")}
        self.chats = {"telegram": 61, "vk": vk_chat(61)}
        self.now = datetime(2030, 3, 4, 12, tzinfo=MOSCOW)
        self.group = Group("ТЕСТ-11", "Тест", "Учебный", 1, "Очная", "")
        self.lesson = Lesson(1, 540, 630, "Практикум", "", "")
        self.target = Target(self.lesson, (1, 2), True)
        self.teacher = "fixture"
        self.event = TeachingLesson("pair", ((self.group, self.target),))
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO bot_settings VALUES ('homework',1)")
            for platform, chat in self.chats.items():
                self.db.execute("INSERT INTO access_roles(role,username,chat,teacher,platform) VALUES ('t',?,?,?,?)",
                                ("fixture", chat, self.teacher, platform))
                bot = self.bots[platform]
                bot.teachers = Mock()
                bot.teachers.catalog.return_value = {self.teacher: ("Преподаватель", ())}
                bot.teachers.lessons.return_value = [self.event]
        self.enterContext(patch.dict("bot.GROUPS", {self.group.id: self.group}))
        self.enterContext(patch.dict("teacher_homework.GROUPS", {self.group.id: self.group}))

    def callback(self, bot, action):
        chat = self.chats[bot.platform]
        transport = Mock()
        transport.call.return_value = {"message_id": 9}
        handle_update(transport, bot, {"callback_query": {
            "id": "test", "data": action, "from": {"id": chat},
            "message": {"chat": {"type": "private", "id": chat}, "message_id": 2}}})
        return transport

    def test_navigation_during_input_and_literal_slash(self):
        for platform, bot in self.bots.items():
            chat = self.chats[platform]
            with self.subTest(platform=platform), patch.object(bot, "action", return_value=[("Экран", {})]) as action:
                for kind in ("note", "hwrite", "thwrite"):
                    for command, destination in (("/menu", "home"), ("/start", "home"), ("/today", "today")):
                        with self.subTest(command=command, kind=kind), patch.object(bot, "profile", return_value=self.group):
                            bot.prompts[chat] = (2, kind, "fixture")
                            bot.answer(command, chat, self.now)
                            self.assertIsNone(bot.prompts.get(chat))
                            self.assertEqual(action.call_args.args[0], destination)
                    for cancel in ("/cancel", "button"):
                        bot.prompts[chat] = (2, kind, "fixture")
                        if cancel == "button":
                            self.callback(bot, "input_cancel")
                        else:
                            bot.answer(cancel, chat, self.now)
                        self.assertIsNone(bot.prompts.get(chat))
                with patch.object(bot, "prompt_reply", return_value=[("Сохранено", {})]) as reply:
                    bot.answer("/пример и a/b", chat, self.now)
                    self.assertEqual(reply.call_args.args[1], "/пример и a/b")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM homework").fetchone()[0], 0)

    def test_relative_teacher_day_and_legacy_selected_date(self):
        click = datetime(2030, 3, 4, 22, tzinfo=timezone.utc)
        for platform, bot in self.bots.items():
            chat = self.chats[platform]
            with self.subTest(platform=platform), patch.object(bot, "teacher_session_data", return_value=[]), \
                    patch.object(bot, "teacher_credit_data", return_value=[]), patch.object(bot, "teacher_day") as day:
                menu = buttons(bot.teacher_home(chat, self.teacher, "Преподаватель", (), self.now.date()))
                self.assertIn("👨‍🏫 Другой преподаватель", menu)
                for action, expected in ((menu["📅 Сегодня"], 5), (menu["📆 Завтра"], 6),
                                         (f"tday:m:{self.teacher}:2030-03-02", 2)):
                    kind, value = action.split(":", 1)
                    bot.action(kind, value, chat, click, False)
                    self.assertEqual(day.call_args.args[4].day, expected)

    def test_group_codes_and_back_steps(self):
        choices = [self.group, Group("ТЕСТ-12", "Тест", "Учебный", 1, "Очная", ""),
                   Group("ТЕСТ-31", "Тест", "Учебный", 1, "Заочная", ""),
                   Group("ТЕСТ-41", "Тест", "Другой", 1, "Очная", "")]
        key = profile_key(self.group)
        with patch.dict("bot.GROUPS", {group.id: group for group in choices}, clear=True), \
                patch.dict("bot.DIRECTIONS", {"test": "Тест"}, clear=True):
            for bot in self.bots.values():
                def screen(callback):
                    kind, value = callback.split(":", 1)
                    return buttons(bot.action(kind, value, self.chats[bot.platform], self.now, False))
                form = screen(f"pr:test:{key}")
                self.assertEqual(form["↪️ К профилям"], "dir:test")
                courses = screen(form["Очная"])
                self.assertEqual(screen(courses["↪️ К форме обучения"]), form)
                groups = screen(courses["1 курс"])
                self.assertEqual(screen(groups["↪️ К курсам"]), courses)
                self.assertEqual(set(groups) - {"↪️ К курсам"}, {"ТЕСТ-11", "ТЕСТ-12"})
                subgroup = screen(groups["ТЕСТ-11"])
                self.assertEqual(screen(subgroup["↪️ К группам"]), groups)

    def test_subgroup_scope_and_old_homework(self):
        today = self.now.date()
        bot = self.bots["telegram"]
        with self.db:
            for code, day, body in (("1", today, "первое"), ("2", today, "чужое"), ("12", today, "всем"),
                                    ("12", today - timedelta(days=1), "архив")):
                target = Target(self.lesson, tuple(map(int, code)), True)
                bot.students.insert_homework(self.group, day, target, body)
            key = bot.students.insert_homework(self.group, today, self.target, "прежняя запись")
            self.db.execute("UPDATE homework SET lesson_code='legacy' WHERE id=?", (key,))
        for platform, bot in self.bots.items():
            first = bot.homework_list(self.group, 0, today=today, subgroup=1)
            for text in ("Ближайшие задания", "1-я подгруппа", "Вся группа", "Подгруппа не указана", "прежняя запись"):
                self.assertIn(text, first[0][0])
            self.assertNotIn("чужое", first[0][0])
            self.assertNotIn("архив", first[0][0])
            self.assertIn("Прошедшие задания", bot.homework_list(self.group, 1, today=today, subgroup=1)[0][0])
            self.assertIn("чужое", bot.homework_list(self.group, 0, today=today, subgroup=2)[0][0])

    def test_teacher_homework_card_edit_conflict_access_and_old_actions(self):
        for platform, bot in self.bots.items():
            chat = self.chats[platform]
            stamp = f"{self.teacher}:{self.now.date()}:pair:all"
            body = "Учебное задание. " * 44
            with self.subTest(platform=platform):
                bot.prompts[chat] = (2, "thwrite", stamp)
                self.assertIn("✅ ДЗ добавлено", bot.answer(body, chat, self.now)[0][0])
                listing = bot.action("thw", f"{self.teacher}:0", chat, self.now, False)
                self.assertNotIn(body.strip(), listing[0][0])
                if platform == "vk":
                    self.assertTrue(fits_vk(listing[0][1]["inline_keyboard"]))
                _, card = list(buttons(listing).values())[0].split(":", 1)
                full = bot.action("thcard", card, chat, self.now, False)
                self.assertIn(body.strip(), full[0][0])
                fix = buttons(full)["✏️ Исправить текст"]
                self.callback(bot, fix)
                self.assertEqual(bot.prompts[chat][1], "thfix")
                self.assertIn("Текст задания исправлен", bot.answer("Новый текст", chat, self.now)[0][0])
                self.assertIsNone(bot.prompts.get(chat))
                self.callback(bot, fix)
                self.assertIsNone(bot.prompts.get(chat))
                latest = buttons(bot.action("thcard", card, chat, self.now, False))["✏️ Исправить текст"]
                self.callback(bot, latest)
                key = int(card.split(":")[1])
                self.assertTrue(bot.students.revise_teacher_homework(self.teacher, key, "Новый текст", "Ещё правка", chat, self.now))
                self.assertIn("Задание изменилось", bot.answer("Старый черновик", chat, self.now)[0][0])
                self.assertFalse(bot.students.revise_teacher_homework(self.teacher, key, "Ещё правка", "Чужая", 83, self.now))
                self.assertIn("недоступно", bot.action("thcard", card, 83, self.now, False)[0][0])
                self.assertIn("удалено", bot.action("thdel", card, chat, self.now, False)[0][0])
                self.assertIn("недоступно", bot.action("thcard", card, chat, self.now, False)[0][0])

    def test_stale_homework_button_has_exit_after_disable(self):
        self.db.execute("UPDATE bot_settings SET value=0 WHERE name='homework'")
        for bot in self.bots.values():
            for action in (f"hw:{self.group.id}:0", f"thw:{self.teacher}:0"):
                calls = self.callback(bot, action).call.call_args_list
                edited = next(call.kwargs for call in calls if call.args == ("editMessageText",))
                self.assertIn("сейчас отключены", edited["text"])
                self.assertEqual(edited["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "home")

    def test_mobile_teacher_choices(self):
        other = Group("ТЕСТ-12", "Тест", "Учебный", 1, "Заочная", "")
        self.enterContext(patch.dict("bot.GROUPS", {other.id:other}))
        shared = TeachingLesson("shared", ((self.group, self.target), (other, self.target)))
        for bot in self.bots.values():
            bot.teachers.lessons.return_value = [self.event, shared]
            for mode in ("e", "w"):
                day = bot.teacher_day(mode, "fixture", "Тест", [], self.now.date(), 61)
                self.assertIn(other.code, day[0][0])
                self.assertEqual(len([v for v in buttons(day).values() if v.startswith("tlesson:")]), 2)
                choice = bot.teacher_lesson(mode, "fixture", self.now.date(), shared)
                self.assertIn(other.code, choice[0][0])
                if mode == "w":
                    from keyboards import telegram_inline_rows
                    grid = choice[0][1]["inline_keyboard"]
                    top = self.vk_rows(choice)[0] if bot.platform == "vk" else [
                        item["text"] for item in telegram_inline_rows(grid)[0]]
                    self.assertEqual(top, ["Всему потоку"])
                for n, group in enumerate([self.group, other], 1):
                    self.assertTrue(any(label.startswith(str(n)) and data.endswith(":" + group.id)
                                        for label, data in buttons(choice).items()))

    def test_mobile_lesson_type_before_title(self):
        title = "Цифровая культура и программирование"
        targets = [Target(Lesson(2, 600, 680, title + end, "", ""), (1, 2), False)
                   for end in (" (пр)", " зачет")]
        with patch("bot.lesson_targets", return_value=targets):
            for bot in self.bots.values():
                for screen in (bot.edit_day(self.group, self.now.date()),
                               bot.homework_action("hdate", f"{self.now.date()}:{self.group.id}",
                                                   self.group, 61, self.now)):
                    self.assertIn(title, screen[0][0])
                    for kind, target in zip(("Практика", "Зачёт"), targets):
                        self.assertTrue(any(kind in label[:16] and action.endswith(target.code)
                                            for label, action in buttons(screen).items()))

    def test_mobile_vk_group_pair(self):
        bot = self.bots["vk"]
        groups = [Group("ТЕСТ-ОПИс26" + suffix, "Тест", "Учебный", 1, form, "")
                  for suffix, form in (("з-1", "Заочная"), ("о-1", "Очная"))]
        # Two profiles of each form trigger the code-based picker.
        others = [Group("ТЕСТ-ДОП" + str(i), "Тест", "Я", 1, g.form, "") for i, g in enumerate(groups)]
        with patch.dict("bot.GROUPS", {g.id:g for g in groups + others}, clear=True):
            for options in ({}, {"steward":True}, {"homework":True}):
                screen = bot.admin_group_picker(0, **options)
                for g in groups:
                    self.assertIn(g.code, screen[0][0])
                    self.assertTrue(any(g.form in title and data.endswith(g.id)
                                        for title, data in buttons(screen).items()))

    def test_mobile_role_removal(self):
        for bot in self.bots.values():
            with patch.object(bot.students, "role_page", return_value=(0, 1, [
                    (8, "fixture", 41, self.group.id), (9, "fixture", 42, self.group.id)])):
                screen = bot.role_list("s", 0, removing=True)
                self.assertIn(self.group.code, screen[0][0])
                self.assertIn("41", screen[0][0])
                self.assertEqual([x for x in buttons(screen).values() if x.startswith("rdelete:")],
                                 ["rdelete:s:8:0","rdelete:s:9:0"])
                self.assertTrue(any("№2" in label for label in buttons(screen)))

    def vk_rows(self, screen):
        import json
        from vk import VK
        api = VK("test", 1, self.db)
        text, markup = screen[0]
        _, raw = api.render(61, text, markup["inline_keyboard"], section=markup.get("vk_section_page", False))
        rows = json.loads(raw)["buttons"]
        self.assertTrue(fits_vk(rows))
        return [[item["action"]["label"] for item in row] for row in rows]

    def test_mobile_directions_navigation(self):
        from catalog import DIRECTIONS
        bot = self.bots["vk"]
        with patch.object(bot, "profile", return_value=self.group):
            first = bot.action("change", "", 61, self.now, False)
            second = bot.action("change", "1", 61, self.now, False)
        self.assertIn("👨‍🏫 Преподаватели", self.vk_rows(first)[-2])
        self.assertEqual(self.vk_rows(second)[-1], ["🏠 Главное меню", "◀️ Назад"])
        self.assertEqual(buttons(first)["Далее ▶️"], "change:1")
        self.assertEqual(buttons(second)["◀️ Назад"], "change")
        actions = [item for screen in (first, second) for item in buttons(screen).values()
                   if item.startswith("dir:")]
        self.assertCountEqual(actions, ["dir:" + key for key in DIRECTIONS])

    def test_mobile_edit_navigation(self):
        screen = self.bots["vk"].edit_lesson(self.group, self.now.date(), self.target)
        self.assertEqual(self.vk_rows(screen), [["❌ Отменить пару"], ["❗ Добавить заметку"],
                                                ["↪️ Назад", "🏠 Главное меню"]])
        self.assertTrue(buttons(screen)["❌ Отменить пару"].startswith("cancel:~"))

    def test_mobile_analytics_back_period_and_filters(self):
        for bot in self.bots.values():
            with patch.object(bot.analytics, "allowed", return_value=True):
                def menu(value):
                    return buttons(bot.analytics.action(61, value, self.now))
                for days in ("7", "30"):
                    self.assertEqual(menu("ranges:users")[days + " дней"], "an:setperiod:users:" + days)
                choices = menu("filters:direction:1")
                self.assertEqual(choices["↪️ К фильтрам"], "an:filters")
                self.assertEqual(choices["◀️ Назад"], "an:filters:direction:0")
                self.assertEqual(menu("ff:func:1")["Пары преподавателя"], "an:func:teacher_date")
                self.assertEqual(menu("ff:func:4")["Нажатие · другое"], "an:func:callback")
                self.assertEqual(menu("ff:func:4")["Сообщение · другое"], "an:func:message")

    def test_mobile_roles_preview_and_broadcast(self):
        from bot import BROADCAST_TARGETS
        from catalog import DEFAULT
        from keyboards import telegram_inline_rows
        self.assertEqual([x[0] for x in BROADCAST_TARGETS.values()], ["Обе сети", "Telegram", "ВК"])
        for name, bot in self.bots.items():
            roles = bot.role_action("rights", "", 61, self.now)
            rows = self.vk_rows(roles) if name == "vk" else [
                [item["text"] for item in row] for row in telegram_inline_rows(roles[0][1]["inline_keyboard"])]
            self.assertEqual(rows, [["Администраторы", "Старосты"], ["Преподаватели"],
                                    ["↪️ К панели", "🏠 Главное меню"]])
            with patch.object(bot, "profile", return_value=self.group):
                screen = bot.preview_action(DEFAULT.id + ":1:confirm", 61, False, self.now)
                self.assertTrue(buttons(screen)["Сменить" if name == "vk" else "✅ Сменить группу"].endswith(":accept"))
                if name == "vk":
                    self.assertEqual(self.vk_rows(screen), [["Сменить", "Не менять"]])
