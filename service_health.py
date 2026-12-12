"""Health of a polling worker; incident and recovery notifications contain technical labels only."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from time import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from analytics import platform_health
from backup_export import valid_copy
from sync import catalog_sources, MOSCOW


def health_lines(db, platform):
    metrics = platform_health(db, platform)
    age = metrics["poll_age_seconds"]
    return (f"{platform} · опрос " + (f"{int(age)} с назад" if age is not None else "ожидается")
            + f" · ответов в очереди {metrics['waiting_replies']}"
            + f" · возраст старейшего {int(metrics['oldest_reply_seconds'])} с"
            + f" · уведомлений {metrics['waiting_notifications']}")


def conditions(db, directory, platforms, stamp, started):
    issues = set()
    for platform in platforms:
        metrics = platform_health(db, platform, stamp)
        age = metrics["poll_age_seconds"]
        if (stamp-started if age is None else age) > 180:
            issues.add(f"{platform}.poll")
        if metrics["oldest_reply_seconds"] > 180:
            issues.add(f"{platform}.replies")
        if metrics["oldest_notification_seconds"] > 1800:
            issues.add(f"{platform}.notifications")
    backups = list((directory / "backups").glob("preferences-????-??-??.sqlite3.gz"))
    flag = directory / "backups" / "repair.flag"
    if flag.is_file() and stamp - flag.stat().st_mtime < 3600:
        issues.add("backup.repair")
    if backups:
        newest = max(backups)
        if stamp - newest.stat().st_mtime > 26 * 3600 or not valid_copy(newest):
            issues.add("backup.local")
        if (os.getenv("BACKUP_REMOTE") and stamp - max(started, newest.stat().st_mtime) > 600
                and not newest.with_suffix(newest.suffix + ".exported").exists()):
            issues.add("backup.external")
    elif stamp - started > 300:
        issues.add("backup.local")
    if db.execute("SELECT 1 FROM schedule_source_state WHERE error IN ('coverage_loss','empty_source') LIMIT 1").fetchone():
        issues.add("schedule.coverage")
    last_checks = dict(db.execute("SELECT share,checked_at FROM schedule_source_state"))
    if any((stamp - datetime.fromisoformat(last_checks[k]).timestamp() > 14*3600
            if last_checks.get(k) else stamp-started > 3600) for k in catalog_sources()):
        issues.add("schedule.stale")
    return issues


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver(url, name, state, stamp):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Monitor endpoint requires HTTPS")
    payload = json.dumps(dict(service="schedule-bot", check=name, state=state,
                              time=datetime.fromtimestamp(stamp, MOSCOW).isoformat())).encode()
    req = Request(url, payload, headers={"Content-Type": "application/json"}, method="POST")
    with build_opener(NoRedirect).open(req, timeout=8) as response:
        if not 200 <= response.status < 300:
            raise OSError("Monitor endpoint rejected event")


RECIPIENT_FILE = Path(__file__).resolve().parent / "sources" / "monitor-recipient.txt"


def private_id(value):
    if (not value or not value.isascii() or not value.isdecimal() or value.startswith("0")
            or len(value) > 16 or int(value) >= 1 << 52):
        raise ValueError("Expected one private Telegram ID")
    return int(value)


def monitor_route():
    """Use one personal recipient. A private build cannot be redirected by an environment override."""
    token = os.getenv("MONITOR_TELEGRAM_TOKEN", "").strip()
    configured = os.getenv("MONITOR_TELEGRAM_CHAT", "").strip()
    try:
        recipient = private_id(RECIPIENT_FILE.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        if not (token or configured):
            return os.getenv("MONITOR_WEBHOOK_URL") or None, None, None
        recipient = private_id(configured)
    if configured and private_id(configured) != recipient:
        raise ValueError("Conflicting monitor recipient")
    if not token:
        return None, None, None
    if token == os.getenv("TELEGRAM_BOT_TOKEN", "").strip():
        raise ValueError("Use a separate monitoring bot")
    return None, token, recipient


ALERTS = {
    "backup.local": "Локальная резервная копия отсутствует, повреждена или устарела",
    "backup.external": "Выгрузка резервной копии в облако не подтверждена",
    "backup.repair": "Обнаружена ошибка чтения копии, запущена её замена",
    "schedule.coverage": "Расписание неполное. Нужна проверка источника",
    "schedule.stale": "Расписание давно не обновлялось",
}
for platform, title in (("telegram", "Telegram"), ("vk", "ВКонтакте")):
    ALERTS.update({
        f"{platform}.poll": f"{title} · нет успешного опроса более 3 минут",
        f"{platform}.replies": f"{title} · ответ ожидает отправки более 3 минут",
        f"{platform}.notifications": f"{title} · уведомление ожидает отправки более 30 минут",
    })


def telegram_alert(token, chat, name, state, stamp):
    if not token or type(chat) is not int or not 0 < chat < (1 << 52):
        raise ValueError("Check monitor configuration")
    status = "🔴 Сбой" if state == "open" else "🟢 Восстановлено"
    when = datetime.fromtimestamp(stamp, MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    description = ALERTS.get(name, "Проверка работы сервиса")
    if state == "test":
        status = "✅ Проверка связи"
        description = "Личные оповещения подключены. Это тестовое сообщение."
    elif state == "resolved":
        description = "Завершён инцидент — " + description
    text = f"{status} · Расписание МАУ\n{description}\n{when}"
    data = json.dumps({"chat_id": chat, "text": text, "protect_content": True}).encode()
    request = Request(f"https://api.telegram.org/bot{token}/sendMessage", data,
                      headers={"Content-Type": "application/json"}, method="POST")
    with build_opener(NoRedirect).open(request, timeout=8) as response:
        payload = json.loads(response.read(65536))
        result = payload.get("result") if isinstance(payload, dict) else None
        target = result.get("chat") if isinstance(result, dict) else None
        if (not isinstance(target, dict) or target.get("type") != "private"
                or target.get("id") != chat or not payload.get("ok")):
            raise OSError("Notification not confirmed")


def notify(url, token, chat, name, state, stamp):
    if token:
        telegram_alert(token, chat, name, state, stamp)
    elif url:
        deliver(url, name, state, stamp)
    else:
        raise ValueError("No monitoring destination")


def test_notification_once(directory, token, chat):
    if os.getenv("MONITOR_TEST_ONCE") != "1" or not token or not chat:
        return
    try:
        # Claim before sending so a restart or ambiguous timeout cannot duplicate the test.
        (directory / ".monitor-test-claimed").touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return
    except OSError:
        print("Не удалось зарегистрировать тест оповещений", flush=True)
        return
    try:
        telegram_alert(token, chat, "test", "test", time())
        print("Тест оповещений подтверждён Telegram в личном чате", flush=True)
    except (OSError, ValueError) as exc:
        print(f"Тест оповещений не подтверждён ({type(exc).__name__})", flush=True)


def run_monitor(path, platforms, stop):
    started = time()
    try:
        url, token, chat = monitor_route()
    except (ValueError, OSError):
        print("Оповещения выключены. Проверьте адресата и отдельный токен мониторинга.", flush=True)
        url = token = chat = None
    heartbeat = os.getenv("MONITOR_HEARTBEAT_URL")
    enabled = bool(url or token)
    test_notification_once(Path(path).parent, token, chat)
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS monitor_incidents (
            name TEXT PRIMARY KEY, opened REAL NOT NULL, alerted INTEGER NOT NULL DEFAULT 0)""")
        while not stop.is_set():
            now = time()
            issues = conditions(db, Path(path).parent, platforms, now, started)
            if heartbeat:
                try:
                    deliver(heartbeat, "heartbeat", "degraded" if issues else "ok", now)
                except (OSError, ValueError) as exc:
                    print(f"Контроль доступности: {type(exc).__name__}", flush=True)
            active = dict(db.execute("SELECT name,alerted FROM monitor_incidents"))
            for name in sorted(issues | active.keys()):
                try:
                    if name in issues:
                        if name not in active:
                            with db:
                                db.execute("INSERT OR IGNORE INTO monitor_incidents(name,opened) VALUES(?,?)",
                                           (name,now))
                            print(f"Инцидент {name}", flush=True)
                        if enabled and not active.get(name):
                            notify(url, token, chat, name, "open", now)
                            with db:
                                db.execute("UPDATE monitor_incidents SET alerted=1 WHERE name=?", (name,))
                    else:
                        if active[name] and enabled:
                            notify(url, token, chat, name, "resolved", now)
                        with db:
                            db.execute("DELETE FROM monitor_incidents WHERE name=?", (name,))
                        print(f"Восстановление {name}", flush=True)
                except (OSError,ValueError) as exc:
                    print(f"Канал мониторинга: {type(exc).__name__}", flush=True)
            stop.wait(60)
