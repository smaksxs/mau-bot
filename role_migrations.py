"""Versioned, transactional imports for the role tables used by older installations."""

from group_chat import preserve_steward_grants


def import_legacy_grants(db):
    # Old installations recorded the completion of the full import in bot_settings.
    if db.execute("SELECT 1 FROM bot_settings WHERE name='retired_group_chats_v1'").fetchone():
        return False
    migrate_access = db.execute(
        "INSERT OR IGNORE INTO bot_settings VALUES ('teacher_roles_migrated', 1)"
    ).rowcount
    if migrate_access and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_roles'"
    ).fetchone():
        db.execute("""
            INSERT INTO access_roles(id, role, username, chat)
            SELECT id, role, username, chat FROM user_roles ORDER BY id
        """)
        old_sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='user_roles'").fetchone()
        if old_sequence:
            db.execute("""
                INSERT INTO sqlite_sequence(name, seq)
                SELECT 'access_roles', ? WHERE NOT EXISTS
                    (SELECT 1 FROM sqlite_sequence WHERE name='access_roles')
            """, old_sequence)
            db.execute("UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='access_roles'",
                            old_sequence)
    migrate = db.execute(
        "INSERT OR IGNORE INTO bot_settings VALUES ('roles_migrated', 1)"
    ).rowcount
    if migrate and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stewards'"
    ).fetchone():
        db.execute("""
            INSERT OR IGNORE INTO access_roles(role, username, chat)
            SELECT 's', username, chat FROM stewards ORDER BY username
        """)
    db.execute("""
        INSERT OR REPLACE INTO teacher_preferences(chat, teacher)
        SELECT chat, teacher FROM access_roles WHERE role='t' AND chat IS NOT NULL
    """)
    db.execute("""
        DELETE FROM profiles WHERE chat IN
            (SELECT chat FROM access_roles WHERE role='t' AND chat IS NOT NULL)
    """)
    preserve_steward_grants(db)
    return True



def migrate_roles(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS access_migrations(version INTEGER PRIMARY KEY)")
        applied = db.execute("INSERT OR IGNORE INTO access_migrations(version) VALUES (1)").rowcount
        return bool(applied) and import_legacy_grants(db)
