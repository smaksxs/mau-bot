"""Optional encrypted, off-volume copy. The service only holds the age public recipient."""
from functools import lru_cache
from time import time
import zlib
import gzip
import hashlib
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
from contextlib import closing
from tempfile import TemporaryDirectory


def verify_archive(path):
    with TemporaryDirectory(dir=path.parent, prefix="verify-") as work:
        snapshot = Path(work) / "restored.sqlite3"
        with gzip.open(path, "rb") as source, snapshot.open("xb") as target:
            shutil.copyfileobj(source, target)
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Invalid SQLite snapshot")
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not names:
                raise ValueError("Empty SQLite snapshot")
        return names


@lru_cache(maxsize=12)
def _checked(path, size, modified, hour):
    verify_archive(path)
    return True


def valid_copy(path):
    # Recheck on changes and at least hourly. Never cache failures.
    try:
        info = path.stat()
        return _checked(path.resolve(), info.st_size, info.st_mtime_ns, int(time() // 3600))
    except (OSError, EOFError, zlib.error, sqlite3.Error, ValueError):
        return False


def export_archive(path, remote, recipient):
    if not remote or not recipient:
        raise ValueError("Both backup settings are required")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*:[^\r\n]+", remote):
        raise ValueError("A configured rclone remote is required")
    marker = path.with_suffix(path.suffix + ".exported")
    config_id = hashlib.sha256((remote + "\n" + recipient).encode()).hexdigest()
    if marker.is_file() and marker.read_text(encoding="ascii").strip() == config_id:
        return
    verify_archive(path.resolve())
    with TemporaryDirectory(dir=path.parent, prefix="encrypted-") as work:
        encrypted = Path(work) / (path.name + ".age")
        destination = remote.rstrip("/") + "/" + encrypted.name
        opts = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=600)
        subprocess.run(["age", "-r", recipient, "-o", str(encrypted), str(path)], **opts)
        subprocess.run(["rclone", "copyto", str(encrypted), destination], **opts)
        # Compare actual ciphertext returned by the remote. No private age key is held here.
        returned = Path(work) / "returned.age"
        subprocess.run(["rclone", "copyto", destination, str(returned)], **opts)
        with encrypted.open("rb") as expected, returned.open("rb") as actual:
            if hashlib.file_digest(expected,"sha256").digest() != hashlib.file_digest(actual,"sha256").digest():
                raise ValueError("Off-volume verification failed")
        pending = Path(work) / "exported"
        pending.write_text(config_id, encoding="ascii")
        os.replace(pending, marker)
        print("Внешняя копия проверена по SHA-256: " + encrypted.name, flush=True)
