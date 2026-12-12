import json

from platforms import VK_BASE, platform_of
from collections import defaultdict
from time import time

from catalog import DEFAULT, direction_display
from schedule import LessonEdit, date_label, lesson_details, lesson_time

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


class Notifications:
    def __init__(self, database):
        self.database = database
        self.database.execute("""
            CREATE TABLE IF NOT EXISTS notification_outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat INTEGER NOT NULL,
                message TEXT NOT NULL,
                ready_at REAL NOT NULL DEFAULT 0,
                entities TEXT,
                queued_at REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                in_flight INTEGER NOT NULL DEFAULT 0
            )
        """)

    def migrate_delivery(self):
        fields = {row[1] for row in self.database.execute("PRAGMA table_info(notification_outbox)")}
        for name, kind in (("entities", "TEXT"), ("queued_at", "REAL NOT NULL DEFAULT 0"),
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

    def ready(self, now, platform="telegram", *, with_entities=False, for_delivery=False):
        fields = "id, chat, message, entities" if with_entities else "id, chat, message"
        if for_delivery:
            fields = "id, chat, message, entities, attempts, queued_at, in_flight"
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
