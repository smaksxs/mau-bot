"""Platform-scoped identities. Legacy private Telegram IDs fit within 52 bits."""

import os
import re

VK_BASE = 1 << 60


def vk_chat(user_id):
    if type(user_id) is not int or not 0 < user_id < 2_000_000_000:
        raise ValueError("Expected a VK user in a private conversation")
    return VK_BASE + user_id


def platform_of(chat):
    return "vk" if chat >= VK_BASE else "telegram"


def primary_owner(db, platform):
    if platform == "vk":
        value = os.getenv("VK_OWNER_ID", "")
        if re.fullmatch(r"[1-9]\d{0,9}", value) and int(value) < 2_000_000_000:
            return vk_chat(int(value))
        return None
    configured = os.getenv("TELEGRAM_OWNER_ID", "")
    if re.fullmatch(r"[1-9][0-9]{0,15}", configured) and int(configured) < (1 << 52):
        return int(configured)
    row = db.execute("SELECT value FROM bot_settings WHERE name='telegram_owner_id'").fetchone()
    return row[0] if row else None


def migrate(db):
    """Atomic and repeatable on the deployed December schema or an empty database."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table in ("bot_users", "access_roles", "action_log"):
            if "platform" not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN platform TEXT NOT NULL DEFAULT 'telegram' "
                    "CHECK(platform IN ('telegram','vk'))"
                )
        if "target_chat" not in {r[1] for r in db.execute("PRAGMA table_info(action_log)")}:
            db.execute("ALTER TABLE action_log ADD COLUMN target_chat INTEGER")
        db.execute("DROP INDEX IF EXISTS bot_users_username")
        db.execute("DROP INDEX IF EXISTS access_roles_pending")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS scoped_username ON bot_users(platform,username)
                      WHERE username IS NOT NULL""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS scoped_pending ON access_roles(platform,role,username)
                      WHERE chat IS NULL""")
        db.execute("""CREATE TABLE IF NOT EXISTS received_events (
                      platform TEXT, event TEXT, created INTEGER DEFAULT (unixepoch()),
                      PRIMARY KEY(platform,event))""")
        db.execute("""CREATE TABLE IF NOT EXISTS platform_cursor (
                      platform TEXT PRIMARY KEY, position TEXT NOT NULL)""")
