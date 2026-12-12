from contextlib import closing
from datetime import datetime, time, timedelta
import gzip
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from time import sleep

from sync import MOSCOW
from backup_export import export_archive, verify_archive, valid_copy
import zlib
import subprocess


BACKUP_TIME = time(3, 45)
KEEP_BACKUPS = 3


def backup_if_due(database_path, now):
    if not database_path.is_file():
        return None
    day = now.date() if now.time() >= BACKUP_TIME else now.date() - timedelta(days=1)
    directory = database_path.parent / "backups"
    directory.mkdir(exist_ok=True)
    destination = directory / f"preferences-{day.isoformat()}.sqlite3.gz"
    repair = destination.is_file() and not valid_copy(destination)
    if repair:
        print("Повреждение или ошибка чтения копии, проверяем новую.", flush=True)
        (directory / "repair.flag").touch()
    if repair or not destination.is_file():
        with TemporaryDirectory(prefix="snapshot-", dir=directory) as staging:
            snapshot = Path(staging) / "snapshot.sqlite3"
            archive = Path(staging) / destination.name
            with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
                with closing(sqlite3.connect(snapshot)) as target:
                    source.backup(target, pages=128)
            with snapshot.open("rb") as original, archive.open("wb") as output:
                with gzip.GzipFile(fileobj=output, mode="wb", compresslevel=6) as compressed:
                    shutil.copyfileobj(original, compressed)
                output.flush()
                os.fsync(output.fileno())
            verify_archive(archive.resolve())
            archive.chmod(0o600)
            destination.with_suffix(".gz.exported").unlink(missing_ok=True)
            archive.replace(destination)
        destination.chmod(0o600)
        print(f"Создана резервная копия: {destination.name}", flush=True)
    copies = sorted(directory.glob("preferences-????-??-??.sqlite3.gz"), reverse=True)
    if len(copies) > KEEP_BACKUPS and not all(valid_copy(p) for p in copies[:KEEP_BACKUPS]):
        return destination
    for expired in copies[KEEP_BACKUPS:]:
        expired.unlink(missing_ok=True)
        expired.with_suffix(expired.suffix + ".exported").unlink(missing_ok=True)
    return destination


def run_backups(database_path, stop=None):
    while stop is None or not stop.is_set():
        try:
            path = backup_if_due(database_path, datetime.now(MOSCOW))
            remote, recipient = os.getenv("BACKUP_REMOTE"), os.getenv("BACKUP_AGE_RECIPIENT")
            if path and (remote or recipient):
                export_archive(path, remote, recipient)
        except (OSError, EOFError, zlib.error, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
            print(f"Не удалось сохранить резервную копию ({type(exc).__name__})", flush=True)
        if stop is None:
            sleep(60)
        else:
            stop.wait(60)


def backup_before_platform_migration(path):
    """Keep a validated standalone copy of the exact legacy DB, outside daily rotation."""
    return backup_before_migration(path, "platform", lambda source:
        "platform" in {row[1] for row in source.execute("PRAGMA table_info(bot_users)")})


def backup_before_activity_migration(path):
    return backup_before_migration(path, "activity", lambda source: source.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_activity'").fetchone())


def backup_before_migration(path, migration, applied):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        if applied(source):
            return None
        directory = path.parent / "backups"
        directory.mkdir(exist_ok=True)
        stamp = datetime.now(MOSCOW).strftime("%Y%m%d-%H%M%S-%f")
        destination = directory / f"pre-{migration}-{stamp}.sqlite3"
        with TemporaryDirectory(dir=directory) as work:
            snapshot = Path(work) / "snapshot.sqlite3"
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("Проверка резервной копии не пройдена")
            snapshot.chmod(0o600)
            snapshot.replace(destination)
        return destination
