"""Shared Activity menus. Input and rendering use the existing bot controls."""

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, timedelta
from hashlib import blake2s
import re
import sqlite3
from time import monotonic

from analytics import DAY, DETAIL_DAYS, FEATURES, PERIOD_LABELS, PLATFORMS, STATES, Period, Report, local_date
from catalog import DIRECTIONS, GROUPS, direction_label
from platforms import primary_owner
from schedule import join_schedule_text


PAGES = {
    "period": "📅 За период", "users": "👥 Пользователи", "popular": "🔥 Популярность",
    "feed": "🕒 Последние действия", "trend": "📈 Динамика", "health": "⚠️ Ошибки",
    "platform": "🌐 Платформа",
}
ORDERS = {"last": "Последняя активность", "requests": "Запросы за период",
          "registered": "Дата регистрации", "days": "Активные дни"}
POPULAR_ORDERS = {"requests": "Запросы", "unique": "Пользователи", "trend": "Динамика"}
ROLES = {"owner": "Главный администратор", "a": "Администратор", "s": "Староста",
         "t": "Преподаватель", "student": "Студент", "guest": "Без направления"}
CATEGORIES = {
    "telegram_api": "Telegram API", "vk_api": "VK API", "api_limit": "Лимит API",
    "local_limit": "Лимит бота", "network": "Сеть", "database": "База данных",
    "handler": "Обработчик", "response_missing": "Ответ не сформирован",
    "timeout": "Тайм-аут", "restart": "Перезапуск", "schedule": "Источник расписания",
}
RANGE_PAGES = {"period", "users", "popular", "feed", "trend", "health", "history", "platform"}
SORTS = {"users": ORDERS, "popular": POPULAR_ORDERS}
BACK = "↪️ Назад"
REFRESH = "🔄 Обновить"


def number(value):
    return f"{value:,}".replace(",", " ")


def decimal(value, digits=2):
    return f"{value:.{digits}f}".replace(".", ",") if value is not None else "—"


def rate(success, errors):
    return 100 * success / (success + errors) if success + errors else None


def percent(value):
    return f"{decimal(value)}%" if value is not None else "—"


def age(now, stamp):
    if stamp is None:
        return "время неизвестно"
    seconds = max(0, int(now.timestamp() - stamp))
    if seconds < 60:
        return "меньше минуты назад"
    if seconds < 3600:
        return f"{seconds // 60} мин. назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч. назад"
    return f"{local_date(stamp):%d.%m.%Y %H:%M}"


def activity_symbol(now, stamp):
    return "🟢" if stamp is not None and now.timestamp() - stamp < 300 else "⚪"


def error_label(category, reason):
    return " · ".join(filter(None, (CATEGORIES.get(category, "Причина неизвестна"), reason)))


@dataclass
class View:
    platform: str | None
    periods: dict = field(default_factory=dict)
    filters: dict = field(default_factory=dict)
    orders: dict = field(default_factory=lambda: {"users": "last", "popular": "requests"})
    target: int | None = None
    error_group: tuple | None = None
    feed_feature: str | None = None
    feed_query: str | None = None
    feed_outcome: str | None = None
    mode: str = "week"
    range_start: date | None = None
    group_choices: dict = field(default_factory=dict)
    error_parent: str = "errors"
    user_page: int = 0


class AnalyticsMenu:
    def __init__(self, bot):
        self.bot = bot
        self.views = OrderedDict()
        self.cache = OrderedDict()

    def allowed(self, chat):
        return self.bot.is_admin({"id": chat}, {"id": chat, "type": "private"})

    def owner(self, chat):
        return chat == primary_owner(self.bot.db, self.bot.platform)

    def view(self, chat, reset=False):
        item = self.views.pop(chat, None)
        if reset or item is None or monotonic() - item[0] > 1800:
            view = View(self.bot.platform)
        else:
            view = item[1]
        if not self.owner(chat):
            view.platform = self.bot.platform
        self.views[chat] = (monotonic(), view)
        if len(self.views) > 256:
            self.views.popitem(last=False)
        return view

    def cached(self, method, *args):
        key = (method, *args)
        item = self.cache.pop(key, None)
        if item is None or monotonic() - item[0] > 20:
            item = (monotonic(), getattr(Report(self.bot.db), method)(*args))
        self.cache[key] = item
        if len(self.cache) > 96:
            self.cache.popitem(last=False)
        return item[1]

    def page(self, title, body, rows, back="root"):
        from bot import BACK_TO_ADMIN, button, page, section_heading, SCHEDULE_DIVIDER

        from keyboards import PREVIOUS_PAGE
        destinations = {"filters": "К фильтрам", "ff": "К фильтрам", "root": "К активности",
                        "health": "К ошибкам", "errors": "К группам ошибок", "users": "К пользователям",
                        "card": "К карточке"}
        paged = any(label == PREVIOUS_PAGE for row in rows for label, _ in row)
        leave = "↪️ " + destinations.get(back.split(":")[0], "В раздел") if paged else BACK
        footer = [(BACK_TO_ADMIN, "admin")] if back == "admin" else [(leave, f"an:{back}")]
        keyboard = [[button(label, data) for label, data in row] for row in [*rows, footer] if row]
        text = join_schedule_text((section_heading(title), SCHEDULE_DIVIDER, *body))
        return page(text, keyboard, menu=False)

    @staticmethod
    def paging(section, index, more):
        from keyboards import NEXT_PAGE, PREVIOUS_PAGE

        return ([(PREVIOUS_PAGE, f"an:{section}:{index - 1}")] if index else []) + (
                [(NEXT_PAGE, f"an:{section}:{index + 1}")] if more else [])

    def period(self, view, section, now):
        preset = view.periods.get(section)
        default = {"period": "0", "health": "0", "feed": "all", "history": "all",
                   "users": "all", "platform": "0"}.get(section, "7")
        return preset if isinstance(preset, Period) else Period.preset(preset or default, now)

    def coverage(self):
        stamp = self.cached("coverage").get("coverage")
        return f"Сбор запросов с {local_date(stamp):%d.%m.%Y %H:%M} МСК" if stamp else "Начало сбора неизвестно"

    def action(self, chat, value, now, *, reset=False):
        if not self.allowed(chat):
            return self.bot.reject("Эта функция доступна администратору.")
        view = self.view(chat, reset)
        parts = value.split(":")
        section = parts[0] or "root"
        selector = parts[1] if len(parts) > 1 else ""
        argument = parts[2] if len(parts) > 2 else ""
        try:
            if section == "refresh":
                self.cache.clear()
                section, selector = selector or "root", argument
            if section == "scope":
                if self.owner(chat) and selector in (*PLATFORMS, "all"):
                    view.platform = None if selector == "all" else selector
                    view.target = view.error_group = None
                section = argument if argument in ("platform", "users", "feed") else "platform"
                selector = ""
            if section == "setperiod" and selector in RANGE_PAGES and argument in PERIOD_LABELS:
                view.periods[selector] = argument
                section, selector = selector, ""
            if section == "sort" and selector in SORTS:
                if argument in SORTS[selector]:
                    view.orders[selector] = argument
                    section, selector = selector, ""
                else:
                    return self.page("↕️ Сортировка", [], [[(text, f"an:sort:{selector}:{key}")]
                                     for key, text in SORTS[selector].items()], selector)
            if section == "setfilter" and selector in self.filter_options():
                options = self.filter_options()[selector]
                if argument in options:
                    view.filters[selector] = options[argument][1]
                elif argument == "all":
                    view.filters.pop(selector, None)
                section, selector = "users", ""
            if section == "outcome" and selector in ("all", "success", "error"):
                view.feed_outcome = None if selector == "all" else selector
                section, selector = "feed", ""
            if section == "func" and selector in (*FEATURES, "all"):
                view.feed_feature = None if selector == "all" else selector
                section, selector = "feed", ""
            if section == "metric" and selector in ("days", "week", "hours"):
                view.mode = selector
                section, selector = "trend", ""
            if section == "pick" and re.fullmatch(r"[0-9]{1,19}", selector) and int(selector) < 1 << 63:
                view.target = int(selector)
                view.user_page = self.index(argument)
                section, selector = "card", ""
            if section == "active":
                if view.filters.pop("active", None):
                    section, selector = "users", ""
                else:
                    view.filters["active"] = True
                    section, selector = "ranges", "users"
            if section == "clear":
                if selector == "users":
                    view.filters.clear()
                if selector == "feed":
                    view.feed_query = view.feed_feature = view.feed_outcome = None
                section, selector = selector, ""
            if section == "ranges" and selector in RANGE_PAGES:
                rows = [(label.removeprefix("Последние "), f"an:setperiod:{selector}:{key}") for key, label in PERIOD_LABELS.items()]
                return self.page("📅 Выбор периода", [], [rows[:2], rows[2:4], rows[4:],
                                 [("🗓 Свой период", f"an:range:{selector}")]], selector)
            if section == "range" and selector in RANGE_PAGES:
                view.range_start = None
                return self.calendar(chat, selector, now.date())
            if section == "search" and selector in ("users", "feed"):
                self.bot.prompts[chat] = (None, "an_search", selector)
                return self.page("🔎 Поиск", ["Пришли имя, @username или ID аккаунта."], [], selector)
            if section == "filters":
                return self.filters_page(view, chat, selector, self.index(argument))
            if section == "scope_menu" and selector in ("platform", "users", "feed"):
                return self.scope_menu(chat, selector, view)
            if section == "ff":
                return self.feed_filters(view, chat, selector, self.index(argument))
            if section in ("root", "period", "popular", "trend", "platform", "health", "attempts"):
                return self.dashboard(section, selector, view, now, chat)
            if section in ("users", "card", "history", "feed", "errors", "group", "error"):
                return self.records(section, selector, argument, view, now, chat)
        except sqlite3.Error:
            return self.bot.reject("📊 Аналитика временно недоступна.", menu=False)
        return self.page("📊 Активность", ["Открой раздел заново."], [])

    @staticmethod
    def index(value):
        return int(value) if re.fullmatch(r"[0-9]{1,6}", value) else 0

    def calendar(self, chat, section, month):
        from bot import calendar_buttons

        view = self.view(chat)
        stage = "Конец периода" if view.range_start else "Начало периода"
        if self.bot.platform == "vk":
            self.bot.prompts[chat] = (None, "an_range", section)
            return self.page("🗓 Выбор периода", [f"{stage}. Введи дату в формате ДД.ММ.ГГГГ."], [], section)
        from bot import button, page

        rows = calendar_buttons(month, lambda value: f"an_month:{section}:{value:%Y-%m}",
                                lambda value: f"an_date:{section}:{value}")
        return page(join_schedule_text(("🗓 Выбор периода", stage)), [*rows, [button(BACK, f"an:{section}")]], menu=False)

    def date_action(self, chat, kind, value, now):
        section, _, text = value.partition(":")
        if not self.allowed(chat) or section not in RANGE_PAGES:
            return self.bot.reject("Эта функция доступна администратору.")
        try:
            selected = self.bot.entered_date(text + "-01" if kind == "an_month" else text, now)
        except ValueError:
            return self.bot.reject("Не удалось прочитать дату. Выбери её заново.")
        if not 1900 <= selected.year <= 2100:
            return self.bot.reject("Выбери дату в диапазоне 1900–2100.")
        return (self.calendar(chat, section, selected) if kind == "an_month" else
                self.choose_date(chat, section, selected, now))

    def choose_date(self, chat, section, day, now):
        view = self.view(chat)
        if day > now.date() or (view.range_start and day < view.range_start):
            return self.page("🗓 Выбор периода", ["Выбери даты по порядку, не позднее сегодняшней."],
                             [[("🗓 Начать заново", f"an:range:{section}")]], section)
        if view.range_start is None:
            view.range_start = day
            return self.calendar(chat, section, day)
        view.periods[section] = Period.custom(view.range_start, day)
        view.range_start = None
        self.bot.prompts.pop(chat, None)
        return self.action(chat, section, now)

    def input(self, chat, kind, section, text, now):
        if not self.allowed(chat):
            self.bot.prompts.pop(chat, None)
            return self.bot.reject("Эта функция доступна администратору.")
        if kind == "an_range" and section in RANGE_PAGES:
            try:
                selected = self.bot.entered_date(text, now)
            except ValueError:
                return self.page("🗓 Выбор периода", ["Введи дату в формате ДД.ММ.ГГГГ."], [], section)
            return self.choose_date(chat, section, selected, now)
        view = self.view(chat)
        if kind == "an_search" and section in ("users", "feed"):
            query = text.strip()[:80]
            if section == "users":
                view.filters["search"] = query
            else:
                view.feed_query = query
            self.bot.prompts.pop(chat, None)
            return self.action(chat, section, now)
        return self.bot.reject("Открой аналитику заново.")

    @staticmethod
    def filter_options():
        return {
            "direction": {key: (direction_label(value), value) for key, value in sorted(DIRECTIONS.items(), key=lambda p: p[1])},
            "course": {str(n): (f"{n} курс", n) for n in sorted({g.course for g in GROUPS.values()})},
            "subgroup": {str(n): (f"Подгруппа {n}", n) for n in (1, 2)},
            "form": {"f": ("Очная", "Очная"), "p": ("Заочная", "Заочная")},
            "role": {key: (label, key) for key, label in ROLES.items()},
        }

    def filters_page(self, view, chat, selector, index):
        titles = {"direction": "Направление", "course": "Курс", "subgroup": "Подгруппа",
                  "form": "Форма обучения", "role": "Роль"}
        if selector in titles:
            options = list(self.filter_options()[selector].items())
            size = 6
            rows = [(label[:38], f"an:setfilter:{selector}:{key}") for key, (label, _) in
                    options[index * size:(index + 1) * size]]
            return self.page(titles[selector], [], [rows[:2], rows[2:4], rows[4:],
                             self.paging(f"filters:{selector}", index, (index + 1) * size < len(options)),
                             [("Все направления" if selector == "direction" and self.bot.platform == "telegram"
                               else "Все", f"an:setfilter:{selector}:all")]], "filters")
        rows = [(label, f"an:filters:{key}") for key, label in titles.items()]
        rows.append(("Любая активность" if view.filters.get("active") else "Период активности", "an:active"))
        if self.owner(chat):
            rows.append(("🌐 Платформа", "an:scope_menu:users"))
        rows.append(("Сбросить", "an:clear:users"))
        return self.page("👥 Фильтры пользователей", [], [rows[i:i+2] for i in range(0, len(rows), 2)], "users")

    def scope_menu(self, chat, section, view):
        if not self.owner(chat):
            return self.page("🌐 Платформа", [PLATFORMS[self.bot.platform]], [], section)
        rows = [(("✓ " if value == view.platform else "") + label, f"an:scope:{value or 'all'}:{section}")
                for value, label in (*PLATFORMS.items(), (None, "Все платформы"))]
        return self.page("🌐 Платформа", [], [rows[:2], rows[2:]], section)

    def feed_filters(self, view, chat, selector, index):
        if selector == "func":
            options = list(FEATURES.items())
            short = {"teacher_date": "Пары преподавателя", "message": "Сообщение · другое",
                     "callback": "Нажатие · другое"}
            rows = [(short.get(key, label), f"an:func:{key}") for key, label in options[index * 6:(index + 1) * 6]]
            return self.page("🔥 Функции", [], [rows[:2], rows[2:4], rows[4:],
                             self.paging("ff:func", index, (index + 1) * 6 < len(options)),
                             [("Все функции", "an:func:all")]], "ff")
        if selector == "outcome":
            return self.page("Результат", [], [[("✅ Успешные", "an:outcome:success"), ("❌ Неуспешные", "an:outcome:error")],
                                             [("Все результаты", "an:outcome:all")]], "ff")
        rows = [[("👥 Пользователь", "an:search:feed"), ("🔥 Функция", "an:ff:func")],
                [("Результат", "an:ff:outcome"), ("Сбросить", "an:clear:feed")]]
        if self.owner(chat):
            rows.append([("🌐 Платформа", "an:scope_menu:feed")])
        selected = [value for value in (FEATURES.get(view.feed_feature),
                    {"success": "успешные", "error": "неуспешные"}.get(view.feed_outcome),
                    f"пользователь: {view.feed_query}" if view.feed_query else None) if value]
        return self.page("Фильтры ленты", [" · ".join(selected)] if selected else [], rows, "feed")

    def dashboard(self, section, selector, view, now, chat):
        if section == "root":
            report = Report(self.bot.db)
            total, five = report.totals(view.platform, now)
            requests, active, new, _, success, errors, _, _, _ = self.cached("summary", Period.preset("0", now), view.platform)
            rows = [(label, f"an:{key}") for key, label in PAGES.items()]
            rows.append((REFRESH, "an:refresh:root"))
            return self.page("📊 Активность", [
                PLATFORMS.get(view.platform, "Все платформы"),
                f"👥 Всего пользователей: {number(total)}\n🟢 Активных сегодня: {number(active)}"
                f"\n⚡ Активных за 5 минут: {number(five)}\n🆕 Новых сегодня: {number(new)}",
                f"📨 Запросов сегодня: {number(requests)}\n✅ Успешных ответов: {number(success)}"
                f"\n❌ Ошибок: {number(errors)}\n📈 Успешность: {percent(rate(success, errors))}",
                self.coverage(),
            ], [rows[i:i+2] for i in range(0, len(rows), 2)], "admin")
        parent = "health" if section == "attempts" else section
        period = self.period(view, parent, now)
        summary = self.cached("summary", period, view.platform)
        requests, active, new, returned, success, errors, no_reply, latency, maximum = summary
        control = [("📅 Период", f"an:ranges:{parent}")]
        heading = [period.label, PLATFORMS.get(view.platform, "Все платформы")]
        if section == "period":
            labels = ("Активные пользователи", "Новые пользователи", "Вернувшиеся", "Запросы",
                      "Успешные", "Неуспешные", "Запросов на пользователя", "Среднее время ответа", "Успешность")
            def metrics(row):
                req, users, gained, returning, ok, err, _, elapsed, _ = row
                return users, gained, returning, req, ok, err, req / users if users else None, elapsed / ok if ok else None, rate(ok, err)
            previous = period.previous()
            comparison = metrics(self.cached("summary", previous, view.platform)) if previous else (None,) * len(labels)
            lines = []
            for index, (label, current, old) in enumerate(zip(labels, metrics(summary), comparison)):
                shown = number(current) if index < 6 else decimal(current)
                if current is not None and index in (7, 8):
                    shown += " сек." if index == 7 else "%"
                if (old is not None and current is not None and previous and
                        previous.start.isoformat() > self.coverage_day()):
                    difference = current - old
                    delta = f"{difference:+,}".replace(",", " ") if index < 6 else (
                        f"{difference:+.2f}".replace(".", ",") + (" п. п." if index == 8 else " сек." if index == 7 else ""))
                    shown += f" ({delta})"
                lines.append(f"{label}: {shown}")
            return self.page(PAGES[section], [*heading, "\n".join(lines), self.coverage()], [control], "root")
        if section == "popular":
            items = self.cached("popular", period, view.platform)
            before = period.previous()
            baseline = {feature: count for feature, count, _ in self.cached("popular", before, view.platform)} if (
                before and before.start.isoformat() > self.coverage_day()) else None
            order = view.orders[section]
            rankings = sorted(items, key=lambda row: (
                -(row[2] if order == "unique" else row[1] - (baseline or {}).get(row[0], 0) if order == "trend" else row[1]),
                -row[1], row[0]))
            index, size = self.index(selector), 8
            lines = []
            for n, (feature, count, unique) in enumerate(rankings[index * size:(index + 1) * size], index * size + 1):
                delta = f" · Δ {count - baseline.get(feature, 0):+d}" if baseline is not None else ""
                lines.append(f"{n}. {FEATURES.get(feature, feature)} — {number(count)}\n"
                             f"   👥 {number(unique)} · {percent(100 * count / requests)}{delta}")
            return self.page("🔥 Популярность функций", [*heading, POPULAR_ORDERS[order],
                             "\n".join(lines) or "Обращений за период нет.", self.coverage()],
                             [[*control, ("↕️ Сортировка", "an:sort:popular")],
                              self.paging("popular", index, (index + 1) * size < len(rankings))])
        if section == "trend":
            return self.trend(view, now, period, heading, summary, self.index(selector), control)
        if section == "platform":
            rows = []
            if self.owner(chat):
                rows = [[("🌐 Переключить", "an:scope_menu:platform")]]
            platforms = (view.platform,) if view.platform else tuple(PLATFORMS)
            lines = []
            for platform in platforms:
                total, _ = Report(self.bot.db).totals(platform, now)
                req, users, gained, _, ok, err, _, seconds, _ = self.cached("summary", period, platform)
                ranking = sorted(self.cached("popular", period, platform), key=lambda row: (-row[1], row[0]))[:3]
                leaders = ", ".join(f"{FEATURES.get(feature, feature)} — {number(count)}" for feature, count, _ in ranking) or "—"
                lines.append(f"{PLATFORMS[platform]}\nАккаунты: {number(total)} · активные {number(users)} · новые {number(gained)}"
                             f"\nЗапросы: {number(req)} · ошибки {number(err)} · {percent(rate(ok, err))}"
                             f"\nСредний ответ: {decimal(seconds / ok if ok else None)} сек.\nПопулярные: {leaders}")
            return self.page(PAGES[section], [period.label, *lines, self.coverage()], [control, *rows])
        if section == "attempts":
            overview = self.cached("attempt_overview", period, view.platform)
            lines = [f"{error_label(category, None)} — {number(count)} · восстановлено {number(recovered)}"
                     for category, count, recovered in overview]
            return self.page("🔁 Попытки доставки", [*heading, "\n".join(lines) or "Повторяемых ошибок доставки нет."],
                             [], "health")
        detail_since = int(now.timestamp()) // 60 * 60 - DETAIL_DAYS * DAY
        median, p95, p99, estimated = self.cached("health", period, view.platform, detail_since)
        lost = int(self.cached("coverage").get("lost", 0))
        from service_health import health_lines
        health = [health_lines(self.bot.db, p) for p in ((view.platform,) if view.platform else PLATFORMS)]
        return self.page("⚠️ Работоспособность", [*heading, *health,
                         f"Получено запросов: {number(requests)}\nУспешно завершено: {number(success)}"
                         f"\nОшибок: {number(errors)}\nУспешность: {percent(rate(success, errors))}"
                         f"\nБез ответа по сценарию: {number(no_reply)}\nВ обработке: {number(requests - success - errors - no_reply)}",
                         f"Среднее время ответа: {decimal(latency / success if success else None)} сек."
                         f"\nМедианное: {decimal(median)} сек.\n95% ответов не дольше: {decimal(p95)} сек."
                         f"\n99% ответов не дольше: {decimal(p99)} сек.\nМаксимум: {decimal(maximum)} сек.",
                         "Медиана и перцентили оценены по интервалам времени ответа." if estimated else
                         "Медиана и перцентили рассчитаны по подробной истории ответов.",
                         f"Пропущено событий сбора: {number(lost)}.\n{self.coverage()}"],
                         [[*control, (REFRESH, "an:refresh:health")],
                          [("⚠️ Группы ошибок", "an:errors"), ("🔁 Попытки доставки", "an:attempts")]])

    def coverage_day(self):
        stamp = self.cached("coverage").get("coverage")
        return local_date(stamp).date().isoformat() if stamp is not None else date.max.isoformat()

    def trend(self, view, now, period, heading, summary, index, control):
        requests, active, new, returning, *_ = summary
        daily = self.cached("timeline", period, view.platform, "days")
        hours = self.cached("timeline", period, view.platform, "hours")
        mode = view.mode
        buckets = self.cached("timeline", period, view.platform, mode)
        first = max(period.start, date.fromisoformat(self.coverage_day()))
        span = max(0, (period.stop - first).days)
        weekday = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
        if mode == "days":
            size = 10
            keys = [(first + timedelta(days=n)).isoformat() for n in range(index * size, min(span, (index + 1) * size))]
            labels = [(datetime_key, date.fromisoformat(datetime_key).strftime("%d.%m.%y")) for datetime_key in keys]
            more = (index + 1) * size < span
        elif mode == "hours":
            labels = [(hour, f"{hour:02d}:00") for hour in range(index * 12, min(24, (index + 1) * 12))]
            more = index == 0
        else:
            labels = list(enumerate(weekday))
            more = False
        maximum = max((val[0] for val in buckets.values()), default=1)
        chart = []
        for key, label in labels:
            total, unique = buckets.get(key, (0, 0))
            length = min(10, (total * 10 + maximum // 2) // maximum)
            chart.append(f"{label} {'▰' * length}{'░' * (10 - length)} {number(total)} · 👥 {number(unique)}")
        active_today, wau, mau = [self.cached("summary", Period.preset(key, now), view.platform)[1]
                                  for key in ("0", "7", "30")]
        peaks = sorted(hours, key=lambda hour: (-hours[hour][0], hour))[:3]
        peak_labels = ", ".join(f"{h:02d}:00–{(h+1)%24:02d}:00" for h in peaks) or "—"
        extrema = ""
        if daily and span:
            maximum_day = max(daily, key=lambda day: daily[day][0])
            if len(daily) < span:
                lowest = first
                while lowest.isoformat() in daily and lowest < period.stop:
                    lowest += timedelta(days=1)
                minimum_day = lowest.isoformat()
            else:
                minimum_day = min(daily, key=lambda day: daily[day][0])
            extrema = f"Максимум: {date.fromisoformat(maximum_day):%d.%m.%Y} ({daily[maximum_day][0]})\n"
            extrema += f"Минимум: {date.fromisoformat(minimum_day):%d.%m.%Y} ({daily.get(minimum_day, (0,))[0]})"
        retention = percent(100 * returning / active if active else None)
        previous = period.previous()
        growth = "—"
        if previous and previous.start.isoformat() > self.coverage_day():
            before = self.cached("summary", previous, view.platform)[1]
            growth = f"{active - before:+d} аккаунтов"
        return self.page(PAGES["trend"], [*heading, "\n".join(chart) or "За период данных нет.",
                         f"Запросы: {number(requests)} · активные аккаунты: {number(active)}"
                         f"\nНовые аккаунты: +{number(new)} · вернувшиеся: {number(returning)} ({retention})"
                         f"\nИзменение активной аудитории к пред. периоду: {growth}"
                         f"\nПиковые часы: {peak_labels}",
                         *([extrema] if extrema else []),
                         f"DAU {number(active_today)} · WAU {number(wau)} · MAU {number(mau)}"
                         f"\nDAU/MAU: {percent(100 * active_today / mau if mau else None)}",
                         self.coverage()], [
                         [("Даты", "an:metric:days"), ("Дни недели", "an:metric:week"), ("Часы", "an:metric:hours")],
                         control, self.paging("trend", index, more)])

    def records(self, section, selector, argument, view, now, chat):
        report = Report(self.bot.db)
        index, size = self.index(selector), 5
        parent = "health" if section in ("errors", "group", "error") else section
        period = self.period(view, parent, now)
        scope_label = PLATFORMS.get(view.platform, "Все платформы")
        if section == "errors":
            records = report.errors(period, view.platform, index, size)
            rows = []
            lines = []
            for n, (platform, category, reason, state, count) in enumerate(records[:size], 1):
                lines.append(f"{n}. {PLATFORMS[platform]} · {error_label(category, reason)}\n"
                             f"{STATES[state]} · {number(count)}")
                group = (platform, category, reason, state)
                key = blake2s(repr(group).encode(), digest_size=8).hexdigest()
                view.group_choices[key] = group
                if len(view.group_choices) > 32:
                    view.group_choices.pop(next(iter(view.group_choices)))
                rows.append((str(n), f"an:group:0:{key}"))
            return self.page("⚠️ Группы ошибок", [period.label, *lines] if lines else ["Ошибок за период нет."],
                             [rows, self.paging(section, index, len(records) > size)], "health")
        if section == "error":
            row = report.error(selector, view.platform) if re.fullmatch(r"[a-f0-9]{32}", selector) else None
            if row is None:
                return self.page("⚠️ Ошибка", ["Запись недоступна."], [], view.error_parent)
            token, platform, account, feature, stamp, state, _, category, reason, retries, end, started, formed, name, username = row
            phase = ("Доставка" if state in ("delivery_error", "unknown", "timeout") and formed
                     else "Обработчик" if started else "Получение запроса")
            attempts = report.attempts(token)
            lines = [f"• {error_label(kind, code)} × {count}" for kind, code, count in attempts]
            if argument in ("feed", "group", "history"):
                view.error_parent = argument
            return self.page("⚠️ Ошибка запроса", [
                f"{local_date(stamp):%d.%m.%Y %H:%M:%S} МСК · {PLATFORMS[platform]}",
                join_schedule_text(("Пользователь: ", self.label(platform, account, name, username)), ""),
                f"Функция: {FEATURES.get(feature, feature)}\nЗапрос: {token}",
                f"Причина: {error_label(category, reason)}\nЭтап: {phase}\nДлительность: {decimal(end-stamp if end else None)} сек."
                f"\nПовторных попыток: {number(retries)}\nИтог: {STATES[state]}",
                *lines,
            ], [], view.error_parent)
        if section in ("users", "card"):
            return self.users(section, index, view, now, period, report, scope_label)
        if section == "group":
            if argument:
                group = view.group_choices.get(argument)
                if group is None or (view.platform and group[0] != view.platform):
                    return self.page("⚠️ Ошибки", ["Группа недоступна."], [], "errors")
                view.error_group = group
                index = 0
            if view.error_group is None:
                return self.page("⚠️ Ошибки", ["Выбери группу ошибок."], [], "errors")
        if section == "history" and view.target is None:
            return self.page("🕒 История", ["Выбери пользователя."], [], "users")
        if section in ("feed", "history"):
            size = 4
        records = report.feed(period, view.platform, index, size,
                              chat=view.target if section == "history" else None,
                              feature=view.feed_feature if section == "feed" else None,
                              outcome=view.feed_outcome if section == "feed" else None,
                              query=view.feed_query if section == "feed" else None,
                              failures=section == "group", group=view.error_group if section == "group" else None, now=now)
        buttons = []
        lines = []
        for n, row in enumerate(records[:size], 1):
            token, platform, account, feature, stamp, state, first, _, _, _, _, _, _, name, username = row
            status = "✅" if state == "success" else "▫️" if state in ("no_reply", "processing", "received") else "❌"
            label = self.label(platform, account, name, username)
            prefix = f"{status}{' 🆕' if first else ''} {local_date(stamp):%d.%m %H:%M:%S} · "
            description = f"\n{FEATURES.get(feature, feature)}"
            if first:
                description += " · первый запуск"
            if state != "success":
                description += f" · {STATES[state]}"
            if status == "❌":
                description = f" [{n}]" + description
                buttons.append((f"❌ {n}", f"an:error:{token}:{section}"))
            lines.append(join_schedule_text((prefix, label, description), ""))
        heading = [period.label, scope_label]
        back = {"group": "errors", "history": "card", "feed": "root"}[section]
        rows = [[("📅 Период", f"an:ranges:{section}"), (REFRESH, f"an:refresh:{section}:{index}")]] if section != "group" else []
        if section == "feed":
            rows.append([("Фильтры", "an:ff")])
        rows.extend([buttons, self.paging(section, index, len(records) > size)])
        if section == "group":
            heading.append(error_label(*view.error_group[1:3]))
        elif section == "history":
            heading.append("Подробная история до 30 дней")
        if section in ("feed", "group", "history"):
            view.error_parent = section
        title = {"group": "⚠️ Ошибки", "history": "🕒 История пользователя", "feed": PAGES["feed"]}[section]
        return self.page(title, [*heading, *(lines or ["Событий за период нет."])], rows, back)

    def label(self, platform, chat, name, username):
        label = self.bot.students.account(chat, username)
        if platform == "telegram" and name and username:
            return join_schedule_text((name, label), " — ")
        return label

    def users(self, section, index, view, now, period, report, scope_label):
        owners = tuple(primary_owner(self.bot.db, name) for name in PLATFORMS)
        filters = view.filters if section == "users" else {}
        if section == "card" and view.target is None:
            return self.page("👤 Пользователь", ["Выбери пользователя."], [], "users")
        size = 3
        records = report.users(view.platform, period, now, filters, view.orders["users"], index,
                               size, chat=view.target if section == "card" else None, owners=owners)
        if section == "card":
            if not records:
                return self.page("👤 Пользователь", ["Пользователь недоступен."], [], "users")
            platform, account, username, name, cohort, subgroup, role, last, first, total, errors, days, legacy, _, _ = records[0]
            cohort = GROUPS.get(cohort)
            today, week, month = report.user_totals(platform, account, now.date())
            history = report.feed(Period.preset("all", now), platform, 0, 4, chat=account, now=now)[:4]
            actions = "\n".join(f"{local_date(row[4]):%d.%m %H:%M:%S} — {FEATURES.get(row[3], row[3])}"
                                for row in history) or "Записей пока нет."
            return self.page("👤 Пользователь", [
                self.label(platform, account, name, username),
                f"{activity_symbol(now, last)} Последняя активность: {age(now,last)}",
                f"Платформа: {PLATFORMS[platform]}\nРоль: {ROLES[role]}"
                f"\nНаправление: {cohort.name if cohort else '—'}\nКурс: {cohort.course if cohort else '—'}"
                f"\nПодгруппа: {subgroup if cohort else '—'}\nФорма: {cohort.form if cohort else '—'}"
                f"\nПервый запуск: {local_date(first).strftime('%d.%m.%Y') if first else 'неизвестно'}",
                f"📊 Запросы\nСегодня: {number(today)} · 7 дней: {number(week)}\n"
                f"30 дней: {number(month)} · всё время: {number(total)}"
                f"\nАктивных дней: {number(days)} · неуспешных запросов: {number(errors)}",
                *([f"Счётчик прежнего ТОПа: {number(legacy)}"] if legacy is not None else []),
                f"🕒 Последние действия\n{actions}", self.coverage(),
            ], [[("🕒 История", "an:history")]], f"users:{view.user_page}")
        lines = []
        buttons = []
        for n, row in enumerate(records[:size], 1):
            platform, account, username, name, cohort, _, role, last, _, _, _, _, _, today, selected = row
            cohort = GROUPS.get(cohort)
            profile = f"{cohort.name} · {cohort.course} курс" if cohort else ROLES[role]
            stats = f"{age(now,last)} · сегодня {number(today)}"
            if view.orders["users"] == "requests" and period.label != PERIOD_LABELS["0"]:
                stats += f" · за период {number(selected)}"
            lines.append(join_schedule_text((f"{activity_symbol(now,last)} {n}. ",
                         self.label(platform, account, name, username), f"\n{profile} · {PLATFORMS[platform]}\n{stats}"), ""))
            buttons.append((f"👤 {n}", f"an:pick:{account}:{index}"))
        title = ["👥 Активность пользователей", scope_label]
        if filters.get("active") or view.orders["users"] == "requests":
            title.append(period.label)
        if filters:
            confirmed = [str(filters[key]) for key in ("direction", "course", "subgroup", "form", "search") if key in filters]
            if filters.get("role"):
                confirmed.append(ROLES[filters["role"]])
            if confirmed:
                title.append(" · ".join(confirmed))
        return self.page(title[0], [*title[1:], *(lines or ["Пользователи не найдены."])], [
                         buttons, self.paging("users", index, len(records) > size),
                         [("🔎 Поиск", "an:search:users"), ("Фильтры", "an:filters")],
                         [("↕️ Сортировка", "an:sort:users"), ("📅 Период", "an:ranges:users")]])
