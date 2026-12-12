"""Optimistic concurrency tokens for schedule cards; access is checked by the live role handlers."""
import hashlib
import json
import secrets

from catalog import GROUPS
from dialogs import Dialogs

MUTATIONS = {"cancel", "restore", "note", "clear", "tmut", "tnote"}
STALE = "Карточка устарела. Открой пару заново, чтобы увидеть последние изменения."


class EditGuard:
    def __init__(self, db, platform):
        self.db = db
        self.prompts = Dialogs(db, platform, "edit_version", 1200)
        db.execute("""CREATE TABLE IF NOT EXISTS edit_cards (
            token TEXT PRIMARY KEY, action TEXT NOT NULL, scope TEXT NOT NULL,
            version TEXT NOT NULL, expires INTEGER NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS edit_expiry ON edit_cards(expires)")

    def version(self, day, entries):
        states = []
        has_archives = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='schedule_archives'").fetchone()
        for gid, subgroup, key in entries:
            group = GROUPS.get(gid)
            if group is None:
                return None
            row = self.db.execute("""SELECT cancelled,note,common_note,individual_note,cancelled_by
                FROM cohort_edits WHERE cohort=? AND day=? AND subgroup=? AND lesson_key=?""",
                (group.code, day, subgroup, key)).fetchone()
            rev = self.db.execute("SELECT fetched_at FROM schedule_archives WHERE share=?",
                                  (group.classes,)).fetchone() if has_archives else None
            states.append((row, rev))
        return hashlib.sha256(json.dumps(states, ensure_ascii=False).encode()).hexdigest()

    def protect(self, rows, day, members):
        entries = [(g.id, sg, target.lesson.key) for g, target in members for sg in target.groups]
        scope = json.dumps([day.isoformat(), entries])
        version = self.version(day.isoformat(), entries)
        with self.db:
            self.db.execute("DELETE FROM edit_cards WHERE expires < unixepoch()")
            for row in rows:
                for item in row:
                    action = item["callback_data"]
                    kind = action.partition(":")[0]
                    if kind in MUTATIONS:
                        token = secrets.token_hex(12)
                        self.db.execute("INSERT INTO edit_cards VALUES(?,?,?,?,unixepoch()+86400)",
                                        (token, action, scope, version))
                        item["callback_data"] = f"{kind}:~{token}"

    def resolve(self, kind, value):
        if not value.startswith("~"):
            return None
        row = self.db.execute("SELECT action,scope,version FROM edit_cards WHERE token=? AND expires>=unixepoch()",
                              (value[1:],)).fetchone()
        if row and row[0].partition(":")[0] == kind and self.version(*json.loads(row[1])) == row[2]:
            return row[0].partition(":")[2]
        return None
