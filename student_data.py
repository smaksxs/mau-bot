from platforms import migrate as migrate_platforms, platform_of, primary_owner
from collections import Counter, defaultdict
import re

from catalog import GROUPS, group_details
from schedule import Lesson
from profile_display import account_label, telegram_name
from role_migrations import migrate_roles

ACTION_LOG_LIMIT = 100

ROLE_LABELS = {"a": "администратор", "s": "староста", "t": "преподаватель"}



class StudentData:
    def __init__(self, database, notifications, platform="telegram"):
        self.platform = platform
        self.teacher_label = lambda key: key
        self.new_account = False
        self.db = database
        self.notifications = notifications
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS bot_users (
                chat INTEGER PRIMARY KEY, username TEXT
            );
            INSERT OR IGNORE INTO bot_users(chat) SELECT chat FROM profiles;

            CREATE TABLE IF NOT EXISTS access_roles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL CHECK(role IN ('a', 's', 't')),
                username TEXT NOT NULL, chat INTEGER, teacher TEXT, steward_cohort TEXT,
                CHECK((role='t') = (teacher IS NOT NULL))
            );
            CREATE UNIQUE INDEX IF NOT EXISTS access_roles_chat
                ON access_roles(role, chat) WHERE chat IS NOT NULL;

            CREATE TABLE IF NOT EXISTS bot_settings (
                name TEXT PRIMARY KEY, value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS steward_requests (
                username TEXT PRIMARY KEY, direction TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS action_log (
                id INTEGER PRIMARY KEY, stamp TEXT NOT NULL, chat INTEGER NOT NULL,
                username TEXT, action TEXT NOT NULL, details TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS homework (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cohort TEXT NOT NULL, day TEXT NOT NULL, lesson_code TEXT NOT NULL,
                slot INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER,
                title TEXT NOT NULL, room TEXT NOT NULL, teacher TEXT NOT NULL,
                body TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS homework_order
                ON homework(cohort, day, start, lesson_code, id);
            CREATE TABLE IF NOT EXISTS teacher_preferences (
                chat INTEGER PRIMARY KEY, teacher TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teacher_views (
                chat INTEGER PRIMARY KEY, teacher TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS teacher_homework (
                homework INTEGER PRIMARY KEY, teacher TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS teacher_homework_owner ON teacher_homework(teacher);
        """)
        migrate_platforms(self.db)
        self.db.execute("""CREATE TABLE IF NOT EXISTS account_profiles (
            chat INTEGER PRIMARY KEY, name TEXT, screen_name TEXT,
            checked_at INTEGER NOT NULL DEFAULT 0
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS user_activity (
            chat INTEGER PRIMARY KEY, score INTEGER NOT NULL DEFAULT 0
        )""")
        if migrate_roles(self.db):
            with self.db:
                self.trim_log()

    def observe(self, chat, user, now):
        username = user.get("username")
        username = username.casefold() if username else None
        with self.db:
            row = self.db.execute("SELECT username FROM bot_users WHERE chat=?", (chat,)).fetchone()
            if not row or row[0] != username:
                if username:
                    self.db.execute("UPDATE bot_users SET username=NULL WHERE username=? AND chat<>? AND platform=?",
                                    (username, chat, self.platform))
                self.db.execute("""
                    INSERT INTO bot_users(chat, username, platform) VALUES (?, ?, ?)
                    ON CONFLICT(chat) DO UPDATE SET username=excluded.username
                """, (chat, username, self.platform))
            name = telegram_name(user) if self.platform == "telegram" else ""
            if name:
                self.db.execute("""INSERT INTO account_profiles(chat,name) VALUES (?,?)
                    ON CONFLICT(chat) DO UPDATE SET name=excluded.name
                    WHERE account_profiles.name IS NOT excluded.name""", (chat, name))
            if not row:
                self.new_account = True
                self.log(chat, now, "Первый вход")

    def log(self, chat, now, action, details="", *, target=None):
        self.db.execute("""
            INSERT INTO action_log(stamp, chat, username, action, details, platform, target_chat)
            VALUES (?, ?, (SELECT username FROM bot_users WHERE chat=?), ?, ?, ?, ?)
        """, (now.isoformat(), chat, chat, action, details, platform_of(chat), target))

        self.trim_log()

    def trim_log(self):
        self.db.execute("""
            DELETE FROM action_log WHERE id <=
                (SELECT id FROM action_log ORDER BY id DESC LIMIT 1 OFFSET ?)
        """, (ACTION_LOG_LIMIT,))

    def account(self, chat, username=None):
        platform = platform_of(chat) if chat is not None else self.platform
        name = screen_name = None
        if chat is not None:
            row = self.db.execute("""SELECT p.name,p.screen_name,u.username FROM bot_users u
                LEFT JOIN account_profiles p USING(chat) WHERE u.chat=?""", (chat,)).fetchone()
            if row:
                name, screen_name, current = row
                username = current
        return account_label(self.platform, chat, platform, username, name, screen_name)

    def activity(self, page, anchor, size):
        if anchor is None:
            anchor = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM action_log").fetchone()[0]
        count = self.db.execute("SELECT COUNT(*) FROM action_log WHERE id<=?", (anchor,)).fetchone()[0]
        if not count:
            anchor = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM action_log").fetchone()[0]
            count = self.db.execute("SELECT COUNT(*) FROM action_log").fetchone()[0]
        page = min(page, max(0, (count - 1) // size))
        records = self.db.execute("""
            SELECT stamp, chat, username, action, details, platform, target_chat FROM action_log
            WHERE id<=? ORDER BY id DESC LIMIT ? OFFSET ?
        """, (anchor, size + 1, page * size)).fetchall()
        return anchor, page, records, max(1, (count + size - 1) // size)

    def direction_counts(self):
        return Counter(GROUPS[cohort].name for (cohort,) in
                       self.db.execute("SELECT p.cohort FROM profiles p JOIN bot_users u ON u.chat=p.chat WHERE u.platform=?",
                                       (self.platform,)) if cohort in GROUPS)

    def user_directory(self):
        total = self.db.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
        directions = defaultdict(dict)
        for cohort, chat, username in self.db.execute("""
            SELECT p.cohort, p.chat, u.username FROM profiles p
            JOIN bot_users u ON u.chat=p.chat WHERE NOT EXISTS (SELECT 1 FROM access_roles r WHERE r.role='t' AND r.chat=p.chat) ORDER BY u.username, p.chat
        """):
            group = GROUPS.get(cohort)
            if group:
                directions[group.name].setdefault(group, []).append(self.account(chat, username))
        teachers = [(teacher, self.account(chat, username))
                    for teacher, chat, username in self.db.execute("""
            SELECT r.teacher, r.chat, u.username FROM access_roles r LEFT JOIN bot_users u ON u.chat=r.chat
            WHERE r.role='t' AND r.chat IS NOT NULL ORDER BY u.username, r.chat
        """)]
        visitors = [(self.account(chat, username), last_teacher)
                    for chat, username, last_teacher, cohort in self.db.execute("""
            SELECT u.chat, u.username, COALESCE(v.teacher, p.teacher), s.cohort FROM bot_users u
            LEFT JOIN teacher_views v ON v.chat=u.chat
            LEFT JOIN teacher_preferences p ON p.chat=u.chat
            LEFT JOIN profiles s ON s.chat=u.chat
            WHERE NOT EXISTS (SELECT 1 FROM access_roles r WHERE r.role='t' AND r.chat=u.chat)
            ORDER BY u.username, u.chat
        """) if cohort not in GROUPS]
        return total, teachers, directions, visitors

    def has_role(self, chat, role):
        return self.db.execute("SELECT 1 FROM access_roles WHERE role=? AND chat=?",
                               (role, chat)).fetchone() is not None

    def teacher_role(self, chat):
        row = self.db.execute("SELECT teacher FROM access_roles WHERE role='t' AND chat=?", (chat,)).fetchone()
        return row[0] if row else None

    def steward_cohort(self, chat):
        row = self.db.execute("SELECT steward_cohort FROM access_roles WHERE role='s' AND chat=?",
                              (chat,)).fetchone()
        return row[0] if row else None

    def is_steward_for(self, chat, cohort):
        if cohort is None:
            return False
        if self.steward_cohort(chat) == cohort:
            return True
        return self.db.execute("""
            SELECT 1 FROM retained_steward_grants WHERE chat=? AND cohort=?
        """, (chat, cohort)).fetchone() is not None

    def teacher_preference(self, chat):
        row = self.db.execute("SELECT teacher FROM teacher_preferences WHERE chat=?", (chat,)).fetchone()
        return row[0] if row else None

    def select_teacher(self, chat, teacher):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO teacher_preferences VALUES (?, ?)", (chat, teacher))

    def record_teacher_view(self, chat, teacher):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO teacher_views VALUES (?, ?)", (chat, teacher))

    def known_chat(self, username):
        row = self.db.execute("SELECT chat FROM bot_users WHERE username=? AND platform=?", (username, self.platform)).fetchone()
        return row[0] if row else None

    def roles(self, role, index, size):
        return self.role_records(role, "ORDER BY username, id LIMIT ? OFFSET ?", (size + 1, index * size))

    def role_records(self, role, pagination, args):
        protected = primary_owner(self.db, self.platform) if role == "a" else None
        return self.db.execute("""
            SELECT id, username, chat, cohort FROM (
                SELECT r.id, CASE WHEN u.chat IS NOT NULL THEN u.username ELSE r.username END AS username,
                       r.chat, r.steward_cohort AS cohort
                FROM access_roles r LEFT JOIN bot_users u ON u.chat=r.chat
                WHERE r.role=? AND r.platform=? AND (r.role!='a' OR r.chat IS NULL OR r.chat IS NOT ?)
                UNION ALL
                SELECT g.id, COALESCE(u.username,g.username), g.chat, g.cohort
                FROM retained_steward_grants g LEFT JOIN bot_users u ON u.chat=g.chat
                WHERE ?='s' AND ?='telegram' 
            )
        """ + pagination, (role, self.platform, protected, role, self.platform, *args)).fetchall()

    def role_page(self, role, index, size):
        count = len(self.role_records(role, "", ()))
        total = max(1, (count + size - 1) // size)
        index = min(index, total - 1)
        return index, total, self.roles(role, index, size)[:size]

    def notify_role(self, recipient, role, now):
        if role == "t":
            self.db.execute("INSERT OR REPLACE INTO teacher_preferences VALUES (?, ?)",
                            (recipient, self.teacher_role(recipient)))
        self.notifications.enqueue_message(recipient, self.role_notice(recipient, role))
        self.log(recipient, now, "Права активированы", ROLE_LABELS[role])

    def role_notice(self, chat, role):
        if role == "a":
            return "⚙️ Вам были выданы права администратора."
        if role == "t":
            return f"👨‍🏫 Авторизован профиль преподавателя:\n›› {self.teacher_label(self.teacher_role(chat))}"
        group = GROUPS.get(self.steward_cohort(chat))
        label = group_details(group, platform=self.platform).replace("\nПрофиль: ", " · ") if group else "группу должен подтвердить администратор"
        return f"🎓 Вас назначили старостой группы:\n›› {label}"

    def role_teacher(self, key):
        row = self.db.execute("SELECT teacher FROM access_roles WHERE role='t' AND id=?", (key,)).fetchone()
        return row[0] if row else None

    def grant_role(self, role, username, chat, now, recipient, teacher=None, cohort=None):
        if (role not in ROLE_LABELS or type(recipient) is not int or recipient <= 0
                or type(chat) is not int or platform_of(chat) != self.platform
                or platform_of(recipient) != self.platform
                or (role == "s" and cohort not in GROUPS)
                or (role == "t") != bool(teacher)):
            return False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute("SELECT 1 FROM bot_users WHERE chat=? AND platform=?",
                                   (recipient, self.platform)).fetchone():
                return False
            if chat != primary_owner(self.db, self.platform) and not self.has_role(chat, "a"):
                return False
            if role == "a" and recipient == primary_owner(self.db, self.platform):
                return False
            existing = self.db.execute("SELECT id,steward_cohort FROM access_roles WHERE role=? AND chat=?",
                                       (role, recipient)).fetchone()
            if existing and (role != "s" or existing[1] is not None):
                return False
            if existing:
                self.db.execute("UPDATE access_roles SET steward_cohort=? WHERE id=?", (cohort, existing[0]))
            else:
                self.db.execute("""INSERT INTO access_roles(role,username,chat,teacher,steward_cohort,platform)
                    VALUES (?,?,?,?,?,?)""", (role, username, recipient, teacher, cohort, self.platform))
            self.db.execute("DELETE FROM access_roles WHERE chat IS NULL AND username=? AND platform=? AND role=?",
                            (username, self.platform, role))
            if role == "s" and self.platform == "telegram":
                self.db.execute("DELETE FROM retained_steward_grants WHERE chat IS NULL AND username=? AND cohort=?",
                                (username, cohort))
                self.db.execute("DELETE FROM steward_requests WHERE username=?", (username,))
            self.log(chat, now, "Выданы права", f"{ROLE_LABELS[role]} · @{username}", target=recipient)
            self.notify_role(recipient, role, now)
            return True

    def revoke_role(self, role, key, chat, now):
        protected = primary_owner(self.db, self.platform) if role == "a" else None
        with self.db:
            if role == "s" and key < 0 and self.platform == "telegram":
                removed = self.db.execute(
                    "DELETE FROM retained_steward_grants WHERE id=? RETURNING username,chat", (key,)
                ).fetchone()
            else:
                removed = self.db.execute("""
                    DELETE FROM access_roles WHERE role=? AND id=? AND platform=?
                    AND (chat IS NULL OR chat IS NOT ?) RETURNING username,chat
                """, (role, key, self.platform, protected)).fetchone()
            if removed:
                if removed[1] is not None and self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_dialogs'"
                ).fetchone():
                    self.db.execute("DELETE FROM bot_dialogs WHERE chat=? AND platform=?",
                                    (removed[1], self.platform))
                self.log(chat, now, "Сняты права", f"{ROLE_LABELS[role]} · @{removed[0]}", target=removed[1])
            return removed is not None

    def homework_enabled(self):
        enabled, = self.db.execute("""
            SELECT MAX(value) FROM bot_settings WHERE name IN ('homework', 'teacher_homework')
        """).fetchone()
        return bool(enabled)

    def toggle_homework(self, chat, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            enabled = not self.homework_enabled()
            self.db.executemany("""
                INSERT INTO bot_settings VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET value=excluded.value
            """, (("homework", enabled), ("teacher_homework", enabled)))
            self.log(chat, now, "ДЗ включено" if enabled else "ДЗ выключено")
            return enabled

    def add_homework(self, cohort, day, target, body, chat, now, *, admin=False):
        with self.db:
            if not self.can_change_homework(cohort, chat, admin):
                return False
            self.insert_homework(cohort, day, target, body)
            self.log(chat, now, "Добавлено ДЗ", f"{day:%d.%m.%Y} · {target.lesson.title}")

        return True

    def can_change_homework(self, cohort, chat, admin):
        return self.homework_enabled() and (admin or self.is_steward_for(chat, cohort.id))

    def insert_homework(self, cohort, day, target, body):
        lesson = target.lesson
        return self.db.execute("""
            INSERT INTO homework(cohort, day, lesson_code, slot, start, end, title, room, teacher, body)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (cohort.id, day.isoformat(), target.code, lesson.slot, lesson.start, lesson.end,
              lesson.title, lesson.room, lesson.teacher, body)).lastrowid

    def add_teacher_homework(self, teacher, members, day, body, chat, now):
        with self.db:
            if not self.homework_enabled() or self.teacher_role(chat) != teacher:
                return False
            for cohort, target in dict(members).items():
                key = self.insert_homework(cohort, day, target, body)
                self.db.execute("INSERT INTO teacher_homework VALUES (?, ?)", (key, teacher))
            self.log(chat, now, "Преподаватель добавил ДЗ", f"{day:%d.%m.%Y} · {members[0][1].lesson.title}")
            return True

    def assigned_homework(self, teacher, page, size):
        return self.db.execute("""
            SELECT h.id, h.cohort, h.day, h.start, h.end, h.title, h.body
            FROM teacher_homework t JOIN homework h ON h.id=t.homework
            WHERE t.teacher=? ORDER BY h.day, h.start, h.id LIMIT ? OFFSET ?
        """, (teacher, size + 1, page * size)).fetchall()

    def teacher_homework_page(self, teacher, index, size):
        count, = self.db.execute("""SELECT COUNT(*) FROM teacher_homework t
            JOIN homework h ON h.id=t.homework WHERE t.teacher=?""", (teacher,)).fetchone()
        total = max(1, (count + size - 1) // size)
        index = min(index, total - 1)
        return index, total, self.assigned_homework(teacher, index, size)[:size]

    def remove_teacher_homework(self, teacher, key, chat, now):
        with self.db:
            if not self.homework_enabled() or self.teacher_role(chat) != teacher:
                return False
            deleted = self.db.execute("""
                DELETE FROM teacher_homework WHERE homework=? AND teacher=? RETURNING homework
            """, (key, teacher)).fetchone()
            if not deleted:
                return False
            self.db.execute("DELETE FROM homework WHERE id=?", (key,))
            self.log(chat, now, "Преподаватель удалил ДЗ", f"Запись {key}")
            return True

    def teacher_assignment(self, teacher, key):
        return self.db.execute("""
            SELECT h.cohort, h.day, h.start, h.end, h.title, h.body
            FROM homework h JOIN teacher_homework t ON t.homework=h.id
            WHERE h.id=? AND t.teacher=?
        """, (key, teacher)).fetchone()

    def revise_teacher_homework(self, teacher, key, old_body, new_body, chat, now):
        with self.db:
            changed = self.db.execute("""
                UPDATE homework SET body=? WHERE id=? AND body=?
                AND EXISTS (SELECT 1 FROM teacher_homework t JOIN access_roles r ON r.teacher=t.teacher
                            WHERE t.homework=homework.id AND t.teacher=? AND r.role='t' AND r.chat=?)
                AND (SELECT MAX(value) FROM bot_settings WHERE name IN ('homework', 'teacher_homework'))
            """, (new_body, key, old_body, teacher, chat)).rowcount
            if changed:
                self.log(chat, now, "Преподаватель исправил ДЗ", f"Запись {key}")
            return bool(changed)

    def homework(self, cohort, today, subgroup=None):
        rows = self.db.execute("""
            SELECT id, day, lesson_code, slot, start, end, title, room, teacher, body
            FROM homework WHERE cohort=:cohort
            ORDER BY day < :today,
                     CASE WHEN day >= :today THEN day END ASC,
                     CASE WHEN day < :today THEN day END DESC,
                     MIN(start) OVER (PARTITION BY day, lesson_code), lesson_code, id
        """, {"cohort": cohort.id, "today": today.isoformat()})
        result = []
        for key, day, code, *lesson, body in rows:
            scope = re.fullmatch(r"(12|1|2)-[a-f0-9]{20}", code or "")
            groups = scope[1] if scope else ""
            if groups and subgroup and str(subgroup) not in groups:
                continue
            audience = {"12": "Вся группа", "1": "1-я подгруппа", "2": "2-я подгруппа"}.get(
                groups, "Подгруппа не указана")
            result.append((key, day, code, Lesson(*lesson), body, audience, day < today.isoformat()))
        return result

    def remove_homework(self, cohort, key, chat, now, *, admin=False):
        with self.db:
            if not self.can_change_homework(cohort, chat, admin):
                return False
            removed = self.db.execute("""
                DELETE FROM homework WHERE cohort=? AND id=? RETURNING day, title
            """, (cohort.id, key)).fetchone()
            if removed:
                self.db.execute("DELETE FROM teacher_homework WHERE homework=?", (key,))
                day, title = removed
                self.log(chat, now, "Удалено ДЗ", f"{day[8:10]}.{day[5:7]}.{day[:4]} · {title}")
            return removed is not None
