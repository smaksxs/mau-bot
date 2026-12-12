"""Preserve existing steward rights when retiring Telegram group chats."""


def preserve_steward_grants(database):
    database.execute("""
        CREATE TABLE IF NOT EXISTS retained_steward_grants (
            id INTEGER PRIMARY KEY, username TEXT NOT NULL, chat INTEGER, cohort TEXT NOT NULL
        )
    """)
    exists = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='telegram_groups'"
    ).fetchone()
    migrated = database.execute(
        "INSERT OR IGNORE INTO bot_settings VALUES ('retired_group_chats_v1', 1)"
    ).rowcount
    if exists and migrated:
        columns = {row[1] for row in database.execute("PRAGMA table_info(telegram_groups)")}
        if {"steward_cohort", "steward_chat", "starosta"} <= columns:
            database.execute("""
                INSERT INTO retained_steward_grants
                SELECT chat, lower(starosta), steward_chat, steward_cohort
                FROM telegram_groups
                WHERE active=1 AND starosta IS NOT NULL AND steward_cohort=cohort
            """)
