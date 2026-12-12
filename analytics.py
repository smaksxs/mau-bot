"""Shared, best-effort request telemetry for the Telegram and VK workers."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as midnight, timedelta, timezone
from hashlib import blake2b
import json
import logging
from math import ceil
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, sleep, time


MOSCOW = timezone(timedelta(hours=3))
LOG = logging.getLogger(__name__)
DAY = 86400
DETAIL_DAYS = 30
ERROR_DAYS = 90
ERRORS = ("processing_error", "delivery_error", "timeout", "interrupted", "unknown")
ERROR_SQL = "(" + ",".join(repr(state) for state in ERRORS) + ")"
PLATFORMS = {"telegram": "Telegram", "vk": "ВКонтакте"}
STATES = {
    "received": "Получен", "processing": "Обрабатывается", "success": "Успешно завершён",
    "processing_error": "Ошибка обработки", "delivery_error": "Ошибка отправки ответа",
    "timeout": "Превышено время ожидания", "interrupted": "Прерван при перезапуске",
    "no_reply": "Не требует ответа", "unknown": "Неизвестный результат отправки",
}
PERIOD_LABELS = {"0": "Сегодня", "1": "Вчера", "7": "Последние 7 дней",
                 "30": "Последние 30 дней", "all": "Всё время"}


@dataclass(frozen=True)
class Period:
    start: date
    stop: date
    label: str

    @classmethod
    def preset(cls, key, now):
        today = now.astimezone(MOSCOW).date()
        if key == "all":
            return cls(date.min, today + timedelta(days=1), PERIOD_LABELS[key])
        days = {"0": 1, "1": 1, "7": 7, "30": 30}[key]
        stop = today if key == "1" else today + timedelta(days=1)
        return cls(stop - timedelta(days=days), stop, PERIOD_LABELS[key])

    @classmethod
    def custom(cls, start, end):
        if start > end or end == date.max:
            raise ValueError("Invalid date range")
        return cls(start, end + timedelta(days=1), f"{start:%d.%m.%Y} – {end:%d.%m.%Y}")

    def previous(self):
        length = self.stop - self.start
        if (self.start - date.min) >= length:
            return Period(self.start - length, self.start, "")
        return None

    def dates(self):
        return self.start.isoformat(), self.stop.isoformat()

    def timestamps(self):
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return tuple((datetime.combine(day, midnight(), MOSCOW) - epoch).total_seconds()
                     for day in (self.start, self.stop))


def request_id(platform, source_id):
    return blake2b(f"{platform}:{source_id}".encode(), digest_size=16).hexdigest()


JOURNAL_SCHEMA = """CREATE TABLE IF NOT EXISTS analytics_journal (
    id INTEGER PRIMARY KEY, event TEXT NOT NULL)"""


def journal(db, events):
    """Persist only fixed-format telemetry alongside the business transaction."""
    db.executemany("INSERT INTO analytics_journal(event) VALUES (?)",
                   ((json.dumps(event),) for event in events))


def consume_journal(db, limit):
    rows = db.execute("SELECT id,event FROM analytics_journal ORDER BY id LIMIT ?", (limit,)).fetchall()
    for _, event in rows:
        apply_event(db, *json.loads(event))
    if rows:
        db.execute("DELETE FROM analytics_journal WHERE id<=?", (rows[-1][0],))
    return len(rows)


def platform_health(db, platform, now=None):
    from platforms import VK_BASE
    now = time() if now is None else now
    poll = db.execute("SELECT last_poll FROM platform_health WHERE platform=?", (platform,)).fetchone()
    replies, oldest = db.execute("""SELECT count(*),min(queued_at) FROM ui_delivery
        WHERE platform=? AND method!='answerCallbackQuery'""", (platform,)).fetchone()
    notifications, first = db.execute("""SELECT count(*),min(queued_at) FROM notification_outbox
        WHERE (chat>=?)=?""", (VK_BASE, platform == "vk")).fetchone()
    pending, = db.execute("SELECT count(*) FROM incoming_event WHERE platform=?", (platform,)).fetchone()
    outcomes = db.execute("""SELECT kind,state,reason,count FROM delivery_outcome WHERE platform=?
        ORDER BY kind,state,reason""", (platform,)).fetchall()
    return dict(last_poll_at=poll[0] if poll else None,
                poll_age_seconds=max(0, now-poll[0]) if poll else None,
                oldest_reply_seconds=max(0, now-oldest) if oldest else 0, waiting_replies=replies,
                waiting_notifications=notifications, oldest_notification_seconds=max(0, now-first) if first else 0,
                pending_events=pending, outcomes=outcomes)


FEATURES = {
    "start": "Первый запуск / Старт", "menu": "Главное меню", "today": "Сегодня",
    "tomorrow": "Завтра", "date": "Выбрать дату", "week": "Расписание на неделю",
    "credits": "Зачёты", "exams": "Сессия", "teachers": "Преподаватели",
    "teacher_date": "Расписание преподавателя", "teacher_credits": "Зачёты преподавателя",
    "teacher_exams": "Сессия преподавателя", "homework": "Домашнее задание",
    "homework_edit": "Редактирование ДЗ", "profile": "Учебная группа",
    "preview": "Просмотр другого направления", "subgroup": "Подгруппа",
    "schedule_edit": "Изменения расписания", "broadcast": "Рассылка",
    "personal": "Личное сообщение", "rights": "Управление правами", "admin": "Админ-панель",
    "log": "Лог действий", "directory": "Список пользователей", "analytics": "Активность",
    "navigation": "Навигация", "message": "Другое сообщение", "callback": "Другое нажатие",
}
FEATURE_ROUTES = {
    "menu": ("home", "pushhome", "menu"),
    "date": ("date", "cal", "calendar"),
    "teachers": ("tstart", "tlist", "tquery", "tpick", "thome", "teachers"),
    "teacher_date": ("tcal", "tday", "tlesson"),
    "teacher_credits": ("tcredits",),
    "teacher_exams": ("texams",),
    "homework": ("hw", "hcal", "hdate"),
    "homework_edit": ("hwrite", "hremove", "hdelete", "hgroups", "hgroup", "thw", "thwrite",
                      "thremove", "thdel", "hw_toggle", "thw_toggle"),
    "profile": ("change", "dir", "pr", "course", "pick", "enroll"),
    "subgroup": ("subgroups", "sub"),
    "schedule_edit": ("editor", "ecal", "edate", "lesson", "cancel", "restore", "note", "clear",
                      "egroups", "egroup", "tmut", "tnote"),
    "broadcast": ("broadcast", "broadcast_scope", "broadcast_send", "broadcast_cancel"),
    "rights": ("rights", "roles", "radd", "rremove", "rdelete", "rgroups", "rgroup", "rconfirm"),
    "directory": ("stats",),
    "analytics": ("top", "analytics", "an", "an_date", "an_month"),
    "navigation": ("noop", "vkpage", "input_cancel"),
}
ROUTE_FEATURE = {route: feature for feature, routes in FEATURE_ROUTES.items() for route in routes}


def feature_id(route, value=""):
    return ROUTE_FEATURE.get(route, route if route in FEATURES else "callback")


SCHEMA = """
CREATE TABLE IF NOT EXISTS analytics_meta (key TEXT PRIMARY KEY, value REAL NOT NULL);
CREATE TABLE IF NOT EXISTS analytics_request (
    id TEXT PRIMARY KEY, platform TEXT NOT NULL, chat INTEGER NOT NULL, feature TEXT NOT NULL,
    received REAL NOT NULL, day TEXT NOT NULL, hour INTEGER NOT NULL,
    started REAL, formed REAL, sending REAL, last_send REAL, finished REAL,
    state TEXT NOT NULL DEFAULT 'received', remaining INTEGER NOT NULL DEFAULT 0,
    failure TEXT, category TEXT, reason TEXT, retries INTEGER NOT NULL DEFAULT 0,
    first_launch INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS analytics_feed ON analytics_request(platform, received DESC, id);
CREATE INDEX IF NOT EXISTS analytics_actor_feed ON analytics_request(platform, chat, received DESC, id);
CREATE INDEX IF NOT EXISTS analytics_feature_feed ON analytics_request(platform, feature, received DESC);
CREATE INDEX IF NOT EXISTS analytics_cleanup ON analytics_request(received);
CREATE INDEX IF NOT EXISTS analytics_pending ON analytics_request(received)
    WHERE state IN ('received','processing');
CREATE TABLE IF NOT EXISTS analytics_attempt (
    id INTEGER PRIMARY KEY, request_id TEXT NOT NULL, stamp REAL NOT NULL,
    category TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS analytics_attempt_request ON analytics_attempt(request_id);
CREATE INDEX IF NOT EXISTS analytics_attempt_stamp ON analytics_attempt(stamp);
CREATE TABLE IF NOT EXISTS analytics_account (
    platform TEXT NOT NULL, chat INTEGER NOT NULL, registered REAL, last_seen REAL,
    requests INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
    active_days INTEGER NOT NULL DEFAULT 0, legacy_score INTEGER,
    PRIMARY KEY (platform,chat)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS analytics_last_seen ON analytics_account(platform,last_seen DESC);
CREATE TABLE IF NOT EXISTS analytics_user_day (
    platform TEXT NOT NULL, chat INTEGER NOT NULL, day TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (platform,chat,day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS analytics_audience ON analytics_user_day(day,platform,chat);
CREATE TABLE IF NOT EXISTS analytics_feature_day (
    platform TEXT NOT NULL, day TEXT NOT NULL, feature TEXT NOT NULL, chat INTEGER NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,platform,feature,chat)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS analytics_hour (
    platform TEXT NOT NULL, day TEXT NOT NULL, hour INTEGER NOT NULL, chat INTEGER NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,platform,hour,chat)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS analytics_day (
    platform TEXT NOT NULL, day TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
    success INTEGER NOT NULL DEFAULT 0, errors INTEGER NOT NULL DEFAULT 0,
    no_reply INTEGER NOT NULL DEFAULT 0, new_accounts INTEGER NOT NULL DEFAULT 0,
    total_latency REAL NOT NULL DEFAULT 0, max_latency REAL,
    PRIMARY KEY(day,platform)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS analytics_latency (
    platform TEXT NOT NULL, day TEXT NOT NULL, upper_ms INTEGER NOT NULL, responses INTEGER NOT NULL,
    PRIMARY KEY(day,platform,upper_ms)
) WITHOUT ROWID;
"""


def local_date(stamp):
    return datetime.fromtimestamp(stamp, MOSCOW)


def migrate(db, now):
    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
    with db:
        db.execute(JOURNAL_SCHEMA)
        added = db.execute("INSERT OR IGNORE INTO analytics_meta VALUES('coverage',?)", (now,)).rowcount
        if not added:
            return
        tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "user_activity" in tables:
            db.execute("""
                INSERT INTO analytics_account(platform,chat,legacy_score)
                SELECT u.platform,u.chat,a.score FROM user_activity a JOIN bot_users u USING(chat)
            """)
        if "action_log" in tables:
            records = db.execute("""
                SELECT l.platform,l.chat,MIN(l.stamp) FROM action_log l
                JOIN bot_users u ON u.chat=l.chat AND u.platform=l.platform
                WHERE l.action='Первый вход' GROUP BY l.platform,l.chat
            """).fetchall()
            for platform, chat, stamp in records:
                try:
                    registered = datetime.fromisoformat(stamp)
                    if registered.tzinfo is None:
                        registered = registered.replace(tzinfo=MOSCOW)
                    registered = registered.timestamp()
                except (ValueError, OverflowError):
                    continue
                db.execute("""
                    INSERT INTO analytics_account(platform,chat,registered) VALUES(?,?,?)
                    ON CONFLICT(platform,chat) DO UPDATE SET registered=excluded.registered
                """, (platform, chat, registered))
                db.execute("""
                    INSERT INTO analytics_day(day,platform,new_accounts) VALUES(?,?,1)
                    ON CONFLICT(day,platform) DO UPDATE SET new_accounts=new_accounts+1
                """, (local_date(registered).date().isoformat(), platform))


def finish(db, token, state, category, reason, stamp):
    row = db.execute("""
        UPDATE analytics_request SET state=?,category=?,reason=?,finished=MAX(received,?),sending=NULL
        WHERE id=? AND state IN ('processing','received')
        RETURNING platform,chat,day,finished-received
    """, (state, category, reason, stamp, token)).fetchone()
    if row is None:
        return
    platform, chat, day, elapsed = row
    success, failed, no_reply = state == "success", state in ERRORS, state == "no_reply"
    db.execute("""
        UPDATE analytics_day SET success=success+?,errors=errors+?,no_reply=no_reply+?,
            total_latency=total_latency+?, max_latency=CASE WHEN ? THEN
                MAX(COALESCE(max_latency,0),?) ELSE max_latency END
        WHERE day=? AND platform=?
    """, (success, failed, no_reply, elapsed if success else 0, success, elapsed, day, platform))
    if failed:
        db.execute("UPDATE analytics_account SET errors=errors+1 WHERE platform=? AND chat=?", (platform, chat))
    if success:
        milliseconds = ceil(elapsed * 1000)
        step = 10 if milliseconds <= 1000 else 100 if milliseconds <= 10_000 else 1000 if milliseconds <= 60_000 else 10_000
        upper = ((milliseconds + step - 1) // step) * step
        db.execute("""
            INSERT INTO analytics_latency VALUES(?,?,?,1)
            ON CONFLICT(day,platform,upper_ms) DO UPDATE SET responses=responses+1
        """, (platform, day, upper))


def receive(db, token, platform, chat, feature, stamp):
    local = local_date(stamp)
    day, hour = local.date().isoformat(), local.hour
    if not db.execute("""
        INSERT OR IGNORE INTO analytics_request(id,platform,chat,feature,received,day,hour)
        VALUES(?,?,?,?,?,?,?)
    """, (token, platform, chat, feature, stamp, day, hour)).rowcount:
        return
    count, = db.execute("""
        INSERT INTO analytics_user_day VALUES(?,?,?,1)
        ON CONFLICT(platform,chat,day) DO UPDATE SET requests=requests+1 RETURNING requests
    """, (platform, chat, day)).fetchone()
    new_day = count == 1
    db.execute("""
        INSERT INTO analytics_account(platform,chat,last_seen,requests,active_days) VALUES(?,?,?,1,?)
        ON CONFLICT(platform,chat) DO UPDATE SET last_seen=MAX(COALESCE(last_seen,0),excluded.last_seen),
        requests=requests+1,active_days=active_days+excluded.active_days
    """, (platform, chat, stamp, new_day))
    db.execute("""
        INSERT INTO analytics_day(day,platform,requests) VALUES(?,?,1)
        ON CONFLICT(day,platform) DO UPDATE SET requests=requests+1
    """, (day, platform))
    db.execute("""
        INSERT INTO analytics_feature_day VALUES(?,?,?,?,1)
        ON CONFLICT(day,platform,feature,chat) DO UPDATE SET requests=requests+1
    """, (platform, day, feature, chat))
    db.execute("""
        INSERT INTO analytics_hour VALUES(?,?,?,?,1)
        ON CONFLICT(day,platform,hour,chat) DO UPDATE SET requests=requests+1
    """, (platform, day, hour, chat))


def apply_event(db, op, token, *payload):
    if op == "receive":
        receive(db, token, *payload)
    elif op == "handle":
        db.execute("""UPDATE analytics_request SET state='processing',started=? WHERE id=? AND state='received'""",
                   (*payload, token))
    elif op == "form":
        remaining, new, stamp, *failure = payload
        category = failure[0] if failure else None
        row = db.execute("""
            UPDATE analytics_request SET formed=?,remaining=?,
                failure=CASE WHEN ? IS NOT NULL THEN 'processing_error' END,category=?
            WHERE id=? AND formed IS NULL AND state='processing' RETURNING platform,chat,day,received
        """, (stamp, remaining, category, category, token)).fetchone()
        if row is None:
            return
        platform, chat, day, registered = row
        if new and db.execute("""
            UPDATE analytics_account SET registered=? WHERE platform=? AND chat=? AND registered IS NULL
        """, (registered, platform, chat)).rowcount:
            db.execute("UPDATE analytics_request SET first_launch=1 WHERE id=?", (token,))
            db.execute("UPDATE analytics_day SET new_accounts=new_accounts+1 WHERE platform=? AND day=?", (platform, day))
        if not remaining:
            finish(db, token, "processing_error" if category else "no_reply", category, None, stamp)
    elif op == "sending":
        db.execute("UPDATE analytics_request SET sending=?,last_send=? WHERE id=? AND state='processing'",
                   (payload[0], payload[0], token))
    elif op == "retry":
        count, category, reason, stamp = payload
        db.execute("""
            UPDATE analytics_request SET retries=retries+?
            WHERE id=? AND state='processing'
        """, (count, token))
        if category:
            db.execute("INSERT INTO analytics_attempt(request_id,stamp,category,reason) VALUES(?,?,?,?)",
                       (token, stamp, category, reason))
    elif op in ("defer", "attempt"):
        state, category, reason, stamp = payload
        if category:
            db.execute("INSERT INTO analytics_attempt(request_id,stamp,category,reason) VALUES(?,?,?,?)",
                       (token, stamp, category, reason))
        db.execute("""
            UPDATE analytics_request SET sending=CASE WHEN ?='unknown' THEN sending ELSE NULL END,
                category=?, reason=?,
                failure=CASE WHEN ?='attempt' THEN COALESCE(failure,?) ELSE failure END
            WHERE id=? AND state='processing' AND failure IS NULL
        """, (state, category, reason, op, state, token))
    elif op == "finish":
        finish(db, token, *payload)
    elif op == "result":
        state, category, reason, stamp = payload
        if state == "timeout":
            prior = db.execute("""
                SELECT category,reason FROM analytics_request WHERE id=? AND sending IS NOT NULL
            """, (token,)).fetchone()
            if prior:
                state, (category, reason) = "unknown", prior
        if state in ("unknown", "delivery_error"):
            db.execute("INSERT INTO analytics_attempt(request_id,stamp,category,reason) VALUES(?,?,?,?)",
                       (token, stamp, category or "handler", reason))
        row = db.execute("""
            UPDATE analytics_request SET remaining=remaining-1,sending=NULL,
                failure=CASE WHEN ?!='success' AND (failure IS NULL OR failure='processing_error')
                             THEN ? ELSE failure END,
                category=CASE WHEN ?!='success' AND (failure IS NULL OR failure='processing_error')
                              THEN ? ELSE category END,
                reason=CASE WHEN ?!='success' AND (failure IS NULL OR failure='processing_error')
                            THEN ? ELSE reason END
            WHERE id=? AND state='processing' AND remaining>0 RETURNING remaining,failure,category,reason
        """, (state, state, state, category, state, reason, token)).fetchone()
        if row is not None and row[0] == 0:
            _, failure, cause, code = row
            finish(db, token, failure or "success", cause if failure else None, code if failure else None, stamp)


def maintain(db, stamp, *, startup=False):
    expire_personal_statistics(db, stamp)
    limit = stamp if startup else stamp - 2 * 3600
    queued = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='ui_delivery'").fetchone():
        queued = dict(db.execute("""SELECT json_extract(params,'$._request'),count(*) FROM ui_delivery
            WHERE json_valid(params) AND json_extract(params,'$._request') IS NOT NULL GROUP BY 1"""))
    pending = db.execute("""
        SELECT id,sending FROM analytics_request WHERE state IN ('received','processing') AND received<=?
    """, (limit,)).fetchall()
    for token, sent in pending:
        if token in queued:
            if startup:
                db.execute("""UPDATE analytics_request SET state='processing',remaining=?,formed=COALESCE(formed,?)
                              WHERE id=?""", (queued[token], stamp, token))
                db.execute("""INSERT INTO analytics_attempt(request_id,stamp,category,reason)
                              VALUES(?,?,'restart','resumed')""", (token, stamp))
            continue
        state = "unknown" if sent is not None else "interrupted" if startup else "timeout"
        finish(db, token, state, "restart" if startup else "timeout", None, stamp)
    db.execute(f"""DELETE FROM analytics_request WHERE received<? AND state NOT IN {ERROR_SQL}
        AND NOT EXISTS (SELECT 1 FROM analytics_attempt WHERE request_id=analytics_request.id)""",
               (stamp - DETAIL_DAYS * DAY,))
    db.execute("DELETE FROM analytics_attempt WHERE stamp<?", (stamp - ERROR_DAYS * DAY,))
    db.execute("""DELETE FROM analytics_request WHERE received<? AND NOT EXISTS (
        SELECT 1 FROM analytics_attempt WHERE request_id=analytics_request.id
    )""", (stamp - ERROR_DAYS * DAY,))
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bot_users'").fetchone():
        db.execute("""DELETE FROM analytics_account WHERE NOT EXISTS (
            SELECT 1 FROM bot_users u WHERE u.chat=analytics_account.chat AND u.platform=analytics_account.platform
        )""")


def expire_personal_statistics(db, stamp):
    """Keep 90 Moscow calendar days of identifiable activity and lifetime anonymous totals."""
    today = local_date(stamp).date()
    cutoff = (today - timedelta(days=89)).isoformat()
    cutoff_stamp = datetime.combine(today - timedelta(days=89), midnight(), MOSCOW).timestamp()
    last = db.execute("SELECT value FROM analytics_meta WHERE key='personal_retention_day'").fetchone()
    if last and last[0] == today.toordinal():
        return
    for table in ("analytics_user_day", "analytics_feature_day", "analytics_hour"):
        db.execute(f"DELETE FROM {table} WHERE day < ?", (cutoff,))
    db.execute("DELETE FROM analytics_attempt WHERE request_id IN (SELECT id FROM analytics_request WHERE day<?)",
               (cutoff,))
    db.execute("DELETE FROM analytics_request WHERE day<?", (cutoff,))
    db.execute("UPDATE analytics_account SET registered=NULL WHERE registered<?", (cutoff_stamp,))
    # The import timestamp is the youngest possible age of an undated legacy score.
    since = db.execute("SELECT value FROM analytics_meta WHERE key='coverage'").fetchone()
    if since and since[0] < cutoff_stamp:
        db.execute("UPDATE analytics_account SET legacy_score=NULL WHERE legacy_score IS NOT NULL")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='user_activity'").fetchone():
            db.execute("DELETE FROM user_activity")
    db.execute("""DELETE FROM analytics_account WHERE COALESCE(last_seen,0) < ?
                AND registered IS NULL AND legacy_score IS NULL""", (cutoff_stamp,))
    db.execute(f"""UPDATE analytics_account AS a SET
        (requests, active_days)=(SELECT COALESCE(sum(d.requests),0),count(*) FROM analytics_user_day d
                                WHERE d.platform=a.platform AND d.chat=a.chat),
        errors=(SELECT count(*) FROM analytics_request r WHERE r.platform=a.platform AND r.chat=a.chat
                AND r.state IN {ERROR_SQL})""")
    db.execute("INSERT OR REPLACE INTO analytics_meta VALUES('personal_retention_day',?)", (today.toordinal(),))


class Analytics:
    """Bounded, asynchronous SQLite writer. Producers never wait for the database."""

    def __init__(self, path, *, capacity=4096, clock=time):
        self.path, self.clock = path, clock
        self.queue = Queue(maxsize=max(1, capacity))
        self.stop = Event()
        self.lock = Lock()
        self.lost = 0
        self.deadline = float("inf")
        self.thread = Thread(target=self._run, name="analytics", daemon=True)
        self.thread.start()

    def emit(self, *event):
        with self.lock:
            if self.stop.is_set():
                return
            try:
                self.queue.put_nowait(event)
            except Full:
                self.lost += 1
                if self.lost == 1 or self.lost % 100 == 0:
                    LOG.warning("Analytics queue overflow, dropped events: %s", self.lost)

    def close(self):
        with self.lock:
            if not self.stop.is_set():
                self.deadline = monotonic() + 6
                self.stop.set()
        self.thread.join(timeout=7)
        if self.thread.is_alive():
            LOG.warning("Analytics shutdown deadline reached")

    def _run(self):
        while True:
            try:
                with closing(sqlite3.connect(self.path, timeout=1)) as db:
                    db.execute("PRAGMA synchronous=NORMAL")
                    self._write(db)
                return
            except sqlite3.Error as exc:
                LOG.warning("Analytics database unavailable: %s", getattr(exc, "sqlite_errorname", type(exc).__name__))
                if self.stop.wait(2):
                    LOG.warning("Analytics lost at shutdown: %s", self.queue.qsize())
                    return

    def _write(self, db):
        batch = []
        lost_saved = 0
        last_cleanup = None
        last_error = float("-inf")
        while True:
            if not batch:
                try:
                    batch.append(self.queue.get(timeout=0.25))
                except Empty:
                    pass
                if batch and self.queue.qsize() < 255:
                    self.stop.wait(0.06)
                while len(batch) < 256:
                    try:
                        batch.append(self.queue.get_nowait())
                    except Empty:
                        break
            stamp = self.clock()
            cleanup = last_cleanup is None or stamp >= last_cleanup + 3600
            with self.lock:
                lost = self.lost
            has_journal = last_cleanup is not None and db.execute("SELECT 1 FROM analytics_journal LIMIT 1").fetchone()
            if batch or cleanup or lost != lost_saved or has_journal:
                try:
                    if last_cleanup is None:
                        migrate(db, stamp)
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        consume_journal(db, -1 if last_cleanup is None else 256)
                        if cleanup:
                            maintain(db, stamp, startup=last_cleanup is None)
                        for event in batch:
                            apply_event(db, *event)
                        if lost != lost_saved:
                            db.execute("""
                                INSERT INTO analytics_meta VALUES('lost',?)
                                ON CONFLICT(key) DO UPDATE SET value=value+excluded.value
                            """, (lost - lost_saved,))
                    batch.clear()
                    lost_saved = lost
                    if cleanup:
                        last_cleanup = stamp
                except sqlite3.Error as exc:
                    db.rollback()
                    if monotonic() - last_error >= 5:
                        LOG.warning("Analytics database error: %s", getattr(exc, "sqlite_errorname", type(exc).__name__))
                        last_error = monotonic()
                    if monotonic() >= self.deadline:
                        LOG.warning("Analytics lost at shutdown: %s", len(batch) + self.queue.qsize())
                        return
                    if self.stop.wait(0.5):
                        sleep(0.1)
            if (self.stop.is_set() and self.queue.empty() and not batch
                    and not db.execute("SELECT 1 FROM analytics_journal LIMIT 1").fetchone()):
                return


def scope(platform, alias=""):
    return (f" AND {alias}platform=?", (platform,)) if platform else ("", ())


class Report:
    def __init__(self, db):
        self.db = db
        db.create_function("analytics_fold", 1, str.casefold, deterministic=True)

    def summary(self, period, platform):
        where, params = scope(platform)
        dates = (*period.dates(), *params)
        requests, success, errors, no_reply, new, latency, maximum = self.db.execute(f"""
            SELECT COALESCE(SUM(requests),0),COALESCE(SUM(success),0),COALESCE(SUM(errors),0),
                   COALESCE(SUM(no_reply),0),COALESCE(SUM(new_accounts),0),
                   COALESCE(SUM(total_latency),0),MAX(max_latency)
            FROM analytics_day WHERE day>=? AND day<? {where}
        """, dates).fetchone()
        active, returning = self.db.execute(f"""
            WITH audience AS (
                SELECT platform,chat FROM analytics_user_day WHERE day>=? AND day<? {where}
                GROUP BY platform,chat
            )
            SELECT COUNT(*),COUNT(CASE WHEN EXISTS(
                SELECT 1 FROM analytics_user_day d WHERE d.platform=a.platform AND d.chat=a.chat AND d.day<?
            ) OR EXISTS(
                SELECT 1 FROM analytics_account u WHERE u.platform=a.platform AND u.chat=a.chat AND u.registered<?
            ) THEN 1 END) FROM audience a
        """, (*dates, period.start.isoformat(), period.timestamps()[0])).fetchone()
        return requests, active, new, returning, success, errors, no_reply, latency, maximum

    def popular(self, period, platform):
        where, params = scope(platform)
        return self.db.execute(f"""
            WITH audience AS (
                SELECT feature,platform,chat,SUM(requests) AS total FROM analytics_feature_day
                WHERE day>=? AND day<? {where} GROUP BY feature,platform,chat
            )
            SELECT feature,SUM(total),COUNT(*) FROM audience GROUP BY feature
        """, (*period.dates(), *params)).fetchall()

    def totals(self, platform, now):
        condition, args = scope(platform)
        total, = self.db.execute(f"SELECT COUNT(*) FROM bot_users WHERE 1 {condition}", args).fetchone()
        five, = self.db.execute(f"""
            SELECT COUNT(*) FROM analytics_account WHERE last_seen>=? {condition}
        """, (now.timestamp() - 300, *args)).fetchone()
        return total, five

    def coverage(self):
        return dict(self.db.execute("SELECT key,value FROM analytics_meta"))

    def timeline(self, period, platform, mode):
        where, params = scope(platform)
        # Deduplicate the same account across dates when grouping by hour or weekday.
        table, expression = {
            "days": ("analytics_user_day", "day"),
            "week": ("analytics_user_day", "(CAST(strftime('%w',day) AS INTEGER)+6)%7"),
            "hours": ("analytics_hour", "hour"),
        }[mode]
        rows = self.db.execute(f"""
            WITH audience AS (
                SELECT {expression} AS bucket,platform,chat,SUM(requests) AS total FROM {table}
                WHERE day>=? AND day<? {where} GROUP BY bucket,platform,chat
            )
            SELECT bucket,SUM(total),COUNT(*) FROM audience GROUP BY bucket ORDER BY bucket
        """, (*period.dates(), *params)).fetchall()
        return {key: (requests, active) for key, requests, active in rows}

    def health(self, period, platform, detail_since):
        where, params = scope(platform)
        start, stop = period.timestamps()
        if start < detail_since:
            return self.historical_percentiles(period, platform)
        conditions = f"received>=? AND received<? {where} AND state='success'"
        data = (max(start, detail_since), stop, *params)
        count, = self.db.execute(f"SELECT COUNT(*) FROM analytics_request WHERE {conditions}", data).fetchone()
        if not count:
            return None, None, None, False
        # Compute the median and nearest-rank percentiles without loading the history into Python.
        result = self.db.execute(f"""
            WITH ranked AS (
                SELECT finished-received AS duration,
                    ROW_NUMBER() OVER(ORDER BY finished-received) AS rank
                FROM analytics_request WHERE {conditions}
            )
            SELECT AVG(CASE WHEN rank IN (?,?) THEN duration END),
                   MAX(CASE WHEN rank=? THEN duration END),
                   MAX(CASE WHEN rank=? THEN duration END) FROM ranked
        """, (*data, (count + 1) // 2, count // 2 + 1, (95 * count + 99) // 100,
              (99 * count + 99) // 100)).fetchone()
        return *result, False

    def historical_percentiles(self, period, platform):
        where, params = scope(platform)
        result = self.db.execute(f"""
            WITH buckets AS (
                SELECT upper_ms,SUM(responses) count FROM analytics_latency
                WHERE day>=? AND day<? {where} GROUP BY upper_ms
            ), ranked AS (
                SELECT upper_ms,SUM(count) OVER(ORDER BY upper_ms) AS rank,SUM(count) OVER() AS total
                FROM buckets
            )
            SELECT (MIN(CASE WHEN rank >= (total+1)/2 THEN upper_ms END) +
                    MIN(CASE WHEN rank >= total/2+1 THEN upper_ms END)) / 2000.0,
                   MIN(CASE WHEN rank >= (95*total+99)/100 THEN upper_ms END) / 1000.0,
                   MIN(CASE WHEN rank >= (99*total+99)/100 THEN upper_ms END) / 1000.0
            FROM ranked
        """, (*period.dates(), *params)).fetchone()
        return *result, True

    def feed(self, period, platform, page, size, *, chat=None, feature=None, outcome=None,
             query=None, failures=False, group=None, now=None):
        where, params = scope(platform, "r.")
        conditions = [f"r.received>=? AND r.received<? {where}"]
        start, stop = period.timestamps()
        history_limit = DETAIL_DAYS if not failures else ERROR_DAYS
        if now is not None:
            start = max(start, now.timestamp() - history_limit * DAY)
        args = [start, stop, *params]
        if chat is not None:
            conditions.append("r.chat=?")
            args.append(chat)
        if feature:
            conditions.append("r.feature=?")
            args.append(feature)
        if outcome == "success":
            conditions.append("r.state='success'")
        if outcome == "error" or failures:
            conditions.append(f"r.state IN {ERROR_SQL}")
        if group is not None:
            error_platform, category, reason, state = group
            conditions.append("r.platform=? AND r.category IS ? AND r.reason IS ? AND r.state=?")
            args.extend((error_platform, category, reason, state))
        if query:
            condition, search_args = search_filter(query, "r.")
            conditions.append(condition)
            args.extend(search_args)
        return self.db.execute(f"""
            SELECT r.id,r.platform,r.chat,r.feature,r.received,r.state,r.first_launch,
                   r.category,r.reason,r.retries,r.finished,r.started,r.formed,a.name,u.username
            FROM analytics_request r LEFT JOIN bot_users u ON u.chat=r.chat AND u.platform=r.platform
            LEFT JOIN account_profiles a ON a.chat=r.chat
            WHERE {" AND ".join(conditions)}
            ORDER BY r.received DESC,r.id DESC LIMIT ? OFFSET ?
        """, (*args, size + 1, page * size)).fetchall()

    def errors(self, period, platform, page, size):
        where, params = scope(platform)
        return self.db.execute(f"""
            SELECT platform,category,reason,state,COUNT(*)
            FROM analytics_request WHERE received>=? AND received<? {where} AND state IN {ERROR_SQL}
            GROUP BY platform,category,reason,state ORDER BY COUNT(*) DESC,platform,category,reason,state
            LIMIT ? OFFSET ?
        """, (*period.timestamps(), *params, size + 1, page * size)).fetchall()

    def error(self, token, platform):
        where, params = scope(platform, "r.")
        return self.db.execute(f"""
            SELECT r.id,r.platform,r.chat,r.feature,r.received,r.state,r.first_launch,
                   r.category,r.reason,r.retries,r.finished,r.started,r.formed,a.name,u.username
            FROM analytics_request r LEFT JOIN bot_users u ON u.chat=r.chat AND u.platform=r.platform
            LEFT JOIN account_profiles a ON a.chat=r.chat
            WHERE r.id=? {where} AND r.state IN {ERROR_SQL}
        """, (token, *params)).fetchone()

    def attempts(self, token):
        return self.db.execute("""
            SELECT category,reason,COUNT(*) FROM analytics_attempt WHERE request_id=?
            GROUP BY category,reason ORDER BY COUNT(*) DESC,category,reason LIMIT 6
        """, (token,)).fetchall()

    def attempt_overview(self, period, platform):
        where, params = scope(platform, "r.")
        return self.db.execute(f"""
            SELECT a.category,COUNT(*),COUNT(CASE WHEN r.state='success' THEN 1 END)
            FROM analytics_attempt a JOIN analytics_request r ON r.id=a.request_id
            WHERE a.stamp>=? AND a.stamp<? {where} GROUP BY a.category ORDER BY COUNT(*) DESC
        """, (*period.timestamps(), *params)).fetchall()

    def users(self, platform, period, now, filters, order, page, size, *, chat=None, owners=(None, None)):
        from catalog import DEFAULT, GROUPS

        where, params = scope(platform, "u.")
        conditions = [f"1 {where}"]
        args = list(params)
        if chat is not None:
            conditions.append("u.chat=?")
            args.append(chat)
        if query := filters.get("search"):
            condition, search_args = search_filter(query, "u.")
            conditions.append(condition)
            args.extend(search_args)
        cohort = [key for key, group in GROUPS.items()
                  if all(filters.get(field, getattr(group, field)) == getattr(group, field)
                         for field in ("direction", "course", "form"))]
        if any(field in filters for field in ("direction", "course", "form")):
            if not cohort:
                return []
            conditions.append("p.cohort IN (" + ",".join("?" for _ in cohort) + ")")
            args.extend(cohort)
        subgroup = "COALESCE(s.subgroup,CASE WHEN p.cohort=? THEN old.subgroup END,1)"
        if filters.get("subgroup"):
            conditions.append(f"p.cohort IS NOT NULL AND {subgroup}=?")
            args.extend((DEFAULT.id, filters["subgroup"]))
        roles = "CASE WHEN u.chat IN (?,?) THEN 'owner' WHEN EXISTS(SELECT 1 FROM access_roles r WHERE r.chat=u.chat AND r.role='a') THEN 'a' WHEN EXISTS(SELECT 1 FROM access_roles r WHERE r.chat=u.chat AND r.role='t') THEN 't' WHEN EXISTS(SELECT 1 FROM access_roles r WHERE r.chat=u.chat AND r.role='s') THEN 's' WHEN p.cohort IS NOT NULL THEN 'student' ELSE 'guest' END"
        if filters.get("role"):
            conditions.append(f"({roles})=?")
            args.extend((*owners, filters["role"]))
        if filters.get("active"):
            conditions.append("""EXISTS(SELECT 1 FROM analytics_user_day d WHERE d.chat=u.chat
                AND d.platform=u.platform AND d.day>=? AND d.day<?)""")
            args.extend(period.dates())
        sorting = {"last": "c.last_seen", "requests": "period_requests",
                   "registered": "c.registered", "days": "c.active_days"}[order]
        codes = {g.id: g.code for g in GROUPS.values()}
        cohort_sql = "CASE p.cohort " + " ".join("WHEN ? THEN ?" for _ in codes) + " END"
        today = now.astimezone(MOSCOW).date().isoformat()
        return self.db.execute(f"""
            SELECT u.platform,u.chat,u.username,a.name,p.cohort, {subgroup}, {roles},
                   c.last_seen,c.registered,COALESCE(c.requests,0),COALESCE(c.errors,0),
                   COALESCE(c.active_days,0),c.legacy_score,COALESCE(d.requests,0),
                   COALESCE((SELECT SUM(requests) FROM analytics_user_day f
                       WHERE f.platform=u.platform AND f.chat=u.chat AND f.day>=? AND f.day<?),0) AS period_requests
            FROM bot_users u LEFT JOIN analytics_account c ON c.chat=u.chat AND c.platform=u.platform
            LEFT JOIN profiles p ON p.chat=u.chat LEFT JOIN account_profiles a ON a.chat=u.chat
            LEFT JOIN subgroups old ON old.chat=u.chat
            LEFT JOIN cohort_subgroups s ON s.chat=u.chat AND s.cohort={cohort_sql}
            LEFT JOIN analytics_user_day d ON d.platform=u.platform AND d.chat=u.chat AND d.day=?
            WHERE {" AND ".join(conditions)} ORDER BY {sorting} DESC,u.platform,u.chat LIMIT ? OFFSET ?
        """, (DEFAULT.id, *owners, *period.dates(), *(item for pair in codes.items() for item in pair),
              today, *args, size + 1, page * size)).fetchall()

    def user_totals(self, platform, chat, today):
        return self.db.execute("""
            SELECT COALESCE(SUM(CASE WHEN day>=? THEN requests ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN day>=? THEN requests ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN day>=? THEN requests ELSE 0 END),0)
            FROM analytics_user_day WHERE platform=? AND chat=? AND day<=?
        """, (today.isoformat(), (today - timedelta(days=6)).isoformat(),
              (today - timedelta(days=29)).isoformat(), platform, chat, today.isoformat())).fetchone()


def search_filter(query, alias):
    term = query.strip().casefold()
    term = term.removeprefix("https://").removeprefix("http://")
    is_handle = term.startswith(("@", "t.me/"))
    is_vk = term.startswith("vk.com/")
    term = term.lstrip("@").removeprefix("t.me/").removeprefix("vk.com/").rstrip("/")
    if not is_handle and term.startswith("id") and term[2:].isdecimal():
        number = int(term[2:])
        if 0 < number < 2_000_000_000:
            return f"{alias}chat=?", (number + (1 << 60),)
    if not (is_handle or is_vk) and term.isdecimal():
        number = int(term)
        if 0 < number < 2_000_000_000:
            return f"{alias}chat IN (?,?)", (number, number + (1 << 60))
        if 0 < number < 1 << 63:
            return f"{alias}chat=?", (number,)
    if not term:
        return "0", ()
    return """(instr(analytics_fold(COALESCE(a.name,'')),?)>0 OR
               instr(analytics_fold(COALESCE(u.username,'')),?)>0 OR
               instr(analytics_fold(COALESCE(a.screen_name,'')),?)>0)""", (term, term, term)
