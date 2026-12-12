"""Local operator tool. Only an exact pending archive can be approved."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from sync import catalog_sources


def pending(db):
    for share, digest, since, missing in db.execute("""
        SELECT share,pending_digest,review_since,missing_groups FROM schedule_source_state
        WHERE pending_digest IS NOT NULL ORDER BY review_since
    """):
        source = sha256(share.encode()).hexdigest()[:12]
        entries = catalog_sources().get(share, [])
        codes = {g.id:g.code for g, _ in entries}
        labels = [f"{kind} {codes.get(key, '?')}" for kind, key in json.loads(missing or "[]")]
        yield source, digest, since, labels, share


def approve(db, source, digest):
    matches = [share for key, fingerprint, _, _, share in pending(db)
               if key == source and fingerprint == digest]
    if len(matches) != 1:
        return False
    with db:
        return db.execute("""UPDATE schedule_source_state SET approved_digest=?
                            WHERE share=? AND pending_digest=? AND error='coverage_loss'""",
                          (digest, matches[0], digest)).rowcount == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сверка пропавших групп с официальными источниками")
    parser.add_argument("database", type=Path)
    parser.add_argument("--approve", nargs=2, metavar=("SOURCE", "SHA256"))
    args = parser.parse_args()
    mode = "rw" if args.approve else "ro"
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=" + mode, uri=True)) as db:
        if args.approve:
            if not approve(db, *args.approve):
                raise SystemExit("Версия изменилась или источник не найден.")
            print("Разрешена проверенная версия при следующем плановом повторе.")
        else:
            for source, digest, since, labels, _ in pending(db):
                print(source, digest, since, ", ".join(labels))
