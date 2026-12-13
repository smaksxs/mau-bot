"""One application, one schedule updater and backup timer, isolated API workers."""

from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime
import json
import os
import re
import signal
from pathlib import Path
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep, time

from access_policy import delivery_scope, queued_access_allowed
from analytics import Analytics, JOURNAL_SCHEMA, feature_id, journal, request_id
from backup import (backup_before_platform_migration, backup_before_activity_migration,
                    backup_before_migration, backup_if_due, run_backups)
from bot import (COMMANDS, Bot, button, clear_group_commands, handle_update, menu_markup, send_personal_message,
                 send_replies, short_day)
from catalog import DATA
from dialogs import Dialogs
from platform_control import flag
from notifications import NOTIFICATION_ATTEMPTS, NOTIFICATION_TTL, Notifications
from message_format import prefixed_slice
from schedule import Mau
from sync import MOSCOW, ScheduleStore, run_sync
from teacher_schedule import TeacherIndex
from transport import Telegram, TransportError, transport_failure, watch_new_send, watch_retries
from vk import VK, VKSendUnconfirmed


class Database(sqlite3.Connection):
    """Existing service transactions join the incoming event's outer transaction."""

    in_event = False

    def execute(self, sql, *args):
        if self.in_event and sql.strip().upper() == "BEGIN IMMEDIATE":
            return super().execute("SELECT 1")
        return super().execute(sql, *args)

    def __exit__(self, *exc):
        if not self.in_event:
            return super().__exit__(*exc)
        return False

    @contextmanager
    def event(self):
        with self:
            self.execute("BEGIN IMMEDIATE")
            self.in_event = True
            try:
                yield
            finally:
                self.in_event = False


def connect(path):
    return sqlite3.connect(path, timeout=30, factory=Database)


def initialize(path):
    with closing(connect(path)) as db:
        # WAL lets the analytics reader and writer coexist with the two platform workers.
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError as error:
            print(f"SQLite journal: {getattr(error, 'sqlite_errorname', type(error).__name__)}", flush=True)
        Bot(Mau(ScheduleStore(db)), db)
        db.execute("""
            CREATE TABLE IF NOT EXISTS ui_delivery (
                id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL,
                method TEXT NOT NULL, params TEXT NOT NULL)
        """)
        with db.event():
            Notifications(db).migrate_delivery()
            db.execute(JOURNAL_SCHEMA)
            db.execute("""CREATE TABLE IF NOT EXISTS incoming_event (
                id INTEGER PRIMARY KEY, platform TEXT NOT NULL, event TEXT NOT NULL, chat INTEGER,
                payload TEXT NOT NULL, received REAL NOT NULL, ready_at REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(platform,event))""")
            db.execute("CREATE INDEX IF NOT EXISTS incoming_chat ON incoming_event(platform,chat,id)")
            db.execute("""CREATE TABLE IF NOT EXISTS platform_health (
                platform TEXT PRIMARY KEY, last_poll REAL NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS delivery_outcome (
                platform TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL,
                count INTEGER NOT NULL, PRIMARY KEY(platform,kind,state,reason))""")
            fields = {row[1] for row in db.execute("PRAGMA table_info(ui_delivery)")}
            for name, definition in (
                ("chat", "INTEGER"), ("queued_at", "REAL NOT NULL DEFAULT 0"),
                ("ready_at", "REAL NOT NULL DEFAULT 0"), ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("in_flight", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in fields:
                    db.execute(f"ALTER TABLE ui_delivery ADD COLUMN {name} {definition}")
            db.execute("""UPDATE ui_delivery SET queued_at=?,
                chat=COALESCE(json_extract(params,'$.chat_id'), json_extract(params,'$.chat'),
                              json_extract(params,'$.query.from.id')) WHERE queued_at=0""", (time(),))
            db.execute("CREATE INDEX IF NOT EXISTS ui_platform ON ui_delivery(platform,id)")
            db.execute("CREATE INDEX IF NOT EXISTS ui_chat_order ON ui_delivery(platform,chat,id)")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='analytics_attempt'").fetchone():
                if db.execute("INSERT OR IGNORE INTO bot_settings VALUES ('vk_recheck_unconfirmed_v1',1)").rowcount:
                    db.execute("""UPDATE ui_delivery SET ready_at=0
                        WHERE platform='vk' AND method='sendMessage' AND attempts>0 AND EXISTS (
                            SELECT 1 FROM analytics_attempt a
                            WHERE a.request_id=json_extract(ui_delivery.params,'$._request')
                              AND a.category='vk_api' AND a.reason='invalid_response'
                        )""")


def update_action(update, prompt=None):
    query = update.get("callback_query")
    if query is not None:
        action = query.get("data", "").partition(":")[0]
        return feature_id(action, query["data"].partition(":")[2]) if "data" in query else "callback"
    text = update.get("message", {}).get("text", "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
    if command in ("/start", "!say"):
        return "start" if command == "/start" else "personal"
    if prompt:
        kind, value = prompt[1:3]
        if kind == "date_text":
            return feature_id(value.partition(":")[0])
        return feature_id(kind)
    if command in ("/menu", "Меню"):
        return "menu"
    if text in ("Начать", "начать"):
        return "start"
    if re.fullmatch(r"\d[\d.-]*", text) or (command == "/date" and text != command):
        return "date"
    return feature_id(COMMANDS.get(text) or COMMANDS.get(command, "message"))


class PendingReplies:
    """Persist API writes in the same commit as the mutation and receipt."""

    def __init__(self, api, db, verified, action="message", chat=None, token=None):
        self.chat = chat
        self.action = action
        self.token = token
        self.required = 0
        self.expects_reply = False
        self.api, self.db, self.verified = api, db, verified
        self.label, self.user_hint = api.label, api.user_hint

    def resolve_profile(self, text):
        return self.verified.get(text)

    def call(self, method, **params):
        if method == "getChat":
            return self.verified.get(params["chat_id"], {})
        if method in ("sendMessage", "editMessageText"):
            params["_access"] = delivery_scope(self.db, self.api.platform, params.get("chat_id"), self.action)
        params["_action"] = self.action
        if method != "answerCallbackQuery":
            self.required += 1
            if self.token:
                params["_request"] = self.token
        row = self.db.execute(
            "INSERT INTO ui_delivery(platform,method,params,chat,queued_at) VALUES(?,?,?,?,?)",
            (self.api.platform, method, json.dumps(params, ensure_ascii=False),
             params.get("chat_id", params.get("chat", self.chat)), time()),
        )
        return {"message_id": -row.lastrowid}


def process(api, bot, key, update, analytics=None, received_at=None, *, final_attempt=True):
    db = bot.db
    msg = update.get("message", {})
    chat = msg.get("chat", {}).get("id")
    query = update.get("callback_query", {})
    context = query.get("message", {}) if query else msg
    actor = query.get("from", {}) if query else msg.get("from", {})
    channel = context.get("chat", {})
    channel_id = channel.get("id")
    private = channel.get("type") == "private" and type(channel_id) is int and actor.get("id") == channel_id
    token = request_id(api.platform, key) if analytics is not None and private else None
    events = []
    def emit(*event):
        events.append(event)

    stamp = received_at if received_at is not None else time()
    if db.execute("SELECT 1 FROM received_events WHERE platform=? AND event=?", (api.platform, key)).fetchone():
        return
    pending = bot.prompts.get(chat)
    feature = update_action(update, pending)
    if token:
        emit("receive", token, api.platform, channel_id, feature, stamp)
    if private and not bot.allow_request(channel_id, datetime.now(MOSCOW)):
        if token:
            emit("finish", token, "processing_error", "local_limit", None, time())
        with db:
            db.execute("INSERT OR IGNORE INTO received_events(platform,event) VALUES(?,?)", (api.platform, key))
            journal(db, events)
        return
    if token:
        emit("handle", token, time())
    output = PendingReplies(api, db, {}, feature, channel_id, token)
    try:
        bot.students.new_account = False
        bot.analytics_failure = None
        def formed():
            new = bot.students.new_account
            error = bot.analytics_failure
            error = error or ("response_missing" if output.expects_reply and not output.required else None)
            emit("form", token, output.required, new, time(), error)
            journal(db, events)

        process_event(api, bot, key, update, msg, chat, pending, output, formed if token else None)
    except Exception as exc:
        if token and final_attempt:
            if isinstance(exc, sqlite3.Error):
                category, code = "database", getattr(exc, "sqlite_errorname", None)
            elif isinstance(exc, TransportError):
                _, category, code = transport_failure(api.platform, exc)
            else:
                category, code = "handler", type(exc).__name__[:64]
            emit("finish", token, "processing_error", category, code, time())
            with db:
                journal(db, events)
        raise


def process_event(api, bot, key, update, msg, chat, pending, output, formed=None):
    db = bot.db
    verified = {}
    if (msg and pending and pending[1] == "radd" and msg.get("chat", {}).get("type") == "private"
            and chat == msg.get("from", {}).get("id") and bot.is_admin(msg["from"], msg["chat"])):
        entered = msg.get("text", "").strip()
        try:
            if api.platform == "vk":
                candidate = api.resolve_profile(entered)
                if candidate is not None and db.execute(
                    "SELECT 1 FROM bot_users WHERE platform='vk' AND chat=?", (candidate,)
                ).fetchone():
                    verified[entered] = candidate
            else:
                candidate = bot.students.known_chat(entered.lstrip("@").casefold())
                if candidate is not None:
                    verified[candidate] = api.call("getChat", chat_id=candidate)
        except TransportError:
            pass
    with db.event():
        claimed = db.execute(
            "INSERT OR IGNORE INTO received_events(platform,event) VALUES(?,?)", (api.platform, key)
        ).rowcount
        if not claimed:
            return
        output.verified = verified
        query = update.get("callback_query", {})
        if api.platform == "vk" and query.get("data", "").startswith("vkpage:"):
            bot.prompts.pop(query["from"]["id"], None)
            output.call("vkPage", query=query)
        elif (
            msg.get("text", "").split(maxsplit=1)[:1] == ["!say"]
            and msg.get("chat", {}).get("type") == "private"
            and chat == msg.get("from", {}).get("id")
        ):
            user = msg["from"]
            now = datetime.now(MOSCOW)
            bot.students.observe(chat, user, now)
            argument = msg["text"].lstrip()[4:].strip()
            output.call(
                "personal",
                chat=chat,
                admin=bot.is_admin(user, msg["chat"]),
                sender=user.get("username"),
                argument=argument,
                entities=prefixed_slice(msg["text"], argument, msg.get("entities")),
            )
        else:
            handle_update(output, bot, update)
        if formed:
            formed()
    return True


def next_reply(db, platform):
    return db.execute("""
        SELECT q.id,q.method,q.params,q.attempts,q.queued_at,q.in_flight FROM ui_delivery q
        WHERE q.platform=? AND q.ready_at<=? AND (q.method='answerCallbackQuery' OR NOT EXISTS (
            SELECT 1 FROM ui_delivery earlier WHERE earlier.platform=q.platform
            AND earlier.chat IS q.chat AND earlier.id<q.id AND earlier.method!='answerCallbackQuery'
        ))
        ORDER BY q.id LIMIT 1
    """, (platform, time())).fetchone()


def retryable(error):
    return error.code not in (400, 403, "VK API 100", "Слишком длинные данные кнопки",
                              "Клавиатура страницы превышает лимит ВКонтакте")


def send_outbox_reply(api, bot, key, method, params, action, token, emit):
    if method in ("sendMessage", "editMessageText"):
        required = params.pop("_access", None)
        if not queued_access_allowed(bot, params.get("chat_id"), required):
            params = {name: params[name] for name in ("chat_id", "message_id") if name in params}
            params["text"] = "Открой меню заново, чтобы получить актуальный ответ."
            params["reply_markup"] = menu_markup()
    if method == "vkPage":
        api.menu_page(params["query"])
        return False
    if method == "personal":
        chat = params["chat"]
        user = {"id": chat, "username": params["sender"]}
        is_admin = params["admin"] and bot.is_admin(user, {"id": chat, "type": "private"})

        def personal_failure(error):
            if emit:
                emit("attempt", token, *transport_failure(api.platform, error), time())

        replies = send_personal_message(api, bot, chat, datetime.now(MOSCOW),
                                        is_admin, params["argument"], params["sender"],
                                        entities=params.get("entities", ()), delivery_error=personal_failure)
        with bot.db:
            bot.db.execute("DELETE FROM ui_delivery WHERE id=?", (key,))
            send_replies(PendingReplies(api, bot.db, {}, action, token=token), chat, replies)
        return True
    if method in ("sendMessage", "editMessageText") and api.platform == "telegram":
        params["retry"] = False
    if method == "sendMessage" and api.platform == "vk":
        params["random_id"] = key % 2147483646 + 1
    result = api.call(method, **params)
    chat = params.get("chat_id")
    pending = bot.prompts.get(chat) if chat is not None else None
    if pending and isinstance(result, dict) and "message_id" in result:
        expected = -key if method == "sendMessage" else params.get("message_id")
        if pending[0] == expected:
            bot.prompts[chat] = (result["message_id"], *pending[1:])
    return False


def outcome_count(db, platform, kind, state, reason=None):
    db.execute("""INSERT INTO delivery_outcome VALUES(?,?,?,?,1)
        ON CONFLICT(platform,kind,state,reason) DO UPDATE SET count=count+1""",
               (platform, kind, state, reason or ""))


def flush(api, bot, metrics=None, analytics=None, stop=None, *, budget=1.0):
    metrics = metrics if metrics is not None else Counter()
    db = bot.db
    deadline = monotonic() + budget
    for _ in range(32):
        if (stop is not None and stop.is_set()) or monotonic() >= deadline:
            break
        row = next_reply(db, api.platform)
        if row is None:
            break
        key, method, raw, attempts, queued_at, in_flight = row
        token = None
        events = []
        is_new_send = False
        kind = "ack" if method == "answerCallbackQuery" else "reply"

        def emit(*event):
            events.append(event)

        def adapter_retry(error):
            _, category, code = transport_failure(api.platform, error)
            emit("retry", token, 1, category, code, time())

        def mark_new_send():
            nonlocal is_new_send
            if not is_new_send:
                with db:
                    db.execute("UPDATE ui_delivery SET in_flight=1 WHERE id=?", (key,))
                is_new_send = True

        try:
            params = json.loads(raw)
            action = params.pop("_action", "message")
            token = params.pop("_request", None)
            observe = emit if analytics is not None and token else None
            if in_flight:
                outcome = ("unknown", "restart", "in_flight")
            elif time() - queued_at > 3600:
                metrics["expired"] += 1
                outcome = ("timeout", "timeout", None)
            else:
                if observe:
                    emit("sending", token, time())
                    if attempts:
                        emit("retry", token, 1, None, None, time())
                if api.platform == "telegram" and method == "sendMessage":
                    mark_new_send()
                with (watch_new_send(mark_new_send if api.platform == "telegram" else None),
                      watch_retries(adapter_retry if observe else None)):
                    replaced = send_outbox_reply(api, bot, key, method, params, action, token, observe)
                metrics["delivered"] += 1
                if attempts:
                    metrics["recovered"] += 1
                if replaced:
                    with db:
                        journal(db, events)
                    continue
                outcome = ("success", None, None)
        except TransportError as error:
            outcome = transport_failure(api.platform, error)
            metrics["errors"] += 1
            ambiguous = is_new_send and outcome[0] == "unknown"
            max_attempts = 3 if isinstance(error, VKSendUnconfirmed) else 8
            if kind != "ack" and not ambiguous and attempts + 1 < max_attempts and retryable(error):
                delay = max(error.retry_after, min(300, 2 ** (attempts + 1)))
                with db:
                    db.execute("""UPDATE ui_delivery SET ready_at=?,attempts=attempts+1,in_flight=0 WHERE id=?""",
                               (time() + delay, key))
                    if observe:
                        emit("defer", token, *outcome, time())
                        journal(db, events)
                    outcome_count(db, api.platform, kind, "deferred", outcome[2])
                metrics["deferred"] += 1
                continue
            metrics["dropped"] += 1
        except sqlite3.Error:
            raise
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            outcome = ("unknown" if is_new_send else "processing_error", "handler", type(error).__name__)
        with db:
            if db.execute("DELETE FROM ui_delivery WHERE id=?", (key,)).rowcount:
                if token and analytics is not None:
                    emit("result", token, *outcome, time())
                    journal(db, events)
                state = "recovered" if attempts and outcome[0] == "success" else outcome[0]
                outcome_count(db, api.platform, kind, state, outcome[2])
    return db.execute("SELECT 1 FROM ui_delivery WHERE platform=? LIMIT 1", (api.platform,)).fetchone() is not None


def log_delivery_metrics(db, platform, metrics):
    count, oldest = db.execute("SELECT COUNT(*),MIN(queued_at) FROM ui_delivery WHERE platform=?",
                               (platform,)).fetchone()
    if count or metrics["errors"] or metrics["recovered"] or metrics["expired"]:
        print(f"[{platform}] ответы: ожидают={count}, возраст_старейшего_сек={int(time()-oldest) if oldest else 0}, "
              f"доставлено={metrics['delivered']}, ошибки={metrics['errors']}, отложено={metrics['deferred']}, "
              f"доставлено_после_повтора={metrics['recovered']}, пропущено={metrics['dropped']}, "
              f"истекло={metrics['expired']}", flush=True)
    metrics.clear()


def transport(platform, db):
    if platform == "vk":
        return VK(os.environ["VK_GROUP_TOKEN"], os.environ["VK_GROUP_ID"], db)
    return Telegram(os.environ["TELEGRAM_BOT_TOKEN"])


def save_poll(db, platform, events, position, received_at):
    """The remote cursor is acknowledged only after every accepted event is durable."""
    with db:
        for key, update in events:
            query = update.get("callback_query", {})
            message = query.get("message", {}) if query else update.get("message", {})
            chat = message.get("chat", {}).get("id")
            db.execute("""INSERT OR IGNORE INTO incoming_event(platform,event,chat,payload,received)
                SELECT ?,?,?,?,? WHERE NOT EXISTS (
                    SELECT 1 FROM received_events WHERE platform=? AND event=?)""",
                       (platform, key, chat, json.dumps(update, ensure_ascii=False), received_at, platform, key))
        db.execute("INSERT OR REPLACE INTO platform_cursor VALUES(?,?)", (platform, position or ""))
        db.execute("INSERT OR REPLACE INTO platform_health VALUES(?,?)", (platform, received_at))


def finish_input(db, platform, key, row_id, state, reason):
    db.execute("INSERT OR IGNORE INTO received_events(platform,event) VALUES(?,?)", (platform, key))
    db.execute("DELETE FROM incoming_event WHERE id=?", (row_id,))
    outcome_count(db, platform, "input", state, reason)


def drain_inbox(api, bot, analytics=None, stop=None, *, budget=1.0):
    db = bot.db
    deadline = monotonic() + budget
    for _ in range(32):
        if (stop is not None and stop.is_set()) or monotonic() >= deadline:
            break
        row = db.execute("""SELECT id,event,payload,received,attempts FROM incoming_event e
            WHERE platform=? AND ready_at<=? AND NOT EXISTS (
                SELECT 1 FROM incoming_event p WHERE p.platform=e.platform AND p.chat IS e.chat AND p.id<e.id)
            ORDER BY id LIMIT 1""", (api.platform, time())).fetchone()
        if row is None:
            break
        row_id, key, payload, received, attempts = row
        if time() - received >= 86400:
            with db:
                finish_input(db, api.platform, key, row_id, "expired", "age")
            continue
        try:
            process(api, bot, key, json.loads(payload), analytics, received, final_attempt=attempts>=2)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", 0) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                break
            raise
        except Exception as error:
            with db:
                if attempts < 2:
                    db.execute("UPDATE incoming_event SET attempts=attempts+1,ready_at=? WHERE id=?",
                               (time() + 2 ** (attempts + 1), row_id))
                else:
                    # Only the failure class survives, along with the ordinary deduplication receipt.
                    finish_input(db, api.platform, key, row_id, "quarantined", type(error).__name__)
            continue
        with db:
            db.execute("DELETE FROM incoming_event WHERE id=?", (row_id,))


def pause(stop, seconds):
    if stop is None:
        sleep(seconds)
    else:
        stop.wait(seconds)


def poll_worker(path, platform, teacher_index=None, analytics=None, stop=None):
    with closing(connect(path)) as db:
        api = transport(platform, db)
        bot = Bot(Mau(ScheduleStore(db)), db, platform, teacher_index=teacher_index)
        if platform == "telegram":
            try:
                clear_group_commands(api)
            except TransportError as error:
                print(f"[telegram] Настройка команд: {transport_failure(platform, error)[1:]}", flush=True)
        metrics = Counter()
        last_metrics = 0
        next_poll = 0
        while stop is None or not stop.is_set():
            if flag(path.parent, platform).exists():
                pause(stop, 1)
                continue
            drain_inbox(api, bot, analytics, stop)
            backlog = flush(api, bot, metrics, analytics, stop)
            if stop is not None and stop.is_set():
                return
            if time() - last_metrics >= 60:
                log_delivery_metrics(db, platform, metrics)
                with db:
                    Dialogs.prune(db)
                    db.execute("DELETE FROM received_events WHERE platform=? AND created < unixepoch()-2592000",
                               (platform,))
                last_metrics = time()
            count, = db.execute("SELECT COUNT(*) FROM incoming_event WHERE platform=?", (platform,)).fetchone()
            if count >= 128 or next_poll > monotonic():
                pause(stop, 0.1 if count else min(1, max(0, next_poll-monotonic())))
                continue
            api.poll_wait = 1 if count or backlog else 25
            row = db.execute("SELECT position FROM platform_cursor WHERE platform=?", (platform,)).fetchone()
            try:
                events, position = api.poll(row[0] if row else None)
                save_poll(db, platform, events, position, time())
            except TransportError as error:
                print(f"[{platform}] Опрос API: {transport_failure(platform, error)[1:]}", flush=True)
                next_poll = monotonic() + max(5, error.retry_after)


def deliver_notifications(api, queue, stop=None):
    db = queue.database
    for key, chat, body, entities, attempts, queued_at, in_flight, notice in queue.ready(time(), api.platform, for_delivery=True):
        if stop is not None and stop.is_set():
            break
        if in_flight:
            state, reason = "unknown", "in_flight"
        elif time() - queued_at >= NOTIFICATION_TTL:
            state, reason = "timeout", "age"
        else:
            opts = {"random_id": -(1 + key % 2147483646)} if api.platform == "vk" else {"retry": False}
            try:
                keyboard = menu_markup()
                if notice:
                    dates = queue.notice_dates(chat, notice)
                    if not dates:
                        queue.remove(key)
                        continue
                    keyboard["inline_keyboard"][:0] = [
                        [button("📅 " + short_day(date.fromisoformat(day)), "date:" + day) for day in dates],
                        [button("🔔 Изменения", "changes")],
                    ]
                if entities:
                    opts["entities"] = json.loads(entities)
                if api.platform == "telegram":
                    with db:
                        db.execute("UPDATE notification_outbox SET in_flight=1 WHERE id=?", (key,))
                api.call("sendMessage", chat_id=chat, text=body, reply_markup=keyboard,
                         link_preview_options={"is_disabled": True}, **opts)
                state, reason = ("recovered" if attempts else "success"), None
            except TransportError as error:
                state, _, reason = transport_failure(api.platform, error)
                ambiguous = api.platform == "telegram" and state == "unknown"
                if not ambiguous and retryable(error) and attempts+1 < NOTIFICATION_ATTEMPTS:
                    delay = max(error.retry_after, min(300, 10 * 2 ** attempts))
                    with db.event():
                        queue.retry(key, time() + delay)
                        outcome_count(db, api.platform, "notification", "deferred", reason)
                    if error.code == 429:
                        return max(1, min(error.retry_after, NOTIFICATION_TTL))
                    continue
            except (TypeError, ValueError, KeyError) as error:
                state, reason = "processing_error", type(error).__name__
        with db.event():
            queue.remove(key)
            outcome_count(db, api.platform, "notification", state, reason)
    return 1


def deliveries(path, platform, stop=None):
    with closing(connect(path)) as db:
        api = transport(platform, db)
        queue = Notifications(db)
        while stop is None or not stop.is_set():
            if flag(path.parent, platform).exists():
                pause(stop, 1)
                continue
            delay = deliver_notifications(api, queue, stop)
            if platform == "vk" and (stop is None or not stop.is_set()):
                api.refresh_profiles()
            pause(stop, delay)


def supervise(name, target, args, stop):
    while not stop.is_set():
        try:
            target(*args)
        except Exception as error:
            # URLs in low-level exceptions can contain API credentials.
            print(f"[{name}] {type(error).__name__}; повтор через 5 секунд", flush=True)
        stop.wait(5)


def run():
    path = Path(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or DATA) / "preferences.sqlite3"
    enabled = [
        p
        for p, default in (("telegram", "1"), ("vk", "0"))
        if os.getenv(p.upper() + "_ENABLED", default).lower() in ("1", "true", "yes", "on")
    ]
    if not enabled:
        raise SystemExit("Включи TELEGRAM_ENABLED или VK_ENABLED.")
    if "telegram" in enabled and not os.getenv("TELEGRAM_BOT_TOKEN") and os.isatty(0):
        from getpass import getpass

        os.environ["TELEGRAM_BOT_TOKEN"] = getpass("Токен Telegram: ").strip()
    if os.getenv("RAILWAY_ENVIRONMENT_ID") and not path.is_file() and os.getenv("ALLOW_NEW_DATABASE") != "1":
        raise SystemExit(f"Рабочая база отсутствует по пути {path}. Проверь подключение тома.")
    # Same-volume instance guard on Linux, including Railway rolling replacement.
    with (path.parent / ".mau-process.lock").open("a") as instance:
        if os.name == "posix":
            import fcntl

            fcntl.flock(instance, fcntl.LOCK_EX)
        backup_before_migration(path, "approved-release", lambda db: db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='edit_cards'").fetchone())
        snapshot = backup_before_platform_migration(path)
        if snapshot:
            print(f"Копия перед миграцией: {snapshot}", flush=True)
        backup_if_due(path, datetime.now(MOSCOW))
        activity_backup = backup_before_activity_migration(path)
        if activity_backup:
            print(f"Копия перед миграцией активности: {activity_backup.name}", flush=True)
        queue_backup = backup_before_migration(path, "delivery", lambda db:
            "ready_at" in {row[1] for row in db.execute("PRAGMA table_info(ui_delivery)")})
        if queue_backup:
            print(f"Копия перед миграцией очереди: {queue_backup.name}", flush=True)
        change_backup = backup_before_migration(path, "schedule-notices", lambda db:
            "schedule_notice" in {row[1] for row in db.execute("PRAGMA table_info(notification_outbox)")})
        if change_backup:
            print("Проверена копия перед обновлением уведомлений", flush=True)
        initialize(path)
        stop = Event()
        analytics = Analytics(path)
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        teacher_index = TeacherIndex()
        from service_health import run_monitor
        retry_after = {}
        tasks = [("monitor", run_monitor, (path, enabled, stop, retry_after)), ("backup", run_backups, (path, stop)),
                 ("schedule", run_sync, (path, teacher_index, stop, retry_after))]
        for platform in enabled:
            tasks.extend(
                [
                    (platform, poll_worker, (path, platform, teacher_index, analytics, stop)),
                    (platform + "-delivery", deliveries, (path, platform, stop)),
                ]
            )
        workers = []
        for name, target, args in tasks:
            worker = Thread(target=supervise, args=(name, target, args, stop), name=name, daemon=True)
            worker.start()
            workers.append(worker)
        print("Платформы: " + ", ".join(enabled) + ". Планировщик: каждый час в :00 МСК.", flush=True)
        stop.wait()
        for worker in workers:
            worker.join(timeout=10)
        analytics.close()
