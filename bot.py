from calendar import Calendar
from collections import OrderedDict
from dataclasses import replace
from datetime import date, datetime, timedelta
import re
from secrets import token_hex
import sqlite3
import sys

from analytics_ui import AnalyticsMenu
from transport import TransportError
from platforms import VK_BASE, primary_owner
from catalog import group_details, group_profile, direction_label, direction_display, CLOUD, DEFAULT, DIRECTIONS, GROUPS, SITE, short_id
from dialogs import Dialogs
from edit_guard import EditGuard, MUTATIONS, STALE
from editor import NOTE_LIMIT, Edits, lesson_targets
from keyboards import compact_button_rows, fits_vk, NEXT_PAGE, PREVIOUS_PAGE, clarify_back_buttons, menu_rows, vk_item_capacity, vk_item_pages
from notifications import Notifications
from mobile_ui import group_choices, teacher_choices, lesson_choices, label_vk_pairs, ambiguous
from message_format import FormattedText, prefixed_slice, slice_entities, utf16_length, with_heading
from schedule import (SCHEDULE_DIVIDER, LessonEdit, Mau, ScheduleError, adjacent_class_days, assessment_completed, cancellation_text,
                      classes_for, credit_entries, date_label, day_message, interval, minutes, join_schedule_text,
                      lesson_details, lesson_time, schedule_bold, schedule_note, slice_schedule_text,
                      telegram_schedule_payload, updated_label, week_message, WeekText, section_heading)
from student_data import StudentData
from sync import MOSCOW
from teacher_schedule import TeacherSchedule, teacher_key, teacher_names
from teacher_homework import TeacherHomework, TeachingSelection

MONTHS = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
          "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
COMMANDS = {
    "/today": "today", "/tomorrow": "tomorrow", "/date": "calendar",
    "/exams": "exams", "/group": "subgroups", "/week": "week",
    "📅 Сегодня": "today", "Сегодня": "today", "Завтра": "tomorrow",
    "🗓 Выбрать дату": "calendar", "✍️ Сессия": "exams", "🎓 Сессия": "exams", "Сессия": "exams",
    "👥 Подгруппа": "subgroups", "Внести изменения": "editor",
}
EDIT_ACTIONS = {"editor", "ecal", "edate", "lesson", "cancel", "restore", "note", "clear"}
ROLE_ACTIONS = {"rights", "roles", "radd", "rremove", "rdelete", "rgroups", "rgroup", "rconfirm"}
ANALYTICS_ACTIONS = {"analytics", "top", "an", "an_date", "an_month"}
ADMIN_ACTIONS = {"admin", "log", "stats", "hgroups", "hgroup", "egroups", "egroup", "broadcast", "broadcast_scope", "broadcast_send", "broadcast_cancel", "hw_toggle", "thw_toggle"} | ROLE_ACTIONS | ANALYTICS_ACTIONS
ROLE_TITLES = {"a": "⚙️ Права администратора", "s": "🎓 Права старосты", "t": "👨‍🏫 Права преподавателя"}
TEACHER_ACTIONS = {"tstart", "tlist", "tquery", "tpick", "thome", "tcal", "tday", "tlesson",
                   "tmut", "tnote", "thwrite", "thw", "thremove", "thdel", "thcard", "thfix", "tcredits", "texams"}
HOMEWORK_ACTIONS = {"hw", "hcal", "hdate", "hwrite", "hremove", "hdelete"}
HOMEWORK_LIMIT = 800
BROADCAST_LIMIT = 1800
BROADCAST_TARGETS = {"all": ("Обе сети", "Telegram и ВКонтакте"), "telegram": ("Telegram", "Telegram"), "vk": ("ВК", "ВКонтакте")}
BACK_TO_ADMIN = "↪️ В админ-панель"
SECTION_DIVIDER = "────────────"
SHOW_ALL_TEACHERS = "👀 Показать всех"
ADD_LABEL = "➕ Добавить"
REMOVE_LABEL = "➖ Удалить"


def chunks(text, limit=1800):
    while len(text) > limit:
        split = max(text.rfind("\n", 0, limit), 0) or limit
        yield text.slice(0, split) if isinstance(text, FormattedText) else slice_schedule_text(text, 0, split)
        resume = len(text) - len(text[split:].lstrip("\n"))
        text = (text.slice(resume, len(text)) if isinstance(text, FormattedText)
                else slice_schedule_text(text, resume, len(text)))
    if text:
        yield text


def pack_blocks(blocks, limit=1800, *, divider="", compact_before=""):
    messages, current = [], ""
    for block in blocks:
        for index, part in enumerate(chunks(block, limit)):
            separator = f"\n\n{divider}\n\n" if divider and index == 0 else "\n\n"
            if compact_before and part.startswith(compact_before + "\n"):
                separator = "\n"
            if current and len(current) + len(separator) + len(part) > limit:
                messages.append(current)
                current = ""
            current = join_schedule_text((current, part), separator) if current else part
    if current:
        messages.append(current)
    return messages

def with_choices(text, notes):
    return join_schedule_text((text, *notes)) if notes else text


def button(title, action="noop"):
    return {"text": title, "callback_data": action}


def date_button(action):
    return button("🗓 Выбрать дату", action)


def schedule_menu_buttons(today, tomorrow, calendar=None):
    rows = [[button("📅 Сегодня", today), button("📆 Завтра", tomorrow)]]
    if calendar is not None:
        rows.append([date_button(calendar)])
    return rows


def markup(rows):
    return {"inline_keyboard": rows}


def menu_markup():
    return markup([[button("🏠 Главное меню", "pushhome")]])


def back():
    return [button("🏠 Главное меню", "home")]


def page(text, rows=(), *, menu=True):
    return [(text, markup([*rows, back()] if menu else list(rows)))]


def homework_buttons(add, remove):
    return [button(ADD_LABEL, add), button(REMOVE_LABEL, remove)]


def direction_menu_text(label, details=""):
    return join_schedule_text(filter(None, (section_heading(label), details)), "\n")


def subgroup_buttons(prefix):
    return [button(f"{number}-я подгруппа", f"{prefix}:{number}") for number in (1, 2)]


def calendar_buttons(month, month_action, day_action):
    month = month.replace(day=1)
    previous = (month - timedelta(days=1)).replace(day=1)
    following = (month + timedelta(days=32)).replace(day=1)
    nav = [
        button("‹", month_action(previous)) if previous.year >= 1900 else button("·"),
        button(f"{MONTHS[month.month - 1]} {month.year}"),
        button("›", month_action(following)) if following.year <= 2100 else button("·"),
    ]
    rows = [nav, [button(name) for name in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")]]
    for week in Calendar().monthdatescalendar(month.year, month.month):
        rows.append([
            button(str(day.day), day_action(day)) if day.month == month.month else button("·")
            for day in week
        ])
    return rows


def calendar_view(month, cohort=None, homework=False, editor_back="home", *, text_entry=True):
    prefix = "h" if homework else "e" if cohort else ""
    suffix = f":{cohort.id}" if cohort else ""
    rows = calendar_buttons(month, lambda day: f"{prefix}cal:{day:%Y-%m}{suffix}",
                            lambda day: f"{prefix}date:{day.isoformat()}{suffix}")
    if homework:
        title = direction_menu_text("📚 Добавить ДЗ", "Выбери дату пары.")
        rows.append([button("↪️ Назад", f"hw:{cohort.id}:0")])
    elif cohort:
        title = direction_menu_text("✏️ Выбери дату для правки",
                                    f"{cohort.name} · {cohort.course} курс\nПрофиль: {profile_label(cohort)}")
        if editor_back != "home":
            rows.append([button("↪️ Назад", editor_back)])
    else:
        title = direction_menu_text("🗓 Выбор даты", "Выбери дату или введи её текстом. Например, 17.12.2026."
                                    if text_entry else "Выбери дату в календаре.")
    return page(title, rows)


def parse_date(value):
    formats = (("%d.%m.%Y", r"\d{1,2}\.\d{1,2}\.\d{4}"), ("%Y-%m-%d", r"\d{4}-\d{2}-\d{2}"))
    for fmt, pattern in formats:
        if re.fullmatch(pattern, value):
            try:
                result = datetime.strptime(value, fmt).date()
            except ValueError:
                break
            if 1900 <= result.year <= 2100:
                return result
    raise ValueError("Неверная дата")


def page_number(value):
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value) else 0


def navigation(index, has_more, destination):
    row = []
    if index:
        row.append(button(PREVIOUS_PAGE, destination(index - 1)))
    if has_more:
        row.append(button(NEXT_PAGE, destination(index + 1)))
    return [row] if row else []


SHORT_MONTHS = ("янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
VK_DATE_HINT = "Введи дату текстом. Например, 17.12 или 17.12.2026."


def short_day(day):
    return f"{day.day} {SHORT_MONTHS[day.month - 1]}"


def adjacent_buttons(previous, following, action):
    row = []
    if previous:
        row.append(button(f"← {short_day(previous)}", action(previous)))
    if following:
        row.append(button(f"{short_day(following)} →", action(following)))
    return [row] if row else []


def assessment_pages(heading, scope, entries, rows=(), *, source=None, menu=True, empty, today=None, now=None):
    now = now or datetime.now(MOSCOW)
    today = today or now.astimezone(MOSCOW).date()
    blocks = [direction_menu_text(heading, f"{SCHEDULE_DIVIDER}\n{scope}")]
    previous = None
    past_section = False
    for day, title, details, groups in sorted(
        entries, key=lambda entry: (entry[0] < today, entry[0], not entry[2].when, entry[2].when, entry[1])
    ):
        if day < today and not past_section:
            blocks.append("Прошедшие:")
            past_section = True
        mark = "✅ " if assessment_completed(day, title, details, now) else ""
        item = f"{mark}{title}\n{details}"
        if groups:
            item += f"\n👥 {groups}"
        if day != previous:
            blocks.append(f"📅 {day:%d.%m.%Y}\n{item}")
            previous = day
        else:
            blocks[-1] += f"\n\n{item}"
    if not entries:
        blocks.append(empty)
    if source:
        blocks[-1] += f"\n{SCHEDULE_DIVIDER}\n{updated_label(source)}"
    messages = pack_blocks(blocks)
    return [(message, None) for message in messages[:-1]] + page(messages[-1], rows, menu=menu)


def homework_heading(day, lesson):
    return "\n".join(filter(None, [
        f"📅 {date.fromisoformat(day):%d.%m.%Y} · {lesson_time(lesson)}",
        lesson.title, lesson_details(lesson),
    ]))


def profile_label(group):
    return re.sub(r"\bАЗРФ\b", "Арктической зоны РФ", group_profile(group))


def profile_key(group):
    label = group_profile(group) if group.direction == "Геология" else re.sub(
        r"\bАЗРФ\b", "Арктической зоны РФ", group.profile)
    return short_id(label)


def profile_groups(direction, profile_id):
    groups = [group for group in GROUPS.values() if group.direction == direction]
    label = next((profile_label(group) for group in groups
                  if profile_id in (short_id(group.profile), profile_key(group))), None)
    return groups if direction == "Геология" and label else [group for group in groups if profile_label(group) == label]


class Bot:
    def __init__(self, mau, database, platform="telegram", *, teacher_index=None):
        self.platform = platform
        self.mau = mau
        self.teachers = TeacherSchedule(mau, teacher_index)
        self.teacher_assignments = TeacherHomework(self)
        self.teacher_search = {}
        self.db = database
        self.edit_guard = EditGuard(database, platform)
        self.prompts = Dialogs(database, platform, "prompt", 20 * 60)
        self.broadcast_drafts = Dialogs(database, platform, "broadcast", 10 * 60)
        self.role_drafts = Dialogs(database, platform, "role_grant", 10 * 60)
        self.notifications = Notifications(database)
        self.edits = Edits(database, self.notifications)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS subgroups (chat INTEGER PRIMARY KEY, subgroup INTEGER);
            CREATE TABLE IF NOT EXISTS profiles (chat INTEGER PRIMARY KEY, cohort TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cohort_subgroups (
                chat INTEGER NOT NULL, cohort TEXT NOT NULL, subgroup INTEGER NOT NULL,
                PRIMARY KEY (chat, cohort)
            );
        """)
        self.students = StudentData(database, self.notifications, platform)
        self.students.teacher_label = lambda key: self.teachers.catalog().get(key, (key,))[0]
        self.accepted = None
        self.analytics_failure = None
        self.analytics = AnalyticsMenu(self)
        self.request_limits = OrderedDict()

    def allow_request(self, chat, now):
        window = int(now.timestamp()) // 10
        last, count = self.request_limits.pop(chat, (window, 0))
        count = count + 1 if last == window else 1
        self.request_limits[chat] = (window, count)
        if len(self.request_limits) > 4096:
            self.request_limits.popitem(last=False)
        return count <= 20

    def section_page(self, text, rows, index, total, destination, controls, *, menu=True):
        nav = navigation(index, index + 1 < total, destination)
        if total > 1:
            text = join_schedule_text((text, f"Страница {index + 1} из {total}"))
        replies = page(text, clarify_back_buttons([*rows, *nav, *controls]), menu=menu)
        if self.platform == "vk":
            replies[0][1]["vk_section_page"] = True
        return replies

    def button_list(self, text, items, index, destination, controls, *, telegram_size, group_picker=False):
        if self.platform == "vk":
            pages = vk_item_pages(items, controls)
        else:
            pages = [[[item] for item in items[start:start + telegram_size]]
                     for start in range(0, len(items), telegram_size)] or [[]]
        index = min(index, len(pages) - 1)
        if group_picker and self.platform == "vk":
            text = with_choices(text, label_vk_pairs(pages[index], GROUPS))
        return self.section_page(text, pages[index], index, len(pages), destination, controls, menu=False)

    def reject(self, message, *args, **kwargs):
        self.accepted = False
        return page(message, *args, **kwargs)

    def homework_group(self, kind, value, chat, admin):
        first, _, rest = value.partition(":")
        group_id = rest.split(":", 1)[0] if kind in ("hcal", "hdate", "hwrite") else first
        group = GROUPS.get(group_id)
        if not group or not self.students.homework_enabled():
            return None
        if admin:
            return group
        if (kind == "hw" and self.profile(chat) == group) or self.students.is_steward_for(chat, group.id):
            return group
        return None

    def entered_date(self, text, now):
        if self.platform == "vk" and re.fullmatch(r"\d{1,2}\.\d{1,2}", text):
            text = f"{text}.{now.year}"
        return parse_date(text)

    def profile(self, chat):
        row = self.db.execute("SELECT cohort FROM profiles WHERE chat=?", (chat,)).fetchone()
        return GROUPS.get(row[0]) if row else None

    def can_edit(self, chat, admin):
        cohort = self.profile(chat)
        return admin or (cohort is not None and self.students.is_steward_for(chat, cohort.id))

    def is_admin(self, user, chat):
        ident = chat.get("id")
        if chat.get("type") != "private" or type(ident) is not int or ident != user.get("id"):
            return False
        return ident == primary_owner(self.db, self.platform) or self.students.has_role(ident, "a")

    def bind_telegram_owner(self, user, chat):
        if self.platform != "telegram":
            return self.reject("Команда доступна только в Telegram.")
        if (chat.get("type") == "private" and user.get("id") == chat.get("id")
                and user.get("id") is not None and user["id"] == primary_owner(self.db, "telegram")):
            return page("Владелец уже привязан к этому Telegram-аккаунту.")
        return self.reject("Доступ владельца настраивается по числовому ID в конфигурации бота.")

    def set_subgroup(self, chat, cohort, subgroup):
        self.db.execute("INSERT OR REPLACE INTO cohort_subgroups VALUES (?, ?, ?)",
                        (chat, cohort.code, subgroup))

    def subgroup(self, chat, cohort):
        row = self.db.execute("SELECT subgroup FROM cohort_subgroups WHERE chat=? AND cohort=?",
                              (chat, cohort.code)).fetchone()
        if not row and cohort == DEFAULT:
            row = self.db.execute("SELECT subgroup FROM subgroups WHERE chat=?", (chat,)).fetchone()
        return row[0] if row else 1

    def display(self, name):
        return direction_display(name, self.platform)

    def group_details(self, cohort, subgroup):
        return group_details(cohort, subgroup, platform=self.platform)

    def directions(self, *, can_go_back=False, index=0):
        rows = [[button(self.display(direction_label(name)), f"dir:{key}")]
                for key, name in sorted(DIRECTIONS.items(), key=lambda item: item[1])]
        title = direction_menu_text("🎓 Направления", "Выбери направление:\nДля работы сохраняются профиль и ID. Персональная статистика — до 90 дней. Подробнее: /privacy")
        if self.platform == "vk" and can_go_back:
            grid = compact_button_rows([row[0] for row in rows])
            # Reserve the last row for navigation and keep the teacher entry on page one.
            first = [*grid[:4], [button("👨‍🏫 Преподаватели", "tstart:m")],
                     [*back(), button(NEXT_PAGE, "change:1")]]
            second = [*grid[4:], [*back(), button(PREVIOUS_PAGE, "change")]]
            if len(grid) > 4 and fits_vk(first) and fits_vk(second):
                return self.home_menu(join_schedule_text((title, f"Страница {index + 1} из 2")),
                                      second if index else first)
        rows.append([button("👨‍🏫 Расписание для преподавателей", "tstart:m")])
        if can_go_back:
            rows.append([button("↪️ Назад", "home")])
        return [(title, markup(rows))]

    def student_assessments(self, cohort, subgroup):
        entries, _, _ = self.student_credit_data(cohort, subgroup)
        items = []
        if self.mau.has_exams(cohort):
            items.append(button("✍️ Сессия", "exams"))
        if entries:
            items.append(button("🎓 Зачёты", "credits"))
        return items

    def home_menu(self, text, rows):
        keyboard = markup(rows)
        if self.platform == "vk":
            # These rows already fit the inline keyboard and should be sent in this order.
            keyboard["vk_section_page"] = True
        return [(text, keyboard)]

    def home(self, chat, admin, today=None):
        teacher_id = self.students.teacher_role(chat)
        if teacher_id:
            teacher = self.teachers.catalog().get(teacher_id)
            if teacher:
                return self.teacher_home(chat, teacher_id, *teacher, today or datetime.now(MOSCOW).date(), admin)
            rows = [[button("↪️ К направлениям", "change")]]
            if admin:
                rows.insert(0, [button("⚙️ Админ-панель", "admin")])
            return page("Расписание преподавателя пока недоступно.", rows, menu=False)
        cohort = self.profile(chat)
        if not cohort:
            replies = self.directions()
            if admin:
                replies[0][1]["inline_keyboard"].insert(0, [button("⚙️ Админ-панель", "admin")])
            return replies
        subgroup = self.schedule_subgroup(chat, cohort)
        rows = schedule_menu_buttons("today", "tomorrow")
        rows.append([button("👨‍🏫 Преподаватели", "tstart:p"), date_button("calendar")])
        items = self.student_assessments(cohort, subgroup)
        items.append(button("🔁 Направления", "change"))
        if subgroup is not None:
            items.append(button("👥 Подгруппа", "subgroups"))
        wide = []
        if self.students.homework_enabled():
            wide.append(button("📚 Домашнее задание", f"hw:{cohort.id}:0"))
        if not admin and self.can_edit(chat, admin):
            wide.append(button("✅ Внести изменения", "editor"))
        rows.extend(menu_rows(items, wide=wide, admin=button("⚙️ Админ-панель", "admin") if admin else None))
        details = self.group_details(cohort, subgroup)
        return self.home_menu(direction_menu_text("🏠 Главное меню", details), rows)

    def direction_profiles(self, key):
        direction = DIRECTIONS.get(key)
        if not direction:
            return self.directions()
        groups = [group for group in GROUPS.values() if group.direction == direction]
        profiles = {profile_key(group): self.display(profile_label(group)) for group in groups}
        if len(profiles) == 1:
            return self.courses(f"{key}:{next(iter(profiles))}")
        rows = [[button(profile, f"pr:{key}:{profile_id}")]
                for profile_id, profile in sorted(profiles.items(), key=lambda item: item[1].casefold())]
        rows.append([button("↪️ К направлениям", "change")])
        return [(direction_menu_text(f"🎓 {self.display(groups[0].name)}", "Выбери профиль."), markup(rows))]

    def courses(self, value):
        key, _, rest = value.partition(":")
        profile_id, _, form = rest.partition(":")
        choices = profile_groups(DIRECTIONS.get(key), profile_id)
        if not choices:
            self.accepted = False
            return self.direction_profiles(key)
        forms = {group.form for group in choices}
        options = {"o": "Очная", "z": "Заочная"}
        has_profiles = len({profile_key(group) for group in GROUPS.values()
                            if group.direction == DIRECTIONS.get(key)}) > 1
        previous = button("↪️ К профилям", f"dir:{key}") if has_profiles else button("↪️ К направлениям", "change")
        profile = self.display(profile_label(choices[0]))
        title = f"🎓 {self.display(choices[0].name)}"
        if options.get(form) not in forms:
            if len(forms) > 1:
                rows = [[button(label, f"pr:{key}:{profile_id}:{code}") for code, label in options.items()]]
                rows.append([previous])
                return page(direction_menu_text(title, f"Профиль: {profile}\nВыбери форму обучения:"), rows, menu=False)
            form = next(code for code, label in options.items() if label in forms)
        courses = sorted({group.course for group in choices if group.form == options[form]})
        rows = [[button(f"{course} курс", f"course:{key}:{profile_id}:{course}:{form}")] for course in courses]
        rows.append([button("↪️ К форме обучения", f"pr:{key}:{profile_id}") if len(forms) > 1 else previous])
        return page(direction_menu_text(title, f"Профиль: {profile}\n{options[form]} форма\nВыбери курс:"), rows, menu=False)

    def course(self, value, chat, admin, now):
        key, _, rest = value.partition(":")
        profile_id, _, suffix = rest.partition(":")
        number, _, form_code = suffix.partition(":")
        groups = profile_groups(DIRECTIONS.get(key), profile_id)
        form = {"o": "Очная", "z": "Заочная"}.get(form_code)
        if form is None:
            form = "Очная" if any(group.form == "Очная" for group in groups) else "Заочная"
        choices = [group for group in groups if str(group.course) == number and group.form == form]
        if len(choices) == 1:
            return self.choose_group(choices[0], chat, admin, now)
        if not choices:
            self.accepted = False
            return self.direction_profiles(key)
        ordered = sorted(choices, key=lambda item: item.code)
        codes = [group.code for group in ordered]
        labels = [code[:18] + "…" + code[-19:] if self.platform == "vk" and len(code) > 40 else code
                  for code in codes]
        numbered = len(labels) != len(set(labels))
        rows = [[button(f"{index}. {label[:35]}" if numbered else label, f"pick:{group.id}")]
                for index, (group, label) in enumerate(zip(ordered, labels), 1)]
        rows.append([button("↪️ К курсам", f"pr:{key}:{profile_id}:{'o' if form == 'Очная' else 'z'}")])
        title = f"🎓 {self.display(choices[0].name)} · {number} курс"
        details = f"Профиль: {self.display(profile_label(choices[0]))}\nВыбери группу по учебному коду."
        if labels != codes:
            details += "\n" + "\n".join(f"{n}. {code}" for n, code in enumerate(codes, 1))
        return [(direction_menu_text(title, details), markup(rows))]

    def previous_group_step(self, cohort):
        direction_key = next(key for key, name in DIRECTIONS.items() if name == cohort.direction)
        profile_id = profile_key(cohort)
        form = "o" if cohort.form == "Очная" else "z"
        choices = profile_groups(cohort.direction, profile_id)
        if sum(group.course == cohort.course and group.form == cohort.form for group in choices) > 1:
            return button("↪️ К группам", f"course:{direction_key}:{profile_id}:{cohort.course}:{form}")
        return button("↪️ К курсам", f"pr:{direction_key}:{profile_id}:{form}")

    def choose_group(self, cohort, chat, admin, now):
        if cohort is None:
            return self.directions()
        if not self.mau.has_subgroups(cohort):
            return self.finish_selection(chat, cohort, admin, now)
        rows = [subgroup_buttons(f"enroll:{cohort.id}"),
                [self.previous_group_step(cohort)]]
        current = self.profile(chat)
        prompt = "Выбери подгруппу для просмотра:" if current and current != cohort else "Выбери свою подгруппу:"
        return [(direction_menu_text(f"👥 {self.display(cohort.name)} · {cohort.course} курс", prompt), markup(rows))]

    def finish_selection(self, chat, cohort, admin, now, subgroup=None):
        if self.students.teacher_role(chat):
            return self.home(chat, admin)
        current = self.profile(chat)
        if current and current != cohort:
            return self.preview_action(f"{cohort.id}:{subgroup or 0}:home", chat, admin, now)
        return self.register(chat, cohort, admin, now, subgroup)

    def preview_action(self, value, chat, admin, now):
        if prompt := self.date_prompt("preview", value, chat, now, admin):
            return prompt
        group_id, _, tail = value.partition(":")
        subgroup_text, _, action = tail.partition(":")
        kind, _, when = action.partition(":")
        cohort = GROUPS.get(group_id)
        current = self.profile(chat)
        if not cohort or not current or current == cohort or subgroup_text not in {"0", "1", "2"}:
            self.accepted = False
            return self.home(chat, admin)
        subgroup = (int(subgroup_text) or self.subgroup(chat, cohort)) if self.mau.has_subgroups(cohort) else None
        if kind == "accept":
            return self.register(chat, cohort, admin, now, subgroup)

        prefix = f"preview:{cohort.id}:{subgroup or 0}:"
        if kind == "confirm":
            summary = (f"Текущая группа:\n{self.group_details(current, self.schedule_subgroup(chat, current))}"
                       f"\n\nНовая группа:\n{self.group_details(cohort, subgroup)}")
            return page(f"Сменить учебную группу?\n\n{summary}", [
                [button("Сменить" if self.platform == "vk" else "✅ Сменить группу", prefix + "accept")],
                [button("Не менять" if self.platform == "vk" else "↪️ Остаться в просмотре", prefix + "home")],
            ], menu=False)
        if kind == "home":
            details = self.group_details(cohort, subgroup)
            rows = schedule_menu_buttons("today", "tomorrow", "calendar")
            assessments = self.student_assessments(cohort, subgroup)
            if self.platform == "telegram":
                rows[1:] = menu_rows([*assessments, date_button("calendar")])
            elif any(item["callback_data"] == "exams" for item in assessments):
                rows.append(assessments[::-1])
            else:
                rows[1][:0] = assessments
            replies = page(direction_menu_text("👀 Просмотр", details), rows)
        elif kind == "week" and when:
            try:
                day = parse_date(when)
            except ValueError:
                return self.reject("Не удалось прочитать дату. Открой расписание заново.")
            replies = self.schedule("week", chat, now, cohort, day, subgroup=subgroup)
        elif kind in {"today", "tomorrow", "week", "exams"}:
            replies = self.schedule(kind, chat, now, cohort, subgroup=subgroup)
        elif kind == "credits":
            replies = self.credits(cohort, chat, subgroup=subgroup, now=now)
        elif kind == "calendar":
            replies = calendar_view(now.date(), text_entry=False)
        elif kind in {"cal", "date"}:
            try:
                day = parse_date(f"{when}-01" if kind == "cal" else when)
            except ValueError:
                return self.reject("Не удалось прочитать дату. Выбери её в календаре.")
            replies = (calendar_view(day, text_entry=False) if kind == "cal"
                       else self.schedule(kind, chat, now, cohort, day, subgroup=subgroup))
        else:
            return self.home(chat, admin)

        text, keyboard = replies[-1]
        rows = []
        for row in keyboard["inline_keyboard"]:
            rows.append([
                button("🏠 Моё расписание", "home") if item["callback_data"] == "home"
                else item if item["callback_data"] == "noop"
                else button(item["text"], prefix + item["callback_data"])
                for item in row
            ])
        actions = [[button("✅ Перейти в эту группу", prefix + "confirm")]]
        if kind == "home":
            previous = (button("↪️ К подгруппам", f"pick:{cohort.id}") if subgroup
                        else self.previous_group_step(cohort))
            actions.append([previous])
        else:
            actions.append([button("↪️ К просмотру направления", prefix + "home")])
        rows[-1:-1] = actions
        return replies[:-1] + [(text, markup(rows))]

    def register(self, chat, cohort, admin, now, subgroup=None):
        if self.students.teacher_role(chat):
            return self.home(chat, admin)
        previous = self.profile(chat)
        previous_subgroup = self.subgroup(chat, cohort)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO profiles VALUES (?, ?)", (chat, cohort.id))
            if subgroup is not None:
                self.set_subgroup(chat, cohort, subgroup)
            if previous != cohort:
                details = f"{cohort.name} · {cohort.course} курс · {profile_label(cohort)}"
                if subgroup is not None:
                    details += f" · подгруппа {subgroup}"
                self.students.log(chat, now, "Сменил учебную группу" if previous else "Выбрал учебную группу", details)
            elif subgroup is not None and subgroup != previous_subgroup:
                self.students.log(chat, now, "Сменил подгруппу", f"{cohort.name} · подгруппа {subgroup}")
        self.prompts.pop(chat, None)
        return self.home(chat, admin)

    def day_schedule(self, day, tables, subgroup, cohort):
        schedule = classes_for(day, tables, subgroup, cohort)
        schedule.edits = self.edits.for_day(cohort, day, subgroup or 1)
        return schedule

    def schedule_subgroup(self, chat, cohort):
        if not self.mau.has_subgroups(cohort):
            return None
        return self.subgroup(chat, cohort)

    def student_credit_data(self, cohort, subgroup):
        entries = {}
        missing = False
        sources = []
        try:
            tables = self.mau.classes(cohort)
            sources.append(self.mau.class_source)
            entries = credit_entries(tables, subgroup, cohort)
        except ScheduleError:
            missing = True
        try:
            events, source = self.mau.session_credits(cohort)
            if events:
                sources.append(source)
            for day, _, title, details in events:
                entries[(day, title)] = details
        except ScheduleError:
            pass
        source = max(filter(None, sources), key=lambda stamp: stamp.isoformat(), default=None)
        return entries, source, missing

    @staticmethod
    def assessment_title(title):
        title = re.sub(r"^(?:экзамен|зач[её]т|консультация):\s*", "", title.casefold())
        title = re.sub(r"\s+(?:\(?(?:зач[её]т|экзамен|л|лек|лаб|пр|практ)\.?(?:\))?)$", "", title)
        return " ".join(title.replace("ё", "е").split())

    def assessment_details(self, cohort, subgroup, day, title, details):
        if details.cancelled:
            return details
        groups = (subgroup,) if subgroup else ((1, 2) if self.mau.has_subgroups(cohort) else (1,))
        states = {number: self.edits.for_day(cohort, day, number) for number in groups}
        if not any(edit.cancelled for edits in states.values() for edit in edits.values()):
            return details
        try:
            tables = self.mau.classes(cohort)
        except ScheduleError:
            return details
        key = self.assessment_title(title)
        window = interval(details.when)
        start = window[0] if window else minutes(details.when) if re.fullmatch(r"\d{1,2}:\d{2}", details.when) else None
        matches = [
            (number, lesson) for number in groups for lesson in classes_for(day, tables, number, cohort).lessons
            if self.assessment_title(lesson.title) == key
            and (start is None or details.regular_slot or lesson.start == start)
        ]
        if matches and all(states[number].get(lesson.key, LessonEdit()).cancelled for number, lesson in matches):
            return replace(details, cancelled=True)
        return details

    def credits(self, cohort, chat, *, subgroup=None, now=None):
        subgroup = subgroup or self.schedule_subgroup(chat, cohort)
        scope = f" · подгруппа {subgroup}" if subgroup else ""
        label = f"{self.display(cohort.name)} · {cohort.course} курс{scope}"
        entries, source, missing = self.student_credit_data(cohort, subgroup)
        hint = "Расписание этой группы пока недоступно." if missing else "В опубликованном расписании зачётов пока нет."
        return assessment_pages("🎓 Зачёты", label,
                                [(day, title, self.assessment_details(cohort, subgroup, day, title, details), "")
                                 for (day, title), details in entries.items()],
                                source=source, empty=hint, now=now)

    def schedule(self, action, chat, now, cohort, day=None, *, subgroup=None):
        try:
            if action == "exams":
                events = self.mau.exams(cohort)
                source = self.mau.exam_source
                selected = subgroup or self.schedule_subgroup(chat, cohort)
                return assessment_pages(
                    "✍️ Сессия", f"{self.display(cohort.name)} · {cohort.course} курс",
                    [(day, title, self.assessment_details(cohort, selected, day, title, details), "")
                     for day, _, title, details in events or ()],
                    source=source, empty="МАУ пока не опубликовал расписание сессии для этой группы.", now=now,
                )
            tables = self.mau.classes(cohort)
            source = self.mau.class_source
            subgroup = subgroup or self.schedule_subgroup(chat, cohort)
    
            today = now.date()
            if action == "week":
                reference = day or today
                monday = reference - timedelta(days=reference.weekday())
                dates = [monday + timedelta(days=offset) for offset in range(7)]
                days = [(day, self.day_schedule(day, tables, subgroup, cohort)) for day in dates]
                text, shortened = week_message(days, subgroup, source, self.display(cohort.name), cohort.course,
                                               limit=WeekText.LIMIT if self.platform == "telegram" else 1800)
                rows = []
                if shortened:
                    buttons = [button(short_day(d), f"date:{d}") for d in dates]
                    rows = [buttons[i:i+3] for i in range(0, len(buttons), 3)]
                return page(text, rows)
            day = day or today + timedelta(days=(action == "tomorrow"))
            schedule = self.day_schedule(day, tables, subgroup, cohort)
            previous, following = adjacent_class_days(day, tables, subgroup, cohort)
            upcoming = following if day == today and not schedule.lessons else None
            text = day_message(day, schedule, subgroup, source, cohort, upcoming=upcoming,
                               group_name=self.display(cohort.name), now=now)
            rows = adjacent_buttons(previous, following, lambda other: f"date:{other}")
            rows.append([button("📆 Неделя", f"week:{day}")])
            if cohort == self.profile(chat):
                rows[-1].append(button("🔔 Изменения", "changes"))
            return page(text, rows)
        except ScheduleError as exc:
            self.analytics_failure = "schedule"
            share = cohort.exams if action == "exams" else cohort.classes
            link = CLOUD + share if share else SITE
            if action == "exams":
                return assessment_pages("✍️ Сессия", f"{self.display(cohort.name)} · {cohort.course} курс", [],
                                        empty=f"{exc}\n{link}")
            return page(f"{exc}\n{link}")

    def date_prompt(self, kind, value, chat, now, admin):
        if self.platform != "vk":
            return None
        back_action = "home"
        if kind == "calendar" and self.profile(chat):
            target = "date:{day}"
        elif kind in ("ecal", "editor", "egroup"):
            cohort = self.profile(chat) if kind == "editor" else GROUPS.get(value.split(":")[-1])
            if not cohort or (not admin and (cohort != self.profile(chat) or not self.can_edit(chat, admin))):
                return None
            target = f"edate:{{day}}:{cohort.id}"
            back_action = "egroups:0" if admin else "home"
        elif kind == "hcal" and self.homework_group(kind, value, chat, admin):
            group_id = value.split(":")[1]
            target, back_action = f"hdate:{{day}}:{group_id}", f"hw:{group_id}:0"
        elif kind == "tcal":
            mode, _, rest = value.partition(":")
            teacher, _, _ = rest.partition(":")
            if mode not in ("m", "p", "e", "w") or teacher not in self.teachers.catalog():
                return None
            if mode in ("e", "w") and not (admin and mode == "e" or self.teacher_allowed(chat, teacher, mode == "w")):
                return None
            target = f"tday:{mode}:{teacher}:{{day}}"
            back_action = ("tlist:e:0" if admin and mode == "e" else
                           f"thw:{teacher}:0" if mode == "w" else self.teacher_exit(chat, teacher)[0]["callback_data"])
        elif kind == "preview" and value.split(":", 3)[2:3] in (["calendar"], ["cal"]):
            gid, _, selection = value.partition(":")
            subgroup = selection.split(":")[0]
            if gid not in GROUPS or subgroup not in ("0", "1", "2") or not self.profile(chat) or GROUPS[gid] == self.profile(chat):
                return None
            target = f"preview:{gid}:{subgroup}:date:{{day}}"
            self.prompts[chat] = (None, "date_text", f"{target}|preview:{gid}:{subgroup}:home")
            return page(direction_menu_text("🗓 Выбор даты", VK_DATE_HINT), [[button("↪️ К просмотру направления", f"preview:{gid}:{subgroup}:home")],
                                       [button("🏠 Моё расписание", "home")]], menu=False)
        elif kind == "cal" and self.profile(chat):
            target = "date:{day}"
        else:
            return None
        self.prompts[chat] = (None, "date_text", f"{target}|{back_action}")
        return page(direction_menu_text("🗓 Выбор даты", VK_DATE_HINT),
                    [[button("↪️ Назад", back_action)]], menu=False)

    def prompt_reply(self, chat, text, reply_to, admin, now, resolve_user=None, *, entities=()):
        pending = self.prompts.get(chat)
        if not pending or reply_to not in (None, pending[0]):
            return None
        _, kind, value = pending
        if kind in ("note", "tnote"):
            saved = self.edit_guard.prompts.get(chat)
            if not saved or self.edit_guard.resolve(kind, saved[0]) != value:
                self.prompts.pop(chat, None)
                return self.reject(STALE)
        if kind in ("an_search", "an_range"):
            return self.analytics.input(chat, kind, value, text, now)
        cohort = self.profile(chat)
        if kind == "date_text":
            target, _, back_action = value.partition("|")
            try:
                day = self.entered_date(text, now)
            except ValueError:
                return self.reject(VK_DATE_HINT,
                                   ([[button("↪️ К просмотру направления", back_action)], [button("🏠 Моё расписание", "home")]]
                                    if back_action.startswith("preview:") else
                                    [[button("↪️ Назад", back_action or "home")]]), menu=False)
            self.prompts.pop(chat, None)
            operation, _, data = target.format(day=day).partition(":")
            return self.action(operation, data, chat, now, admin)
        if kind == "thfix":
            if not text or len(text) > HOMEWORK_LIMIT:
                return self.reject(f"Введи текст от 1 до {HOMEWORK_LIMIT} символов.")
            self.prompts.pop(chat, None)
            return self.teacher_assignments.edit(value, chat, now, body=text)
        if kind in ("tquery", "tnote", "thwrite"):
            return self.teacher_reply(kind, value, text, chat, now, admin)
        if kind in ("broadcast", "radd") and not admin:
            self.prompts.pop(chat, None)
            return self.reject("Эта функция доступна администратору.")
        if kind == "broadcast":
            if not text or len(text) > BROADCAST_LIMIT:
                return self.reject(f"Введи сообщение от 1 до {BROADCAST_LIMIT} символов в ответ на запрос.")
            nonce = token_hex(6)
            self.broadcast_drafts[chat] = (nonce, text, "", entities)
            self.prompts.pop(chat, None)
            return page(with_heading("📣 ›› Выбери платформу для рассылки", text, entities), [
                [button(label, f"broadcast_scope:{nonce}:{key}") for key, (label, _) in self.broadcast_targets(chat).items()],
                [button("↪️ Отмена", f"broadcast_cancel:{nonce}")],
            ], menu=False)
        if kind == "radd":
            role, _, teacher = value.partition(":")
            if role == "t" and teacher not in self.teachers.catalog():
                self.prompts.pop(chat, None)
                return self.reject("Преподаватель отсутствует в загруженном расписании.")
            if role not in ROLE_TITLES:
                return self.reject("Открой управление правами заново.")
            username = text.removeprefix("@").casefold()
            if self.platform == "vk":
                recipient = resolve_user(text) if resolve_user else None
                if recipient is None:
                    return self.reject("Проверь ссылку или ID. Пользователь ВКонтакте должен сначала написать боту.")
                username = f"id{recipient - VK_BASE}"
            else:
                if not re.fullmatch(r"[a-z0-9_]{1,32}", username):
                    return self.reject("Введи один Telegram-юзернейм. Например, @student123.")
                recipient = resolve_user(username) if resolve_user else None
            if recipient is None:
                return self.reject("Аккаунт не подтверждён. Попроси пользователя написать боту и повтори ввод.")
            cohort_id = teacher if role == "s" else None
            if role == "s" and cohort_id not in GROUPS:
                self.prompts.pop(chat, None)
                return self.reject("Сначала выбери учебную группу для старосты.", [[button("Выбрать группу", "rgroups:0")]])
            self.prompts.pop(chat, None)
            nonce = token_hex(6)
            self.role_drafts[chat] = (nonce, role, username, recipient, teacher if role == "t" else None, cohort_id)
            public_id = recipient - VK_BASE if self.platform == "vk" else recipient
            lines = [ROLE_TITLES[role], self.students.account(recipient, username), f"ID: {public_id}"]
            if cohort_id:
                lines.append(f"Группа: {GROUPS[cohort_id].code}")
            if role == "t":
                lines.append(f"Преподаватель: {self.teachers.catalog()[teacher][0]}")
            return page(join_schedule_text(lines, "\n"), [
                [button("✅ Подтвердить назначение", f"rconfirm:{nonce}")],
                [button("↪️ Отмена", f"roles:{role}:0")],
            ], menu=False)
        if kind == "note" and admin:
            cohort = self.editor_cohort(value, cohort, admin)
        if kind == "note" and not self.can_edit(chat, admin):
            self.prompts.pop(chat, None)
            return self.reject("Редактирование расписания доступно администратору и старостам.")
        if kind == "hwrite" and not self.students.homework_enabled():
            self.prompts.pop(chat, None)
            return self.reject("Домашнее задание сейчас отключено.")
        if kind == "hwrite":
            cohort = self.homework_group(kind, value, chat, admin)
        if kind == "hwrite" and cohort is None:
            self.prompts.pop(chat, None)
            return self.reject("У тебя нет доступа к этому действию с домашним заданием.")
        limit = NOTE_LIMIT if kind == "note" else HOMEWORK_LIMIT
        if not text or len(text) > limit:
            return self.reject(f"Введи текст от 1 до {limit} символов в ответ на запрос.")
        try:
            selection = self.lesson_selection(value, cohort)
            if selection is None:
                self.prompts.pop(chat, None)
                return self.reject("Пара изменилась. Выбери её заново.")
            day, target = selection
            if kind == "note":
                self.edits.save(cohort, day, target, note=text, on_change=lambda: self.log_lesson(
                    chat, now, "Сохранена заметка", cohort, day, target))
            elif not self.students.add_homework(cohort, day, target, text, chat, now, admin=admin):
                return self.reject("Изменять ДЗ может староста группы или администратор.")
        except ScheduleError as exc:
            return page(str(exc))
        self.prompts.pop(chat, None)
        if kind == "note":
            return self.edit_lesson(cohort, day, target)
        return self.homework_list(cohort, 0, editable=True, admin=admin, today=now.date(),
                                  subgroup=None if admin else self.schedule_subgroup(chat, cohort), status="✅ ДЗ добавлено")

    def cancel_input(self, chat, now, admin):
        self.role_drafts.pop(chat, None)
        pending = self.prompts.pop(chat, None)
        if not pending:
            return self.home(chat, admin, now.date())
        _, kind, value = pending
        if kind == "radd":
            role = value.partition(":")[0]
            destination = ("tlist", "g:0") if role == "t" else ("roles", f"{role}:0")
        elif kind == "note":
            destination = "lesson", value
        elif kind == "hwrite":
            destination = "hdate", value.rsplit(":", 1)[0]
        elif kind in ("tnote", "thwrite"):
            mode = "e" if kind == "tnote" else "w"
            destination = "tlesson", f"{mode}:{value}"
        elif kind == "thfix":
            destination = "thcard", value.rsplit(":", 1)[0]
        elif kind == "tquery":
            destination = "tlist", f"{value}:0"
        elif kind == "broadcast":
            self.broadcast_drafts.pop(chat, None)
            destination = "admin", ""
        else:
            destination = "home", ""
        return self.action(*destination, chat, now, admin)

    def answer(self, text, chat, now, admin=False, reply_to=None, resolve_user=None, *, entities=()):
        text = text.strip()
        if text == "/privacy":
            return page("Бот хранит ID и имя аккаунта, учебную группу, настройки, права и правки. "
                        "Администраторам доступны журнал и списки обеих платформ. "
                        "Персональная статистика хранится до 90 дней. Для проверки и удаления данных "
                        "обратись к администратору сервиса.")
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0]
        if command in ("/cancel", "Отмена"):
            self.broadcast_drafts.pop(chat, None)
            return self.cancel_input(chat, now, admin)
        navigating = (command.startswith("/") and (command in COMMANDS or command in ("/start", "/menu"))
                      or text in ("Меню", "Начать", "начать"))
        if navigating:
            self.prompts.pop(chat, None)
            self.broadcast_drafts.pop(chat, None)
        else:
            reply = self.prompt_reply(chat, text, reply_to, admin, now, resolve_user, entities=entities)
            if reply:
                return reply
        cohort = self.profile(chat)
        if not cohort and command in ("/today", "/tomorrow", "/week", "/exams", "/group", "/date"):
            return self.reject("Сначала выбери учебную группу.")
        if cohort and ((command == "/date" and argument.strip()) or re.fullmatch(r"[\d.-]+", text)):
            try:
                day = self.entered_date(argument.strip() if command == "/date" else text, now)
            except ValueError:
                return self.reject(VK_DATE_HINT if self.platform == "vk" else
                                   "Введи дату в формате ДД.ММ.ГГГГ. Например, 17.12.2026.")
            return self.schedule("date", chat, now, cohort, day)
        if text in ("1-я подгруппа", "2-я подгруппа") and cohort:
            return self.action("sub", text[0], chat, now, admin)
        action = COMMANDS.get(text) or COMMANDS.get(command)
        if chat in self.prompts and not action and command != "/start":
            return self.reject("Пришли текст отдельным сообщением или ответь на запрос бота.")
        if action is None and command not in ("/start", "Начать", "начать", "/menu", "Меню"):
            replies = self.action("home", "", chat, now, admin)
            self.accepted = False
            return replies
        return self.action(action or "home", "", chat, now, admin)

    def action(self, kind, value, chat, now, admin):
        if kind in ADMIN_ACTIONS and not admin:
            return self.reject("Эта функция доступна администратору.")
        if kind in EDIT_ACTIONS and not self.can_edit(chat, admin):
            return self.reject("Редактирование расписания доступно администратору и старостам.")
        cohort = self.profile(chat)
        if kind in ("home", "pushhome"):
            self.role_drafts.pop(chat, None)
            self.prompts.pop(chat, None)
            self.broadcast_drafts.pop(chat, None)
            return self.home(chat, admin, now.date())
        if kind == "change":
            self.prompts.pop(chat, None)
            return self.directions(can_go_back=cohort is not None, index=int(value == "1"))
        if kind == "dir":
            return self.direction_profiles(value)
        if kind == "pr":
            return self.courses(value)
        if kind == "course":
            return self.course(value, chat, admin, now)
        if kind == "pick":
            return self.choose_group(GROUPS.get(value), chat, admin, now)
        if kind == "preview":
            return self.preview_action(value, chat, admin, now)
        if kind == "enroll":
            group_id, _, subgroup = value.partition(":")
            selected = GROUPS.get(group_id)
            if selected is None or subgroup not in ("1", "2") or not self.mau.has_subgroups(selected):
                self.accepted = False
                return self.choose_group(selected, chat, admin, now)
            return self.finish_selection(chat, selected, admin, now, int(subgroup))
        if kind in ADMIN_ACTIONS:
            self.prompts.pop(chat, None)
            return self.admin_action(kind, value, chat, now)
        if kind in TEACHER_ACTIONS:
            self.prompts.pop(chat, None)
            return self.teacher_action(kind, value, chat, now, admin)
        if kind in HOMEWORK_ACTIONS:
            self.prompts.pop(chat, None)
            group = self.homework_group(kind, value, chat, admin)
            if not group:
                return self.reject("У тебя нет доступа к этому действию с домашним заданием.")
            return self.date_prompt(kind, value, chat, now, admin) or self.homework_action(kind, value, group, chat, now, admin)
        if kind in EDIT_ACTIONS and kind != "editor":
            self.prompts.pop(chat, None)
            return self.date_prompt(kind, value, chat, now, admin) or self.edit_action(kind, value, cohort, chat, now, admin)
        if kind == "editor":
            self.prompts.pop(chat, None)
            if admin:
                return page(section_heading("✅ Внести изменения"), [
                    [button("🎓 Учебные группы", "egroups:0")],
                    [button("👨‍🏫 Преподаватели", "tlist:e:0")],
                    [button(BACK_TO_ADMIN, "admin")],
                ], menu=False)
            return self.date_prompt(kind, value, chat, now, admin) or calendar_view(now.date(), cohort)
        if cohort is None:
            return self.directions()
        if kind == "changes":
            if value in ("on", "off"):
                with self.db:
                    self.notifications.set_changes(chat, value == "on")
            enabled = self.notifications.changes_enabled(chat)
            status = "включены" if enabled else "выключены"
            action = button("🔕 Выключить", "changes:off") if enabled else button("🔔 Включить", "changes:on")
            return page(f"🔔 Изменения расписания · {status}\n\n"
                        "При проверке файлов МАУ бот сообщает об изменениях будущих пар твоей группы и подгруппы. "
                        "Настройка не влияет на заметки и ручные отмены.",
                        [[action], [button("📅 Сегодня", "today")]])
        if kind == "calendar":
            return self.date_prompt(kind, value, chat, now, admin) or calendar_view(now.date())
        if kind == "credits":
            return self.credits(cohort, chat, now=now)
        if kind == "subgroups":
            if not self.mau.has_subgroups(cohort):
                return self.reject("У этой группы нет подгрупп.")
            return page(direction_menu_text("👥 Подгруппа", f"Сейчас выбрана подгруппа {self.subgroup(chat, cohort)}."), [
                subgroup_buttons("sub")
            ])
        if kind == "sub" and value in ("1", "2"):
            if not self.mau.has_subgroups(cohort):
                return self.reject("У этой группы нет подгрупп.")
            previous = self.subgroup(chat, cohort)
            with self.db:
                self.set_subgroup(chat, cohort, int(value))
                if previous != int(value):
                    self.students.log(chat, now, "Сменил подгруппу",
                                      f"{cohort.name} · {cohort.course} курс · подгруппа {value}")
            return self.home(chat, admin)
        if kind in ("cal", "date"):
            if prompt := self.date_prompt(kind, value, chat, now, admin):
                return prompt
            try:
                day = parse_date(f"{value}-01" if kind == "cal" else value)
            except ValueError:
                return self.reject("Не удалось прочитать дату. Выбери её в календаре.")
            return calendar_view(day) if kind == "cal" else self.schedule(kind, chat, now, cohort, day)
        if kind in ("today", "tomorrow", "week", "exams"):
            try:
                day = parse_date(value) if kind == "week" and value else None
            except ValueError:
                return self.reject("Не удалось прочитать дату. Открой расписание заново.")
            return self.schedule(kind, chat, now, cohort, day)
        return self.home(chat, admin)

    def target(self, cohort, day, code):
        targets = lesson_targets(day, self.mau.classes(cohort), cohort)
        return next((target for target in targets if target.code == code), None)

    def admin_group_picker(self, index, *, homework=False, steward=False):
        prefix = "hgroups" if homework else "egroups"
        pick = "hgroup" if homework else "egroup"
        if steward:
            prefix, pick = "rgroups", "rgroup"
        groups = sorted(GROUPS.values(), key=lambda group: (group.name, group.course, group.profile, group.form,
                                                            group.code))
        items = []
        for group in groups:
            if any(other != group and (other.direction, other.course, other.form) ==
                   (group.direction, group.course, group.form) for other in groups):
                label = f"{group.course} курс · {group.code}"
            else:
                label = f"{group.course} курс · {group.form.lower()} · {self.display(group.name)}"
            items.append(button(label, f"{pick}:{group.id}"))
        title = "📚 Домашнее задание" if homework else "✅ Внести изменения"
        if steward:
            title = "🎓 Назначение старосты"
        back_row = button("↪️ К правам старост", "roles:s:0") if steward else button(BACK_TO_ADMIN, "admin")
        return self.button_list(direction_menu_text(title, "Выбери учебную группу."), items, index,
                                lambda n: f"{prefix}:{n}", [[back_row]], telegram_size=8, group_picker=True)

    def broadcast_targets(self, chat):
        return BROADCAST_TARGETS if self.is_admin({"id": chat}, {"type": "private", "id": chat}) else {}

    def admin_action(self, kind, value, chat, now):
        if not self.is_admin({"id": chat}, {"type": "private", "id": chat}):
            return self.reject("Эта функция доступна администратору.")
        if kind in ANALYTICS_ACTIONS:
            if kind in ("an_date", "an_month"):
                return self.analytics.date_action(chat, kind, value, now)
            return self.analytics.action(chat, value if kind == "an" else "", now,
                                         reset=kind in ("analytics", "top"))
        status = ""
        if kind in ("hgroups", "hgroup"):
            if not self.students.homework_enabled():
                return self.reject("Домашнее задание сейчас отключено.")
            if kind == "hgroups":
                return self.admin_group_picker(page_number(value), homework=True)
            group = GROUPS.get(value)
            return self.homework_list(group, 0, editable=True, admin=True, today=now.date()) if group else self.admin_group_picker(0, homework=True)
        if kind == "egroups":
            return self.admin_group_picker(page_number(value))
        if kind == "egroup":
            selected = GROUPS.get(value)
            if selected:
                return self.date_prompt(kind, value, chat, now, True) or calendar_view(now.date(), selected, editor_back="egroups:0")
            return self.admin_group_picker(0)
        if kind in ROLE_ACTIONS:
            return self.role_action(kind, value, chat, now)
        if kind == "hw_toggle":
            enabled = self.students.toggle_homework(chat, now)
            status = ("Функционал домашнего задания подключен ✅" if enabled else
                      "Функционал домашнего задания отключён.")
        if kind in ("broadcast_scope", "broadcast_send", "broadcast_cancel"):
            nonce, _, scope = value.partition(":")
            draft = self.broadcast_drafts.get(chat)
            if not draft or len(draft) not in (3, 4) or draft[0] != nonce:
                return self.reject("Это подтверждение уже недоступно.", [[button(BACK_TO_ADMIN, "admin")]])
            entities = draft[3] if len(draft) == 4 else ()
            if kind == "broadcast_cancel":
                status = "Рассылка отменена."
            elif scope not in self.broadcast_targets(chat):
                return self.reject("Сначала выбери получателей.", [[button(BACK_TO_ADMIN, "admin")]])
            elif kind == "broadcast_scope":
                self.broadcast_drafts[chat] = (nonce, draft[1], scope, *draft[3:])
                audience = BROADCAST_TARGETS[scope][1]
                return page(with_heading("📣 ›› Подтверди рассылку", draft[1], entities, f"Получатели: {audience}"), [
                    [button("📣 Отправить", f"broadcast_send:{nonce}:{scope}"),
                     button("↪️ Отмена", f"broadcast_cancel:{nonce}")],
                ], menu=False)
            elif draft[2] != scope:
                return self.reject("Выбор получателей изменился. Используй последнее подтверждение.")
            else:
                with self.db:
                    count = self.notifications.broadcast(draft[1], scope, entities=entities)
                    self.students.log(chat, now, "Объявление",
                                      f"{BROADCAST_TARGETS[scope][1]} · получателей: {count}")
                status = f"📣 Сообщение поставлено в очередь. Получателей: {count}."
            self.broadcast_drafts.pop(chat, None)
            return page(status, [[button(BACK_TO_ADMIN, "admin")]])
        if kind == "stats":
            detailed = value == "details" or value.startswith("details:")
            total, teachers, directions, visitors = self.students.user_directory()
            counts = dict(self.db.execute("SELECT platform, COUNT(*) FROM bot_users GROUP BY platform"))
            totals = (f"Всего пользователей: {total}\n"
                      f"Пользователи из Telegram: {counts.get('telegram', 0)}\n"
                      f"Пользователи из ВКонтакте: {counts.get('vk', 0)}")
            blocks = []
            catalog = self.teachers.catalog() if teachers or any(key for _, key in visitors) else {}
            if visitors:
                users = [join_schedule_text((user, f" ({catalog[key][0]})"), "") if key in catalog else user
                         for user, key in visitors]
                blocks.append(join_schedule_text(("❓ Пользователи без направления:", join_schedule_text(users, ", ")), "\n"))
            if teachers:
                roster = []
                for key, user in teachers:
                    label, sources = catalog.get(key, ("Имя отсутствует в расписании", ()))
                    line = join_schedule_text((label, user), " — ")
                    if detailed:
                        subjects = self.teachers.subjects(key, sources)
                        if subjects:
                            line = join_schedule_text((line, "Предметы: " + "; ".join(subjects)), "\n")
                    roster.append(line)
                separator = "\n\n" if detailed else "\n"
                blocks.append(join_schedule_text(("👨‍🏫 Преподаватели:", join_schedule_text(sorted(roster), separator)), "\n"))
            if directions:
                blocks.append("🙍‍♂️ Студенты:")
                for number, (name, groups) in enumerate(sorted(directions.items())):
                    total_students = sum(map(len, groups.values()))
                    title = f"{self.display(name)} ({total_students})"
                    if detailed:
                        profiles = {}
                        for group, users in groups.items():
                            courses = profiles.setdefault(self.display(profile_label(group)), {})
                            courses.setdefault(group.course, []).extend(users)
                        lines = [title]
                        show_profiles = len(profiles) > 1
                        indent = "  " if show_profiles else ""
                        for profile, courses in sorted(profiles.items()):
                            if show_profiles:
                                lines.append(f"⠀Профиль: {profile}")
                            lines.extend(join_schedule_text((f"{indent}{course} курс ({len(users)})",
                                                            join_schedule_text(users, ", ")), " — ")
                                         for course, users in sorted(courses.items()))
                        divider = f"{SECTION_DIVIDER}\n" if number else ""
                        blocks.append(join_schedule_text((divider + lines[0], *lines[1:]), "\n"))
                    else:
                        users = sorted((user for roster in groups.values() for user in roster),
                                       key=lambda user: user.casefold())
                        blocks.append(join_schedule_text((title, join_schedule_text(users, ", ")), " — "))
            pages = pack_blocks(blocks, limit=1450, compact_before=SECTION_DIVIDER) or [""]
            index = min(page_number(value.partition(":")[2] if detailed else value), len(pages) - 1)
            prefix = "stats:details" if detailed else "stats"
            rows = []
            rows.append([button("➖ Свернуть", "stats") if detailed else button("➕ Подробнее", "stats:details")])
            rows.append([button(BACK_TO_ADMIN, "admin")])
            text = join_schedule_text(filter(None, (direction_menu_text("👥 Пользователи", totals), pages[index])))
            return self.section_page(text,
                                     [], index, len(pages), lambda n: f"{prefix}:{n}", rows)
        if kind == "log":
            anchor_text, _, index_text = value.partition(":")
            index = page_number(index_text)
            anchor = int(anchor_text) if re.fullmatch(r"[0-9]{1,18}", anchor_text) else None
            size = 5
            anchor, index, records, total = self.students.activity(index, anchor, size)
            lines = [section_heading("📋 Лог действий")]
            for stamp, user_id, username, action, details, platform, target in records[:size]:
                actor = self.students.account(user_id, username)
                tag = "TG" if platform == "telegram" else "VK"
                summary = details if len(details) <= 175 else details[:174] + "…"
                summary = summary.replace("Техническая физика ·", "Тех. Физика ·", 1) if (
                    self.platform == "vk" and summary.startswith("Техническая физика ·")) else summary
                if action in {"Выданы права", "Сняты права", "Отправил личное сообщение"}:
                    match = re.fullmatch(r"(.*)@([a-zA-Z0-9_]{1,32})", summary)
                    if match:
                        prefix, handle = match.groups()
                        if not target and platform == "vk" and re.fullmatch(r"id[1-9]\d{0,9}", handle):
                            uid = int(handle[2:])
                            if uid < 2_000_000_000:
                                target = VK_BASE + uid
                        recipient = (self.students.account(target, handle) if target else
                                     handle if self.platform == "vk" else "@" + handle)
                        summary = join_schedule_text((prefix, recipient), "")
                lines.append(join_schedule_text((f"{datetime.fromisoformat(stamp):%d.%m · %H:%M}  [{tag}] ",
                                                 actor, f"\n{action}", " · " if summary else "", summary), ""))
            if not records:
                lines.append("Записей пока нет.")
            return self.section_page(join_schedule_text(lines), [], index, total,
                                     lambda n: f"log:{anchor}:{n}", [[button(BACK_TO_ADMIN, "admin")]])
        switch = "ВКЛ ✅" if self.students.homework_enabled() else "ВЫКЛ ❌"
        replies = page(direction_menu_text("⚙️ Админ-панель"), [
            [button("✅ Внести изменения", "editor")],
            [button("⚠️ Лог действий", "log"), button("🆔 Пользователи", "stats")],
            [button("📣 Рассылка", "broadcast"), button("📊 Активность", "analytics")],
            *([[button("📚 Домашнее задание", "hgroups:0")]] if self.students.homework_enabled() else []),
            [button(f"ДЗ · {switch}", "hw_toggle")],
            [button("👤 Управление правами", "rights")],
        ])
        if status:
            replies.append((status, menu_markup()))
        return replies

    def role_action(self, kind, value, chat, now):
        if kind == "rconfirm":
            draft = self.role_drafts.get(chat)
            if not draft or draft[0] != value:
                return self.reject("Это подтверждение уже недоступно.")
            _, role, username, recipient, teacher, cohort = self.role_drafts.pop(chat)
            if role == "t" and teacher not in self.teachers.catalog():
                return self.reject("Преподаватель отсутствует в расписании.")
            added = self.students.grant_role(role, username, chat, now, recipient, teacher, cohort)
            status = "Права выданы." if added else "Назначение недоступно или уже существует."
            return self.role_list(role, 0, status=status)
        self.role_drafts.pop(chat, None)
        if kind == "rgroups" or (kind == "radd" and value == "s"):
            return self.admin_group_picker(page_number(value), steward=True)
        role, _, tail = value.partition(":")
        if kind == "rights" or role not in ROLE_TITLES:
            return self.home_menu(section_heading("🔐 Управление правами"), [
                [button("Администраторы", "roles:a:0"), button("Старосты", "roles:s:0")],
                [button("Преподаватели", "roles:t:0")],
                [button("↪️ К панели", "admin"), *back()],
            ])
        if kind == "radd" and role == "t":
            if tail:
                self.accepted = False
            self.teacher_search.pop((chat, "g"), None)
            return self.teacher_picker("g", chat)
        if kind == "rdelete":
            key, _, page_text = tail.partition(":")
            removed = False
            if re.fullmatch(r"-?[0-9]{1,18}", key):
                removed = self.students.revoke_role(role, int(key), chat, now)
            if not removed:
                self.accepted = False
            status = "Права сняты." if removed else "Права уже были сняты."
            return self.role_list(role, page_number(page_text), removing=True, status=status)
        return self.role_list(role, page_number(tail), removing=kind == "rremove")

    def role_list(self, role, index, *, removing=False, status=""):
        controls = [[button("↪️ Назад", f"roles:{role}:0" if removing else "rights")]]
        size = vk_item_capacity([*controls, back()]) if removing and self.platform == "vk" else 10
        index, total, records = self.students.role_page(role, index, size)
        teachers = self.teachers.catalog() if role == "t" and records else {}
        heading = ROLE_TITLES[role]
        prefix = "rremove" if removing else "roles"
        rows = []
        lines = []
        if removing:
            heading += " · выбери, у кого снять права"
        elif role == "a" and index == 0 and (primary := primary_owner(self.db, self.platform)):
            lines.append(join_schedule_text(("• ", self.students.account(primary), " · владелец"), ""))
        labels = [self.students.account(recipient, username) for _, username, recipient, _ in records[:size]]
        conflicts = ambiguous([str(label) for label in labels], 12)
        for n, (key, username, recipient, cohort_id) in enumerate(records[:size]):
            label = labels[n]
            details = ""
            if role == "t":
                teacher_id = self.students.role_teacher(key)
                details += f" · {teachers.get(teacher_id, ('Преподаватель вне расписания',))[0]}"
            if role == "s":
                cohort = GROUPS.get(cohort_id)
                if cohort and removing:
                    details += f" · {cohort.code}"
                elif cohort:
                    details += f" · {cohort.code} · {self.display(cohort.name)} · {cohort.course} курс · {cohort.form.lower()} · {self.display(profile_label(cohort))}"
                else:
                    details += " · группа не привязана"
            if recipient is None:
                details += " · требуется новое подтверждение администратора"
            if removing:
                caption = str(label) + details
                if conflicts[n] or len(caption) > 24 or role == "s":
                    number = index * size + n + 1
                    network = "ВК" if self.platform == "vk" else "Telegram"
                    account = recipient - VK_BASE if recipient is not None and recipient >= VK_BASE else recipient
                    identity = f"ID {account}" if account is not None else f"запись №{key}"
                    lines.append(join_schedule_text((f"{number}. ", label, f" · {network} · {identity}{details}"), ""))
                    caption = f"Снять №{number}" if self.platform == "telegram" else f"Снять права №{number}"
                rows.append([button(caption, f"rdelete:{role}:{key}:{index}")])
            else:
                lines.append(join_schedule_text(("• ", label, details), ""))
        if not records and not lines:
            lines.append("Нет пользователей с этим правом." if not removing else "Нет пользователей, у которых можно снять права.")
        if not removing:
            controls.insert(0, [button(ADD_LABEL, f"radd:{role}"), button(REMOVE_LABEL, f"rremove:{role}:0")])
        text = join_schedule_text(filter(None, (section_heading(heading), status, join_schedule_text(lines, "\n"))))
        return self.section_page(text, rows, index, total, lambda n: f"{prefix}:{role}:{n}", controls)

    def teacher_picker(self, mode, chat, index=0):
        query = self.teacher_search.get((chat, mode), "")
        catalog = self.teachers.catalog()
        matches = sorted(((key, label) for key, (label, _) in catalog.items()
                          if teacher_key(query) in teacher_key(label)), key=lambda item: item[1].casefold())
        title = ("👨‍🏫 Выбери преподавателя для выдачи прав" if mode == "g" else
                 "👨‍🏫 Выбери свою фамилию" if mode == "m" else "👨‍🏫 Преподаватели")
        if query:
            title += f"\nПоиск: {query}"
        if not matches:
            title += "\nПреподаватели не найдены." if catalog else "\nДанные преподавателей пока недоступны."
        search = [button("🔎 Ввести фамилию", f"tquery:{mode}")]
        controls = [search]
        if query:
            controls[0].append(button(SHOW_ALL_TEACHERS, f"tlist:{mode}:all"))
        if mode in ("g", "e"):
            controls.append([button("↪️ Назад", "roles:t:0" if mode == "g" else "editor")])
        else:
            controls.append(self.teacher_exit(chat))
        items = [button(label, f"tpick:{mode}:{key}") for key, label in matches]
        return self.button_list(direction_menu_text(*title.partition("\n")[::2]), items, index, lambda n: f"tlist:{mode}:{n}", controls, telegram_size=10)

    def teacher_exit(self, chat, teacher=None):
        own = self.students.teacher_role(chat)
        if own and own != teacher:
            return [button("↪️ К своему расписанию", "home")]
        if own or self.profile(chat):
            return back()
        return [button("↪️ К направлениям", "change")]

    def teacher_allowed(self, chat, teacher, homework=False):
        return self.students.teacher_role(chat) == teacher and (
            not homework or self.students.homework_enabled())

    def teacher_home(self, chat, teacher, label, sources, today, admin=False):
        rows = schedule_menu_buttons(f"tday:m:{teacher}:today", f"tday:m:{teacher}:tomorrow")
        items = [button("👨‍🏫 Другой преподаватель", "tlist:m:all"),
                 date_button(f"tcal:m:{teacher}:{today:%Y-%m}")]
        if any(self.teacher_session_data(teacher)):
            items.append(button("✍️ Сессия", f"texams:{teacher}"))
        if any(self.teacher_credit_data(teacher, sources)):
            items.append(button("🎓 Зачёты", f"tcredits:{teacher}"))
        wide = []
        if self.teacher_allowed(chat, teacher, homework=True):
            wide.append(button("📚 Домашнее задание", f"thw:{teacher}:0"))
        if not admin and self.teacher_allowed(chat, teacher):
            wide.append(button("✅ Внести изменения", f"tcal:e:{teacher}:{today:%Y-%m}"))
        rows.extend(menu_rows(items, wide=wide, admin=button("⚙️ Админ-панель", "admin") if admin else None))
        if self.students.teacher_role(chat) != teacher:
            rows.append(self.teacher_exit(chat, teacher))
        title = "👨‍🏫 Моё расписание" if self.students.teacher_role(chat) == teacher else "👨‍🏫 Расписание преподавателя"
        return self.home_menu(direction_menu_text(title, label), rows)

    def teaching_group(self, cohort, target=None):
        title = f"{self.display(cohort.name)} · {cohort.course} курс"
        if any(other.id != cohort.id and other.direction == cohort.direction and other.course == cohort.course
               for other in GROUPS.values()):
            title += f" · {self.display(profile_label(cohort))}"
        if target and target.show_subgroups and len(target.groups) == 1:
            title += f" · {target.groups[0]}-я подгруппа"
        return title

    def teacher_edit_states(self, members, day):
        return [(cohort, target, {
            group: self.edits.for_day(cohort, day, group).get(target.lesson.key, LessonEdit())
            for group in target.groups if target.show_subgroups or group == target.groups[0]
        }) for cohort, target in members]

    @staticmethod
    def teacher_common_note(states):
        edits = [edit for _, _, subgroups in states for edit in subgroups.values()]
        explicit = {edit.common_note for edit in edits}
        if len(explicit) == 1 and any(explicit):
            return explicit.pop(), False
        legacy = {edit.note for edit in edits}
        if (len(states) > 1 and explicit == {""} and len(legacy) == 1 and any(legacy)
                and not any(edit.individual_note for edit in edits)):
            return legacy.pop(), True
        return "", False

    def teacher_event_text(self, event, day):
        lesson = event.lesson
        slots = sorted({target.lesson.slot for _, target in event.members})
        slot_label = " / ".join(f"{slot}-я" for slot in slots)
        header = [schedule_bold(f"{lesson_time(lesson)} · {slot_label} пара"), lesson.title]
        if lesson.room:
            header.append(f"📍 {lesson.room}")
        states = self.teacher_edit_states(event.members, day)
        common, _ = self.teacher_common_note(states)
        compact = len(states) == 1
        blocks = [join_schedule_text(header, "\n")]
        if not compact:
            blocks.append(schedule_bold("👥 Учебные группы:"))
        for cohort, target, groups in states:
            cancelled = {number: edit.cancelled_by for number, edit in groups.items() if edit.cancelled}
            group_label = f"{self.display(cohort.name)} · {cohort.course} курс"
            if cohort.form != "Очная":
                group_label += f" · {cohort.form.lower()}"
            if len(target.groups) == 1 and target.show_subgroups:
                group_label += f" · подгруппа {target.groups[0]}"
            row = [schedule_bold(("👥 " if compact else "") + group_label)]
            profile = self.display(profile_label(cohort))
            if profile:
                row.append(f"Профиль: {profile}")
            actors = set(cancelled.values())
            if len(cancelled) == len(groups) and len(actors) == 1:
                row.append(cancellation_text(next(iter(actors))))
            else:
                row.extend(cancellation_text(actor, subgroup=number) for number, actor in cancelled.items())
            if compact:
                blocks[0] = join_schedule_text((blocks[0], *row), "\n")
            else:
                blocks.append(join_schedule_text(row, "\n"))
            notes = {}
            for number, edit in groups.items():
                for note in {edit.note: None, edit.common_note: None}:
                    if note and note != common:
                        notes.setdefault(note, []).append(number)
            for note, audience in notes.items():
                label = "Заметка" if len(audience) == len(groups) else f"Заметка · подгруппа {audience[0]}"
                blocks.append(schedule_note(note, label=join_schedule_text(("📝 ", schedule_bold(label + ":")), "")))
        if common:
            blocks.append(schedule_note(common, label=schedule_bold("📝 Заметка:")))
        return join_schedule_text(blocks)

    def teacher_day(self, mode, teacher, label, sources, day, chat, today=None):
        events = self.teachers.lessons(teacher, sources, day)
        header = direction_menu_text(f"👨‍🏫 {label}", f"📅 {date_label(day)}")
        if mode in ("e", "w"):
            labels = [self.teacher_lesson_label(event) for event in events]
            notes = teacher_choices(events, labels)
            rows = [[button(label,
                            f"tlesson:{mode}:{teacher}:{day}:{event.code}")] for event, label in zip(events, labels)]
            rows.append([button("↪️ Назад", f"tcal:{mode}:{teacher}:{day:%Y-%m}")])
            return page(join_schedule_text((header, "Выбери пару" if events else "На эту дату пар нет.", *notes)), rows, menu=False)
        before, after = self.teachers.neighbours(teacher, sources, day)
        action = lambda other: f"tday:{mode}:{teacher}:{other}"
        upcoming = after if day == today and not events else None
        rows = adjacent_buttons(before, after, action)
        options = [date_button(f"tcal:{mode}:{teacher}:{day:%Y-%m}")]
        if any(self.teacher_credit_data(teacher, sources)):
            options.insert(0, button("🎓 Зачёты", f"tcredits:{teacher}:{mode}:{day}"))
        if any(self.teacher_session_data(teacher)):
            options.append(button("✍️ Сессия", f"texams:{teacher}:{mode}:{day}"))
        rows.append(options)
        rows.append(self.teacher_exit(chat, teacher))
        blocks = [self.teacher_event_text(event, day) for event in events] or [
            (f"Сегодня пар нет. Ближайшие занятия — {date_label(upcoming)}."
             if upcoming else "На эту дату пар нет.")
        ]
        blocks[0] = join_schedule_text((header, SCHEDULE_DIVIDER, blocks[0]), "\n")
        cohorts = ({cohort for event in events for cohort, _ in event.members}
                   or {cohort for cohort, _, _ in sources})
        source = self.teachers.updated_at(cohorts)
        if source:
            blocks[-1] = join_schedule_text((blocks[-1], SCHEDULE_DIVIDER, updated_label(source)), "\n")
        texts = pack_blocks(blocks, divider=SECTION_DIVIDER)
        return [(text, None) for text in texts[:-1]] + page(texts[-1], rows, menu=False)

    def teacher_credit_data(self, teacher, sources):
        for cohort, tables, _ in sources:
            subgroups = (1, 2) if self.mau.has_subgroups(cohort) else (None,)
            for subgroup in subgroups:
                for (day, title), details in credit_entries(tables, subgroup, cohort).items():
                    if any(key == teacher for key, _ in teacher_names(details.teacher)):
                        yield cohort, day, title, details, subgroup, None
        for cohort in GROUPS.values():
            try:
                events, source = self.mau.session_credits(cohort)
            except ScheduleError:
                continue
            for day, _, title, details in events:
                if any(key == teacher for key, _ in teacher_names(details.teacher)):
                    yield cohort, day, title, details, None, source

    def teacher_session_data(self, teacher):
        for cohort in GROUPS.values():
            try:
                events = self.mau.exams(cohort)
            except ScheduleError:
                continue
            for day, _, title, details in events or ():
                if any(key == teacher for key, _ in teacher_names(details.teacher)):
                    yield cohort, day, title, details, None, self.mau.exam_source

    def teacher_credits(self, chat, teacher, now=None, *, session=False, origin=None):
        record = self.teachers.catalog().get(teacher)
        if not record:
            return self.reject("Преподаватель отсутствует в загруженном расписании.", [self.teacher_exit(chat)], menu=False)
        label, sources = record
        records = {}
        stamps = {self.teachers.updated_at(cohort for cohort, _, _ in sources)}
        assessments = self.teacher_session_data(teacher) if session else self.teacher_credit_data(teacher, sources)
        for cohort, day, title, details, subgroup, source in assessments:
            details = self.assessment_details(cohort, subgroup, day, title, details)
            records.setdefault((day, title, details), {}).setdefault(cohort, set()).add(subgroup)
            stamps.add(source)

        entries = []
        for (day, title, details), cohorts in records.items():
            names = []
            for cohort, groups in cohorts.items():
                name = self.teaching_group(cohort)
                if groups in ({1}, {2}):
                    name += f" · подгруппа {next(iter(groups))}"
                names.append(name)
            entries.append((day, title, details, "; ".join(dict.fromkeys(names))))
        leave = self.teacher_exit(chat, teacher)
        if leave[0]["callback_data"] == "home":
            leave = [button("🏠 Моё расписание", "home")]
        if origin:
            mode, day = origin
            destination = [button(f"↪️ К расписанию на {day:%d.%m}", f"tday:{mode}:{teacher}:{day}")]
            rows = [destination, leave]
        elif self.students.teacher_role(chat) == teacher:
            rows = [leave]
        else:
            rows = [[button("↪️ К расписанию преподавателя", f"thome:{teacher}")], leave]
        return assessment_pages("✍️ Сессия" if session else "🎓 Зачёты", f"👨‍🏫 {label}", entries, rows, menu=False,
                                source=max(filter(None, stamps), key=lambda stamp: stamp.isoformat(), default=None),
                                empty=("Сессия пока не опубликована." if session else "В опубликованном расписании зачётов пока нет."),
                                now=now)

    @staticmethod
    def teacher_lesson_label(event):
        if len(event.members) == 1:
            return event.members[0][1].label
        slots = {target.lesson.slot for _, target in event.members}
        prefix = f"{event.lesson.slot}-я пара" if len(slots) == 1 else lesson_time(event.lesson)
        return f"{prefix} · {event.lesson.title}"

    def teacher_lesson(self, mode, teacher, day, event, audience="all"):
        stamp = f"{teacher}:{day}:{event.code}"
        cohorts = list(dict(event.members))
        labels = [self.teaching_group(group) for group in cohorts]
        notes = group_choices(cohorts, labels) if mode == "w" or audience == "all" else []
        if mode == "w":
            rows = [[button(label, f"thwrite:{stamp}:{cohort.id}")]
                    for cohort, label in zip(cohorts, labels)]
            if len(cohorts) > 1:
                rows.insert(0, [button("Всему потоку", f"thwrite:{stamp}:all")])
            title = "Выбери, кому задать домашнее задание"
        else:
            members = tuple((cohort, target) for cohort, target in event.members
                            if audience in ("all", cohort.id))
            selected = self.teacher_edit_states(members, day)
            states = [edit for _, _, groups in selected for edit in groups.values()]
            scoped = f"{stamp}:{audience}"
            rows = []
            if any(not state.cancelled for state in states):
                rows.append([button("❌ Отменить пару", f"tmut:cancel:{scoped}")])
            if any(state.cancelled for state in states):
                rows.append([button("↩️ Восстановить пару", f"tmut:restore:{scoped}")])
            if audience == "all":
                common, _ = self.teacher_common_note(selected)
                rows.append([button("❗ Добавить заметку", f"tnote:{scoped}")])
                if common or any(state.common_note for state in states):
                    rows.append([button("Удалить заметку", f"tmut:clear:{scoped}")])
                for cohort, label in zip(cohorts, labels):
                    rows.append([button(label, f"tlesson:e:{stamp}:{cohort.id}")])
                title = "Изменения для всех групп этой пары"
            else:
                rows.append([button("❗ Добавить заметку", f"tnote:{scoped}")])
                common, _ = self.teacher_common_note(self.teacher_edit_states(event.members, day))
                if any(state.note and state.note != common for state in states):
                    rows.append([button("Удалить заметку", f"tmut:clear:{scoped}")])
                title = f"Изменения для группы · {self.teaching_group(members[0][0])}"
        if mode == "e":
            self.edit_guard.protect(rows, day, event.members)
        back = f"tlesson:e:{stamp}" if mode == "e" and audience != "all" else f"tday:{mode}:{teacher}:{day}"
        rows.append([button("↪️ Назад", back)])
        return page(join_schedule_text((section_heading(f"✏️ {title}"), self.teacher_event_text(event, day), *notes)), rows, menu=False)

    def teacher_homework(self, teacher, index, today, status="", *, removing=False):
        return self.teacher_assignments.list(teacher, index, today, status, removing=removing)

    def teacher_action(self, kind, value, chat, now, admin):
        if kind in ("tcredits", "texams"):
            teacher, _, source = value.partition(":")
            mode, _, day = source.partition(":")
            try:
                origin = (mode, parse_date(day)) if mode in ("m", "p") else None
            except ValueError:
                origin = None
            return self.teacher_credits(chat, teacher, now, session=kind == "texams", origin=origin)
        if kind in ("tstart", "tlist", "tquery", "tpick"):
            mode, _, tail = value.partition(":")
            if mode not in ("g", "m", "p", "e") or (mode in ("g", "e") and not admin):
                return self.reject("Нет доступа к этому действию.")
            if kind == "tpick":
                teacher = self.teachers.catalog().get(tail)
                if not teacher:
                    return self.teacher_picker(mode, chat)
                if mode == "e":
                    calendar = f"e:{tail}:{now:%Y-%m}"
                    return self.date_prompt("tcal", calendar, chat, now, admin) or self.teacher_action(
                        "tcal", calendar, chat, now, admin)
                if mode == "g":
                    return self.reject("Открой выдачу прав преподавателя заново.")
                self.students.record_teacher_view(chat, tail)
                if mode == "m":
                    if not self.students.teacher_role(chat):
                        self.students.select_teacher(chat, tail)
                    return self.teacher_home(chat, tail, *teacher, now.date(), admin)
                return self.teacher_day("p", tail, *teacher, now.date(), chat, now.date())
            if kind == "tstart" or tail == "all":
                self.teacher_search.pop((chat, mode), None)
            if kind == "tstart" and mode == "m":
                teacher_id = self.students.teacher_role(chat) or self.students.teacher_preference(chat)
                teacher = self.teachers.catalog().get(teacher_id) if teacher_id else None
                if teacher:
                    return self.teacher_home(chat, teacher_id, *teacher, now.date(), admin)
            return self.teacher_picker(mode, chat, page_number(tail))
        if kind in ("thw", "thremove", "thdel", "thcard"):
            return self.teacher_assignments.action(kind, value, chat, now)
        if kind == "thome":
            teacher = self.teachers.catalog().get(value)
            if not teacher:
                return self.teacher_picker("m", chat)
            self.students.record_teacher_view(chat, value)
            return self.teacher_home(chat, value, *teacher, now.date(), admin)
        mode, _, rest = value.partition(":")
        teacher_id, _, tail = rest.partition(":")
        when, _, target_key = tail.partition(":")
        code, _, audience = target_key.partition(":")
        audience = audience or "all"
        if kind == "tmut":
            if mode not in ("cancel", "restore", "clear") or not (admin or self.teacher_allowed(chat, teacher_id)):
                return self.reject("Можно вносить изменения только в свои пары.", menu=False)
        elif mode not in ("m", "p", "e", "w"):
            return self.reject("Открой расписание преподавателя заново.")
        if kind == "tlesson" and mode not in ("e", "w"):
            return page("Открой список пар заново.", menu=mode == "p")
        if mode in ("e", "w") and not (mode == "e" and admin or self.teacher_allowed(chat, teacher_id, homework=mode == "w")):
            return page("Эта функция недоступна для этого преподавателя.", menu=False)
        teacher = self.teachers.catalog().get(teacher_id)
        try:
            if kind == "tday" and mode in ("p", "m") and when in ("today", "tomorrow"):
                day = now.astimezone(MOSCOW).date() + timedelta(days=when == "tomorrow")
            else:
                day = parse_date(f"{when}-01" if kind == "tcal" else when)
        except ValueError:
            return self.reject("Не удалось прочитать дату.", menu=mode == "p")
        if not teacher:
            return self.reject("Преподаватель отсутствует в загруженном расписании.", menu=mode == "p")
        label, sources = teacher
        if kind == "tcal":
            if prompt := self.date_prompt(kind, value, chat, now, admin):
                return prompt
            rows = calendar_buttons(day, lambda other: f"tcal:{mode}:{teacher_id}:{other:%Y-%m}",
                                    lambda other: f"tday:{mode}:{teacher_id}:{other}")
            if mode in ("w", "e"):
                rows.append([button("↪️ Назад", f"thw:{teacher_id}:0" if mode == "w" else ("tlist:e:0" if admin else f"thome:{teacher_id}"))])
            else:
                rows.append(self.teacher_exit(chat, teacher_id))
            return page(direction_menu_text(f"🗓 {label}", "Выбери дату."), rows, menu=False)
        if kind == "tday":
            if mode in ("p", "m"):
                self.students.record_teacher_view(chat, teacher_id)
            return self.teacher_day(mode, teacher_id, label, sources, day, chat, now.astimezone(MOSCOW).date())
        event = next((item for item in self.teachers.lessons(teacher_id, sources, day) if item.code == code), None)
        if not event:
            return self.reject("Пара изменилась. Открой расписание заново.", menu=mode == "p")
        members = tuple((cohort, target) for cohort, target in event.members
                        if audience in ("all", cohort.id))
        if not members:
            return self.reject("Учебная группа больше не входит в эту пару.", menu=False)
        if kind == "tmut":
            legacy_common = None
            if mode == "clear":
                common, legacy = self.teacher_common_note(self.teacher_edit_states(event.members, day))
                legacy_common = (event.members, common) if legacy else None
                changes = {"common_note" if audience == "all" else "note": ""}
            else:
                changes = {"cancelled": mode == "cancel", "cancelled_by": "teacher"}
            action = {"clear": "Удалил заметку", "cancel": "Отменил пару", "restore": "Восстановил пару"}[mode]
            self.edits.save_batch(members, day, **changes, legacy_common=legacy_common,
                                  on_change=lambda: self.students.log(
                                      chat, now, action, f"{label} · {day:%d.%m.%Y} · {event.lesson.title}"))
            mode = "e"
        return self.teacher_lesson(mode, teacher_id, day, event, audience)

    def teacher_input(self, kind, value, chat, admin):
        if kind == "tquery":
            if value not in ("g", "m", "p", "e") or (value in ("g", "e") and not admin):
                return None
            return "🔎 Пришли фамилию преподавателя или её часть."
        selected = self.teacher_input_lesson(kind, value, chat, admin)
        if not selected:
            return None
        _, _, lesson, _ = selected
        audience = value.split(":")[3] if value.count(":") >= 3 else "all"
        if kind == "tnote":
            prompt = ("❗ Пришли заметку для всех групп." if audience == "all"
                      else "❗ Пришли заметку для выбранной группы.")
        else:
            prompt = "📚 Пришли текст домашнего задания."
        return f"{prompt}\n{lesson.lesson.title}"

    def teacher_input_lesson(self, kind, value, chat, admin=False) -> TeachingSelection | None:
        teacher_id, _, tail = value.partition(":")
        when, _, tail = tail.partition(":")
        code, _, audience = tail.partition(":")
        homework = kind == "thwrite"
        if not (admin and not homework or self.teacher_allowed(chat, teacher_id, homework=homework)):
            return None
        teacher = self.teachers.catalog().get(teacher_id)
        if not teacher:
            return None
        try:
            day = parse_date(when)
        except ValueError:
            return None
        event = next((item for item in self.teachers.lessons(teacher_id, teacher[1], day) if item.code == code), None)
        if not event:
            return None
        audience = audience or ("all" if not homework else "")
        members = tuple((cohort, target) for cohort, target in event.members
                        if audience in ("all", cohort.id))
        return TeachingSelection(teacher_id, day, event, members) if members else None

    def teacher_reply(self, kind, value, text, chat, now, admin):
        if kind == "tquery":
            if value in ("g", "e") and not admin:
                self.prompts.pop(chat, None)
                return self.reject("Эта функция доступна администратору.")
            if not teacher_key(text) or len(text) > 80:
                return self.reject("Введи фамилию длиной до 80 символов.")
            self.teacher_search[(chat, value)] = text
            self.prompts.pop(chat, None)
            return self.teacher_picker(value, chat)
        selected = self.teacher_input_lesson(kind, value, chat, admin)
        if not selected:
            self.prompts.pop(chat, None)
            return self.reject("Действие недоступно. Открой своё расписание заново.", menu=False)
        limit = NOTE_LIMIT if kind == "tnote" else HOMEWORK_LIMIT
        if not text or len(text) > limit:
            return self.reject(f"Введи текст от 1 до {limit} символов.")
        teacher, day, event, members = selected
        if kind == "tnote":
            audience = value.split(":")[3] if value.count(":") >= 3 else "all"
            common, legacy = self.teacher_common_note(self.teacher_edit_states(event.members, day))
            changes = {"common_note" if audience == "all" else "note": text}
            self.edits.save_batch(members, day, **changes, legacy_common=(event.members, common) if legacy else None,
                                  on_change=lambda: self.students.log(
                                      chat, now, "Преподаватель сохранил заметку", f"{day:%d.%m.%Y} · {event.lesson.title}"))
        self.prompts.pop(chat, None)
        if kind == "tnote":
            return self.teacher_lesson("e", teacher, day, event, audience)
        return self.teacher_assignments.add(selected, text, chat, now)

    def homework_action(self, kind, value, cohort, chat, now, admin=False):
        if kind in ("hcal", "hdate"):
            day_text, _, cohort_id = value.partition(":")
            if cohort_id != cohort.id:
                return self.reject("Учебная группа изменилась. Открой домашнее задание заново.")
            if kind == "hcal":
                try:
                    day = parse_date(f"{day_text}-01")
                except ValueError:
                    day = now.date()
                return calendar_view(day, cohort, homework=True)
            try:
                day = parse_date(day_text)
                targets = lesson_targets(day, self.mau.classes(cohort), cohort)
            except (ValueError, ScheduleError):
                return page("Не удалось загрузить пары на эту дату.", [[
                    button("↪️ Назад", f"hcal:{now:%Y-%m}:{cohort.id}")]])
            labels, notes = lesson_choices(targets)
            rows = [[button(label, f"hwrite:{day.isoformat()}:{cohort.id}:{target.code}")]
                    for target, label in zip(targets, labels)]
            rows.append([button("↪️ Назад", f"hcal:{day:%Y-%m}:{cohort.id}")])
            title = "Выбери пару" if targets else "На эту дату нет пар"
            return page(with_choices(section_heading(f"📚 {title} · {day:%d.%m.%Y}"), notes), rows)
        cohort_id, _, suffix = value.partition(":")
        if cohort_id != cohort.id:
            return self.reject("Учебная группа изменилась. Открой домашнее задание заново.")
        if kind == "hdelete":
            key, _, index = suffix.partition(":")
            removed = re.fullmatch(r"[0-9]{1,18}", key) and self.students.remove_homework(
                cohort, int(key), chat, now, admin=admin)
            status = "🗑 ДЗ удалено" if removed else "Задание уже было удалено."
            if not removed:
                self.accepted = False
            return self.homework_list(cohort, page_number(index), removing=True, editable=True, admin=admin,
                                      today=now.date(), status=status)
        return self.homework_list(cohort, page_number(suffix), removing=kind == "hremove", admin=admin,
                                  today=now.date(), subgroup=None if admin else self.schedule_subgroup(chat, cohort),
                                  editable=admin or self.students.is_steward_for(chat, cohort.id))

    def homework_list(self, cohort, index, *, removing=False, editable=False, admin=False, status="", today=None, subgroup=None):
        assignments = self.students.homework(cohort, today or datetime.now(MOSCOW).date(), None if removing else subgroup)
        prefix = "hremove" if removing else "hw"
        if removing:
            controls = [[button("↪️ Назад", f"hw:{cohort.id}:0")]]
            size = vk_item_capacity([*controls, back()]) if self.platform == "vk" else 6
            total = max(1, (len(assignments) + size - 1) // size)
            index = min(index, total - 1)
            rows = []
            lines = []
            for number, (key, day, _, lesson, body, audience, _) in enumerate(
                assignments[index * size:(index + 1) * size], index * size + 1
            ):
                snippet = " ".join(body.split())[:95]
                lines.append(f"{number}. {date.fromisoformat(day):%d.%m.%Y} · {lesson.title}\n{audience}\n→ {snippet}")
                rows.append([button(f"🗑 {number}. {snippet[:42]}", f"hdelete:{cohort.id}:{key}:{index}")])
            title = "🗑 Выбери ДЗ, которое нужно удалить"
            text = join_schedule_text(filter(None, [section_heading(title), status, *(lines or ["Заданий пока нет."])]))
            return self.section_page(text, rows, index, total, lambda n: f"{prefix}:{cohort.id}:{n}", controls)

        pages = [""]
        previous = None
        previous_section = None
        archive_page = None
        for _, day, code, lesson, body, audience, past in assignments:
            lesson_id = day, code
            section = "Прошедшие задания" if past else "Ближайшие задания"
            heading = f"{homework_heading(day, lesson)}\n{audience}"
            text = f"→ {body}"
            item = f"\n{text}" if lesson_id == previous else f"\n\n{heading}\n{text}"
            if section != previous_section or len(pages[-1]) + len(item) > 1480:
                if pages[-1]:
                    pages.append("")
                pages[-1] = f"{section}\n\n{heading}\n{text}"
                if past and archive_page is None:
                    archive_page = len(pages) - 1
            else:
                pages[-1] += item
            previous = lesson_id
            previous_section = section
        index = min(index, len(pages) - 1)
        rows = []
        if archive_page:
            if index < archive_page:
                rows.append([button("Прошедшие задания", f"hw:{cohort.id}:{archive_page}")])
            else:
                rows.append([button("Ближайшие задания", f"hw:{cohort.id}:0")])
        if editable:
            rows.append(homework_buttons(f"hcal::{cohort.id}", f"hremove:{cohort.id}:0"))
        if admin:
            rows.append([button("↪️ К группам", "hgroups:0")])
        title = direction_menu_text("📚 Домашнее задание", f"{self.display(cohort.name)} · {cohort.course} курс")
        text = join_schedule_text(filter(None, (title, status, pages[index] or "Заданий пока нет.")))
        return self.section_page(text, [], index, len(pages), lambda n: f"{prefix}:{cohort.id}:{n}", rows)

    def lesson_selection(self, value, cohort):
        day_text, _, rest = value.partition(":")
        cohort_id, _, code = rest.partition(":")
        if not cohort or cohort.id != cohort_id:
            return None
        try:
            day = parse_date(day_text)
        except ValueError:
            return None
        target = self.target(cohort, day, code)
        return (day, target) if target else None

    def log_lesson(self, chat, now, action, cohort, day, target):
        self.students.log(chat, now, action, f"{cohort.name} · {day:%d.%m.%Y} · {target.label}")

    @staticmethod
    def editor_cohort(value, cohort, admin):
        return GROUPS.get(value.split(":")[1]) if admin and ":" in value else cohort

    def edit_action(self, kind, value, cohort, chat, now, admin):
        cohort = self.editor_cohort(value, cohort, admin)
        day_text, _, rest = value.partition(":")
        cohort_id, _, code = rest.partition(":")
        if not cohort or cohort.id != cohort_id:
            return self.reject("Группа изменилась. Открой редактор заново.")
        try:
            day = parse_date(f"{day_text}-01" if kind == "ecal" else day_text)
        except ValueError:
            return self.reject("Не удалось прочитать дату. Открой редактор заново.")
        try:
            if kind == "ecal":
                return calendar_view(day, cohort, editor_back=("egroups:0" if not self.profile(chat) else "admin")
                                     if admin else "home")
            if kind == "edate":
                return self.edit_day(cohort, day)
            target = self.target(cohort, day, code)
            if target is None:
                return self.reject("Пара изменилась. Открой список пар заново.")
            if kind in ("cancel", "restore"):
                action = "Отменена пара" if kind == "cancel" else "Восстановлена пара"
                self.edits.save(cohort, day, target, cancelled=kind == "cancel",
                                cancelled_by="admin" if admin else "steward",
                                on_change=lambda: self.log_lesson(chat, now, action, cohort, day, target))
            elif kind == "clear":
                self.edits.save(cohort, day, target, note="", on_change=lambda: self.log_lesson(
                    chat, now, "Удалены заметки", cohort, day, target))
            return self.edit_lesson(cohort, day, target)
        except ScheduleError as exc:
            return page(str(exc))

    def edit_day(self, cohort, day):
        targets = lesson_targets(day, self.mau.classes(cohort), cohort)
        suffix = f"{day.isoformat()}:{cohort.id}"
        labels, notes = lesson_choices(targets)
        rows = [[button(label, f"lesson:{suffix}:{target.code}")] for target, label in zip(targets, labels)]
        rows.append([button("↪️ Назад", f"ecal:{day:%Y-%m}:{cohort.id}")])
        title = "Выбери пару" if targets else "На эту дату нет пар для изменения"
        lost = set()
        for subgroup in (1, 2):
            keys = {target.lesson.key for target in targets if subgroup in target.groups}
            for key, edit in self.edits.for_day(cohort, day, subgroup).items():
                if key not in keys and (edit.cancelled or edit.note or edit.common_note):
                    lost.add(key)
        if lost:
            title += f"\nПосле обновления не найдены пары с правками ({len(lost)}). Проверь дату и внеси их вручную."
        text = direction_menu_text(f"✏️ {title}", f"{self.display(cohort.name)} · {cohort.course} курс\n{date_label(day)}")
        return page(with_choices(text, notes), rows)

    def edit_lesson(self, cohort, day, target):
        edits = [self.edits.for_day(cohort, day, group).get(target.lesson.key) for group in target.groups]
        cancelled = all(edit and edit.cancelled for edit in edits)
        cancel_title, cancel_action = ("↩️ Восстановить пару", "restore") if cancelled else ("❌ Отменить пару", "cancel")
        suffix = f"{day.isoformat()}:{cohort.id}:{target.code}"
        rows = [
            [button(cancel_title, f"{cancel_action}:{suffix}")],
            [button("❗ Добавить заметку", f"note:{suffix}")],
        ]
        notes = list(dict.fromkeys(edit.note for edit in edits if edit and edit.note))
        if notes:
            rows.append([button("Удалить заметки", f"clear:{suffix}")])
        rows.append([button("↪️ Назад", f"edate:{day.isoformat()}:{cohort.id}")])
        self.edit_guard.protect(rows, day, ((cohort, target),))
        subject, separator, details = target.heading.partition("\n")
        heading = direction_menu_text(f"✏️ {self.display(cohort.name)} · {cohort.course} курс", f"{date_label(day)}\n{subject}")
        if cancelled:
            actors = {edit.cancelled_by for edit in edits}
            heading += "\n" + cancellation_text(actors.pop() if len(actors) == 1 else "")
        heading += separator + details
        common = list(dict.fromkeys(edit.common_note for edit in edits if edit and edit.common_note))
        blocks = [heading, *(schedule_note(note) for note in common)]
        blocks.extend(schedule_note(note) for note in notes if note not in common)
        if self.platform == "vk":
            note_actions = [row[0] for row in rows[1:-1]]
            navigation_row = [*rows[-1], *back()]
            return self.home_menu(join_schedule_text(blocks), [rows[0], note_actions, navigation_row])
        return page(join_schedule_text(blocks), rows)


def message_payload(text):
    if isinstance(text, FormattedText) and text.entities:
        return {"text": str(text), "entities": text.entities}
    return telegram_schedule_payload(text)


def send_replies(transport, chat, replies, message_id=None):
    for text, keyboard in replies:
        limit = WeekText.LIMIT if isinstance(text, WeekText) else 1800
        if message_id and len(text) <= limit:
            transport.call("editMessageText", chat_id=chat, message_id=message_id,
                     link_preview_options={"is_disabled": True}, reply_markup=keyboard or markup([]),
                     **message_payload(text))
        else:
            parts = list(chunks(text, limit))
            for index, part in enumerate(parts):
                options = {"reply_markup": keyboard} if keyboard and index == len(parts) - 1 else {}
                transport.call("sendMessage", chat_id=chat, link_preview_options={"is_disabled": True},
                         **message_payload(part), **options)
        message_id = None


def request_input(transport, bot, chat, kind, value, admin=False, message_id=None):
    if kind == "broadcast":
        bot.broadcast_drafts.pop(chat, None)
        text = direction_menu_text("📣 Рассылка", "Пришли текст объявления. Получателей выберешь на следующем шаге.")
    elif kind == "radd":
        bot.role_drafts.pop(chat, None)
        role, _, teacher = value.partition(":")
        if role not in ROLE_TITLES or (role == "t" and teacher not in bot.teachers.catalog()):
            return
        if role == "s" and teacher not in GROUPS:
            return
        title = ROLE_TITLES[role]
        if role == "s":
            title += f" · {GROUPS[teacher].code}"
        if role == "t":
            title += f" ({bot.teachers.catalog()[teacher][0]})"
        text = direction_menu_text(title, f"Пришли {transport.user_hint}")
    elif kind == "thfix":
        feedback = bot.teacher_assignments.edit(value, chat, datetime.now(MOSCOW))
        if feedback is not None:
            send_replies(transport, chat, feedback, message_id)
            return
        text = f"✏️ Пришли исправленный текст задания, до {HOMEWORK_LIMIT} символов."
    elif kind in ("tquery", "tnote", "thwrite"):
        text = bot.teacher_input(kind, value, chat, admin)
        if text is None:
            send_replies(transport, chat, page("Нет доступа или пара изменилась. Открой расписание заново.",
                                           menu=kind == "tquery" and value != "m"))
            return
        if kind == "tquery" and message_id is not None:
            bot.accepted = True
            rows = [[button(SHOW_ALL_TEACHERS, f"tlist:{value}:all")]]
            rows.append([button("↪️ Отменить ввод", "input_cancel")])
            send_replies(transport, chat, page(text, rows, menu=False), message_id)
            bot.prompts[chat] = (message_id, kind, value)
            return
    else:
        try:
            cohort = bot.homework_group(kind, value, chat, admin) if kind == "hwrite" else bot.profile(chat)
            if kind == "note":
                cohort = bot.editor_cohort(value, cohort, admin)
            selection = bot.lesson_selection(value, cohort)
        except ScheduleError:
            selection = None
        if selection is None:
            send_replies(transport, chat, page("Пара изменилась. Открой список пар заново."))
            return
        _, target = selection
        if kind == "note":
            text = f"❗ Пришли текст заметки.\n{target.heading}"
        else:
            text = f"📚 Пришли текст домашнего задания.\n{target.heading}"
    keyboard = markup([[button("↪️ Отменить ввод", "input_cancel")]])
    prompt = transport.call("sendMessage", chat_id=chat, reply_markup=keyboard, **telegram_schedule_payload(text))
    bot.accepted = True
    bot.prompts[chat] = (prompt["message_id"], kind, value)


def verify_username(transport, bot, username):
    candidate = bot.students.known_chat(username)
    if candidate is None:
        return None
    try:
        user = transport.call("getChat", chat_id=candidate)
    except TransportError:
        return None
    if (user.get("type") == "private" and user.get("id") == candidate
            and (user.get("username") or "").casefold() == username):
        return candidate
    return None


def send_personal_message(transport, bot, chat, now, admin, argument, sender_username, *, entities=(),
                          delivery_error=None):
    if not admin:
        return page("Команда !say доступна только администраторам.")
    parts = argument.split(maxsplit=1)
    if len(parts) != 2 or not re.fullmatch(r"@[a-zA-Z0-9_]{1,32}", parts[0]):
        return page("Формат команды: !say @username сообщение")
    username, body = parts[0][1:].casefold(), parts[1]
    recipient = verify_username(transport, bot, username)
    if recipient is None:
        return page(f"Не удалось подтвердить @{username}. Проверь юзернейм и убедись, что получатель уже писал боту.")
    sender = f"@{sender_username}" if sender_username else "администратор"
    header = f"🤫 {sender} прошептал тебе….\n"
    body_start = len(argument) - len(body)
    entities = slice_entities(argument, entities, body_start)
    message = header + body
    header_length = utf16_length(header)
    entities = [dict(item, offset=item["offset"] + header_length) for item in entities]
    messages = [message[start:start + 4096] for start in range(0, len(message), 4096)]
    sent = False
    try:
        for index, part in enumerate(messages):
            keyboard = {"reply_markup": menu_markup()} if index == len(messages) - 1 else {}
            offset = index * 4096
            formatting = slice_entities(message, entities, offset, offset + 4096)
            transport.call("sendMessage", chat_id=recipient, text=part,
                           link_preview_options={"is_disabled": True}, **keyboard,
                           **({"entities": formatting} if formatting else {}))
            sent = True
    except TransportError as exc:
        if delivery_error is not None:
            delivery_error(exc)
        if sent:
            return page(f"{transport.label} подтвердил только первую часть сообщения для @{username}.")
        if exc.code == 403:
            return page(f"{transport.label} запрещает отправку @{username}. Возможно, пользователь заблокировал бота.")
        if exc.code == "нет связи":
            return page(f"{transport.label} не подтвердил отправку @{username}.")
        return page(f"Не удалось отправить сообщение @{username}.")
    with bot.db:
        bot.students.log(chat, now, "Отправил личное сообщение", f"@{username}", target=recipient)
    return page(f"✅ Сообщение отправлено @{username}.")


def clear_group_commands(transport):
    for scope in ("all_group_chats", "all_chat_administrators"):
        transport.call("deleteMyCommands", scope={"type": scope})


def handle_update(transport, bot, update):
    bot.accepted = None
    now = datetime.now(MOSCOW)
    if "callback_query" in update:
        query = update["callback_query"]
        message = query.get("message", {})
        chat = message.get("chat", {})
        kind, _, value = query.get("data", "").partition(":")
        user = query.get("from", {})
        if chat.get("type") != "private" or type(chat.get("id")) is not int or user.get("id") != chat.get("id") or kind == "noop":
            transport.call("answerCallbackQuery", callback_query_id=query["id"])
            return
        chat_id = chat["id"]
        bot.students.observe(chat_id, user, now)
        admin = bot.is_admin(user, chat)
        if kind in MUTATIONS:
            original = bot.edit_guard.resolve(kind, value)
            if original is None:
                transport.call("answerCallbackQuery", callback_query_id=query["id"], text=STALE, show_alert=True)
                return
            if kind in ("note", "tnote"):
                bot.edit_guard.prompts[chat_id] = (value,)
            value = original
        if not admin:
            bot.broadcast_drafts.pop(chat_id, None)
        if ((kind in ADMIN_ACTIONS and not admin)
                or (kind in EDIT_ACTIONS and not bot.can_edit(chat_id, admin))):
            transport.call("answerCallbackQuery", callback_query_id=query["id"],
                     text="У тебя нет доступа к этой функции.", show_alert=True)
            return
        if (kind in HOMEWORK_ACTIONS or kind in ("thw", "thremove", "thdel", "thcard", "thfix", "thwrite")
                or kind in ("tcal", "tday", "tlesson") and value.startswith("w:")) and not bot.students.homework_enabled():
            transport.call("answerCallbackQuery", callback_query_id=query["id"])
            send_replies(transport, chat_id, bot.reject("Домашние задания сейчас отключены."), message.get("message_id"))
            return
        if kind in HOMEWORK_ACTIONS and not bot.homework_group(kind, value, chat_id, admin):
            transport.call("answerCallbackQuery", callback_query_id=query["id"],
                     text="У тебя нет доступа к этому действию с домашним заданием.", show_alert=True)
            return
        transport.call("answerCallbackQuery", callback_query_id=query["id"])
        if hasattr(transport, "expects_reply"):
            transport.expects_reply = True
        if kind == "input_cancel":
            bot.accepted = chat_id in bot.prompts
            send_replies(transport, chat_id, bot.cancel_input(chat_id, now, admin), message.get("message_id"))
            return
        bot.prompts.pop(chat_id, None)
        if kind == "rgroup":
            if admin and value in GROUPS:
                request_input(transport, bot, chat_id, "radd", f"s:{value}", admin, message.get("message_id"))
            return
        if kind == "tpick" and value.startswith("g:"):
            if admin:
                request_input(transport, bot, chat_id, "radd", f"t:{value[2:]}", admin, message.get("message_id"))
            return
        if (kind in ("note", "hwrite", "broadcast", "tquery", "tnote", "thwrite", "thfix")
                or (kind == "radd" and value == "a")):
            request_input(transport, bot, chat_id, kind, value, admin, message.get("message_id"))
            return
        known = kind in (ADMIN_ACTIONS | EDIT_ACTIONS | ROLE_ACTIONS | TEACHER_ACTIONS | HOMEWORK_ACTIONS |
                         {"home", "pushhome", "change", "changes", "dir", "pr", "course", "pick", "preview", "enroll",
                          "calendar", "cal", "date", "credits", "subgroups", "sub", "today", "tomorrow", "week", "exams"})
        bot.accepted = known and (kind != "dir" or value in DIRECTIONS) and (kind != "pick" or value in GROUPS)
        replies = bot.action(kind, value, chat_id, now, admin) if bot.accepted else bot.reject("Кнопка устарела. Открой меню заново.")
        send_replies(transport, chat_id, replies, None if kind == "pushhome" else message.get("message_id"))
        return
    message = update.get("message", {})
    chat = message.get("chat", {})
    user = message.get("from", {})
    if chat.get("type") == "private" and type(chat.get("id")) is int and user.get("id") == chat.get("id") and isinstance(message.get("text"), str):
        chat_id = chat["id"]
        bot.students.observe(chat_id, user, now)
        admin = bot.is_admin(user, chat)
        parts = message["text"].split(maxsplit=1)
        if parts == ["!bindowner"]:
            send_replies(transport, chat_id, bot.bind_telegram_owner(user, chat))
            return
        if parts and parts[0] == "!say":
            argument = parts[1].rstrip() if len(parts) == 2 else ""
            replies = send_personal_message(
                transport, bot, chat_id, now, admin, argument, user.get("username"),
                entities=prefixed_slice(message["text"], argument, message.get("entities")),
            )
            send_replies(transport, chat_id, replies)
            return
        reply_to = message.get("reply_to_message", {}).get("message_id")
        incoming = message["text"].strip()
        bot.accepted = bool(incoming)
        if bot.platform == "vk" and incoming in ("/date", "🗓 Ввести дату", "🗓 Выбрать дату") and chat_id not in bot.prompts:
            replies = bot.date_prompt("calendar", "", chat_id, now, admin)
            if not replies:
                replies = bot.reject("Сначала выбери учебную группу.")
        else:
            resolver = transport.resolve_profile if bot.platform == "vk" else lambda name: verify_username(transport, bot, name)
            raw = message["text"]
            entities = slice_entities(raw, message.get("entities"), len(raw) - len(raw.lstrip()), len(raw.rstrip()))
            replies = bot.answer(incoming, chat_id, now, admin, reply_to, resolve_user=resolver, entities=entities)
        send_replies(transport, chat_id, replies)


def main():
    mau = Mau()
    if sys.argv[1:] == ["--check"]:
        with sqlite3.connect(":memory:") as database:
            bot = Bot(mau, database)
            for group in GROUPS.values():
                if group.direction != DEFAULT.direction:
                    continue
                try:
                    tables = mau.classes(group)
                    print(f"{group.name} · {group.course} курс · {group.form}: листов {len(tables)}")
                except ScheduleError as exc:
                    print(f"{group.name} · {group.course} курс: {exc}")
            for text, _ in bot.schedule("today", 0, datetime.now(MOSCOW), DEFAULT):
                print(text)
        return

    from runtime import run
    run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Бот остановлен.")
