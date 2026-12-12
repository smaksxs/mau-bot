"""Short-lived input and confirmation state for private bot conversations."""

import json
from time import time


class Dialogs:
    def __init__(self, db, platform, kind, ttl):
        self.db = db
        self.platform = platform
        self.kind = kind
        self.ttl = ttl
        db.execute("""CREATE TABLE IF NOT EXISTS bot_dialogs (
            platform TEXT NOT NULL, chat INTEGER NOT NULL, kind TEXT NOT NULL,
            state TEXT NOT NULL, expires REAL NOT NULL,
            PRIMARY KEY (platform, chat, kind)
        )""")

    def get(self, chat, default=None):
        row = self.db.execute("""SELECT state FROM bot_dialogs
            WHERE platform=? AND chat=? AND kind=? AND expires>?""",
            (self.platform, chat, self.kind, time())).fetchone()
        return tuple(json.loads(row[0])) if row else default

    def __contains__(self, chat):
        return self.get(chat) is not None

    def __getitem__(self, chat):
        state = self.get(chat)
        if state is None:
            raise KeyError(chat)
        return state

    def __setitem__(self, chat, state):
        with self.db:
            self.db.execute("""INSERT INTO bot_dialogs VALUES (?,?,?,?,?)
                ON CONFLICT(platform,chat,kind) DO UPDATE SET
                state=excluded.state, expires=excluded.expires""",
                (self.platform, chat, self.kind, json.dumps(state, ensure_ascii=False), time() + self.ttl))

    def pop(self, chat, default=None):
        with self.db:
            row = self.db.execute("""DELETE FROM bot_dialogs WHERE platform=? AND chat=?
                AND kind=? RETURNING state,expires""", (self.platform, chat, self.kind)).fetchone()
        return tuple(json.loads(row[0])) if row and row[1] > time() else default

    @staticmethod
    def prune(db):
        db.execute("DELETE FROM bot_dialogs WHERE expires<=?", (time(),))
