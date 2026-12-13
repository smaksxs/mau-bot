import json

from platforms import VK_BASE, platform_of
from collections import defaultdict
from datetime import datetime, timedelta
from time import time

from catalog import DEFAULT, GROUPS, direction_display
from schedule import (CLASS_EXTENSIONS, MOSCOW, Dated, LessonEdit, class_tables, classes_for,
                      date_label, group_file, lesson_details, lesson_time, tables_have_subgroups)

NOTIFICATION_TTL = 24 * 3600
NOTIFICATION_ATTEMPTS = 8


def change_messages(previous, cancelled, note):
    if cancelled is not None and cancelled != previous.cancelled:
        yield "❌ Отмена пары" if cancelled else "↩️ Пара восстановлена"
    if note is not None and note != previous.note:
        if note:
            title = "✏️ Заметка изменена:" if previous.note else "✅ Добавлена заметка:"
            yield f"{title}\n→ {note}"
        else:
            yield "🗑 Заметка удалена"


def notification_text(title, cohort, day, lesson, *, platform="telegram"):
    details = lesson_details(lesson)
    return "\n".join(filter(None, [
        title, f"\n📅 {date_label(day)} · {lesson_time(lesson)}",
        lesson.title, details, f"\n{direction_display(cohort.name, platform)} · {cohort.course} курс",
    ]))


def normalized(value):
    return "".join(value.casefold().split()).replace("ё", "е")


def future_lessons(tables, cohort, subgroup, now):
    dates = set()
    for table in tables:
        if isinstance(table, Dated):
            dates.update(day for day in table.days if day >= now.date())
        else:
            start = max(now.date(), table.start)
            dates.update(start + timedelta(days=i) for i in range((table.end-start).days + 1))
    result = {}
    for day in sorted(dates):
        for item in classes_for(day, tables, subgroup, cohort).lessons:
            if day == now.date() and item.start <= now.hour * 60 + now.minute:
                continue
            key = (day, item.slot, item.start, item.end, normalized(item.title),
                   normalized(item.room), normalized(item.teacher))
            result[key] = (day, item)
    return result


def lesson_summary(entry):
    day, item = entry
    return " · ".join(filter(None, (f"{day:%d.%m.%Y} {lesson_time(item)}", f"{item.slot}-я пара",
                                    item.title, item.room, item.teacher)))


def differences(old, new):
    removed = {k:v for k,v in old.items() if k not in new}
    added = {k:v for k,v in new.items() if k not in old}
    changes = []
    # Pair only unambiguous replacements. Repeated subjects may be unrelated.
    for identity in (lambda k: (k[0], k[1], k[4]), lambda k: (k[0], k[4]),
                     lambda k: (k[4],), lambda k: (k[0], k[1])):
        left, right = defaultdict(list), defaultdict(list)
        for key in removed:
            left[identity(key)].append(key)
        for key in added:
            right[identity(key)].append(key)
        for key, matches in left.items():
            if len(matches) != 1 or len(right[key]) != 1:
                continue
            a, b = matches[0], right[key][0]
            if a[0] != b[0] and abs((a[0]-b[0]).days) > 7:
                continue
            before, after = removed.pop(a), added.pop(b)
            label = ("🔄 Замена" if a[4] != b[4] else "↔️ Перенос" if a[:4] != b[:4]
                     else "📍 Изменилась аудитория" if a[5] != b[5] and a[6] == b[6] else "✏️ Изменение")
            changes.append((b[0], b[2], f"{label}\nБыло: {lesson_summary(before)}\nСтало: {lesson_summary(after)}"))
    for entries, label in ((removed, "❌ Убрано из расписания"), (added, "➕ Добавлена пара")):
        for entry in entries.values():
            changes.append((entry[0], entry[1].start, f"{label}\n{lesson_summary(entry)}"))
    return sorted(changes)


def change_digest(cohort, subgroup, changes, now):
    scope = f" · подгруппа {subgroup}" if subgroup else ""
    text = (f"🔔 Изменения расписания · {len(changes)}\n{cohort.name} · {cohort.course} курс{scope}"
            f"\nПроверено {now:%d.%m %H:%M} МСК")
    for i, (_, _, body) in enumerate(changes):
        if len((text + body).encode("utf-16-le")) > 3400:
            text += f"\n\nЕщё изменений: {len(changes)-i}. Открой расписание по датам."
            break
        text += "\n\n" + body
    return text


def schedule_notices(db, groups, previous, current, now):
    notices = []
    now = now.astimezone(MOSCOW)
    for cohort, kind in groups:
        if kind != "classes":
            continue
        audience = defaultdict(list)
        for chat, subgroup in subscribers(db, cohort):
            audience[subgroup].append(chat)
        if not audience:
            continue
        files = [group_file(data, CLASS_EXTENSIONS, cohort.code) for data in (previous, current)]
        if not all(files) or files[0][1] == files[1][1]:
            continue
        old, new = [class_tables(data, cohort, name) for name, data in files]
        if not old or not new:
            continue
        split = tables_have_subgroups(old) or tables_have_subgroups(new)
        for number, chats in audience.items():
            subgroup = number if split else None
            changes = differences(future_lessons(old, cohort, subgroup, now),
                                  future_lessons(new, cohort, subgroup, now))
            if not changes:
                continue
            message = change_digest(cohort, subgroup, changes, now)
            dates = sorted({day.isoformat() for day, _, _ in changes})
            meta = json.dumps([cohort.id, number, dates[:3]])
            notices.extend((chat, message, meta) for chat in chats)
    return notices


def subscribers(db, cohort, chat=None):
    return db.execute("""
        SELECT p.chat, COALESCE(s.subgroup, legacy.subgroup, 1)
        FROM profiles p
        LEFT JOIN cohort_subgroups s ON s.chat=p.chat AND s.cohort=?
        LEFT JOIN subgroups legacy ON legacy.chat=p.chat AND ?
        WHERE p.cohort=? AND (? IS NULL OR p.chat=?)
        AND NOT EXISTS (SELECT 1 FROM muted_changes m WHERE m.chat=p.chat)
        AND NOT EXISTS (SELECT 1 FROM access_roles a WHERE a.chat=p.chat AND a.role='t')
    """, (cohort.code, cohort == DEFAULT, cohort.id, chat, chat))


class Notifications:
    def __init__(self, database):
        self.database = database
        database.execute("CREATE TABLE IF NOT EXISTS muted_changes(chat INTEGER PRIMARY KEY)")
        self.database.execute("""
            CREATE TABLE IF NOT EXISTS notification_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat INTEGER NOT NULL,
                message TEXT NOT NULL,
                ready_at REAL NOT NULL DEFAULT 0,
                entities TEXT,
                queued_at REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                in_flight INTEGER NOT NULL DEFAULT 0,
                schedule_notice TEXT
            )
        """)

    def migrate_delivery(self):
        fields = {row[1] for row in self.database.execute("PRAGMA table_info(notification_outbox)")}
        for name, kind in (("schedule_notice", "TEXT"), ("entities", "TEXT"), ("queued_at", "REAL NOT NULL DEFAULT 0"),
                           ("attempts", "INTEGER NOT NULL DEFAULT 0"), ("in_flight", "INTEGER NOT NULL DEFAULT 0")):
            if name not in fields:
                self.database.execute(f"ALTER TABLE notification_outbox ADD COLUMN {name} {kind}")
        self.database.execute("UPDATE notification_outbox SET queued_at=? WHERE queued_at=0", (time(),))
        self.database.execute("""
            CREATE INDEX IF NOT EXISTS notification_outbox_chat
            ON notification_outbox(chat, id)
        """)

    def enqueue(self, cohort, day, target, previous, cancelled, note):
        audiences = defaultdict(set)
        for subgroup in target.groups if target.show_subgroups else (1,):
            for title in change_messages(previous.get(subgroup, LessonEdit()), cancelled, note):
                audiences[title].add(subgroup)
        if not audiences:
            return
        recipients = self.database.execute("""
            SELECT p.chat, COALESCE(s.subgroup, legacy.subgroup, 1)
            FROM profiles p
            LEFT JOIN cohort_subgroups s ON s.chat=p.chat AND s.cohort=?
            LEFT JOIN subgroups legacy ON legacy.chat=p.chat AND ?
            WHERE p.cohort=?
            ORDER BY p.chat
        """, (cohort.code, cohort == DEFAULT, cohort.id)).fetchall()
        for title, subgroups in audiences.items():
            messages = {platform: notification_text(title, cohort, day, target.lesson, platform=platform)
                        for platform in ("telegram", "vk")}
            self.database.executemany(
                "INSERT INTO notification_outbox(chat, message, queued_at) VALUES (?, ?, unixepoch())",
                [(chat, messages[platform_of(chat)]) for chat, subgroup in recipients
                 if not target.show_subgroups or subgroup in subgroups],
            )

    def changes_enabled(self, chat):
        return not self.database.execute("SELECT 1 FROM muted_changes WHERE chat=?", (chat,)).fetchone()

    def set_changes(self, chat, enabled):
        if enabled:
            self.database.execute("DELETE FROM muted_changes WHERE chat=?", (chat,))
        else:
            self.database.execute("INSERT OR IGNORE INTO muted_changes VALUES(?)", (chat,))
            self.database.execute("DELETE FROM notification_outbox WHERE chat=? AND schedule_notice IS NOT NULL", (chat,))

    def notice_dates(self, chat, meta):
        group_id, number, dates = json.loads(meta)
        cohort = GROUPS.get(group_id)
        if not cohort or (chat, number) not in subscribers(self.database, cohort, chat):
            return []
        today = datetime.now(MOSCOW).date().isoformat()
        return [day for day in dates if day >= today]

    def ready(self, now, platform="telegram", *, with_entities=False, for_delivery=False):
        fields = "id, chat, message, entities" if with_entities else "id, chat, message"
        if for_delivery:
            fields = "id, chat, message, entities, attempts, queued_at, in_flight, schedule_notice"
        return self.database.execute(f"""
            SELECT {fields} FROM notification_outbox
            WHERE (ready_at <= ? OR queued_at <= ?) AND (chat >= ?) = ?
                AND id IN (SELECT MIN(id) FROM notification_outbox GROUP BY chat)
            ORDER BY id LIMIT 15
        """, (now, now - NOTIFICATION_TTL, VK_BASE, platform == "vk")).fetchall()

    def broadcast(self, text, platform="telegram", *, entities=()):
        if platform not in ("all", "telegram", "vk"):
            raise ValueError("Unknown broadcast platform")
        result = self.database.execute("""
            INSERT INTO notification_outbox(chat, message, entities, queued_at)
            SELECT chat, ?, ?, unixepoch() FROM bot_users WHERE (?='all' OR platform=?) ORDER BY chat
        """, (text, json.dumps(entities) if entities else None, platform, platform))
        return result.rowcount

    def enqueue_message(self, chat, text):
        self.database.execute("INSERT INTO notification_outbox(chat, message, queued_at) VALUES (?, ?, unixepoch())",
                              (chat, text))

    def remove(self, notification_id):
        with self.database:
            self.database.execute("DELETE FROM notification_outbox WHERE id=?", (notification_id,))

    def retry(self, notification_id, retry_at):
        with self.database:
            self.database.execute("UPDATE notification_outbox SET ready_at=?,attempts=attempts+1,in_flight=0 WHERE id=?",
                                  (retry_at, notification_id))
