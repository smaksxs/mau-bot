"""Role assignments, administrative visibility and delivery on synthetic SQLite data."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from access_policy import delivery_scope, queued_access_allowed
from bot import Bot
from catalog import GROUPS
from editor import Edits
from platforms import vk_chat
from role_migrations import migrate_roles
from runtime import PendingReplies, connect, initialize, send_outbox_reply
from sync import MOSCOW


class AccessPolicyTest(TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"TELEGRAM_OWNER_ID": "901", "VK_OWNER_ID": "901"}))
        path = Path(self.enterContext(TemporaryDirectory())) / "fixture.sqlite3"
        initialize(path)
        self.db = self.enterContext(closing(connect(path)))
        self.now = datetime.now(MOSCOW)
        self.bot = Bot(Mock(), self.db)
        self.vk = Bot(Mock(), self.db, "vk")
        self.recipient = 30
        for chat, app, name in ((20, self.bot, "delegate"), (30, self.bot, "candidate"),
                                (vk_chat(40), self.vk, "fixturevk")):
            app.students.observe(chat, {"username": name}, self.now)
        with self.db:
            self.db.execute("INSERT INTO access_roles(role,chat,username,platform) VALUES ('a',20,'delegate','telegram')")
        self.group, self.other = list(GROUPS.values())[:2]

    def test_old_pending_names_and_steward_requests_remain_inert(self):
        with self.db:
            self.db.execute("INSERT INTO access_roles(role,username) VALUES ('a','pending')")
            self.db.execute("INSERT INTO retained_steward_grants VALUES (-50,'pending',NULL,?)", (self.group.id,))
            self.db.execute("INSERT INTO steward_requests VALUES ('pending',?)", (self.group.direction,))
            self.db.execute("INSERT INTO profiles VALUES (35,?)", (self.group.id,))
        self.bot.students.observe(35, {"username": "pending"}, self.now)
        self.assertFalse(self.bot.students.has_role(35, "a"))
        self.assertFalse(self.bot.students.is_steward_for(35, self.group.id))
        self.bot.prompts[20] = (None, "radd", "a")
        self.bot.prompt_reply(20, "pending", None, True, self.now, lambda _: None)
        self.assertNotIn(20, self.bot.role_drafts)
        self.assertIsNone(self.db.execute("SELECT chat FROM access_roles WHERE username='pending'").fetchone()[0])

    def test_legacy_import_restarts_without_regranting_revoked_roles(self):
        with self.db:
            self.db.execute("DELETE FROM access_migrations")
            self.db.execute("DELETE FROM bot_settings WHERE name IN ('retired_group_chats_v1','teacher_roles_migrated','roles_migrated')")
            self.db.execute("CREATE TABLE user_roles(id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT, username TEXT, chat INTEGER)")
            self.db.execute("INSERT INTO user_roles VALUES (100,'a','historical',31)")
            self.db.execute("INSERT INTO user_roles VALUES (101,'s','unbound',NULL)")
            self.db.execute("INSERT INTO access_roles(role,chat,username,steward_cohort) VALUES ('s',32,'bound',?)",
                            (self.group.id,))
            self.db.execute("INSERT INTO profiles VALUES (32,?)", (self.other.id,))
        self.assertTrue(migrate_roles(self.db))
        self.assertTrue(self.bot.students.has_role(31, "a"))
        self.assertTrue(self.bot.students.is_steward_for(32, self.group.id))
        self.assertFalse(self.bot.students.is_steward_for(32, self.other.id))
        with self.db:
            self.db.execute("DELETE FROM access_roles WHERE id=100")
        self.assertFalse(migrate_roles(self.db))
        self.assertFalse(self.bot.students.has_role(31, "a"))
        self.bot.students.observe(33, {"username": "unbound"}, self.now)
        self.assertFalse(self.bot.students.has_role(33, "s"))
        self.assertEqual([(1,)], self.db.execute("SELECT version FROM access_migrations").fetchall())

    def test_explicit_group_and_identity_are_confirmed_once(self):
        self.bot.prompts[20] = (None, "radd", "s:" + self.group.id)
        reply = self.bot.prompt_reply(20, "candidate", None, True, self.now, lambda _: self.recipient)
        self.assertIn(self.group.code, str(reply[0][0]))
        self.assertIn("ID: 30", str(reply[0][0]))
        self.assertFalse(self.bot.students.has_role(self.recipient, "s"))
        confirm = self.bot.role_drafts[20][0]
        self.bot.action("rconfirm", confirm, 20, self.now, True)
        with self.db:
            self.db.execute("INSERT INTO profiles VALUES (?,?)", (self.recipient, self.other.id))
        self.assertTrue(self.bot.students.is_steward_for(self.recipient, self.group.id))
        self.assertFalse(self.bot.students.is_steward_for(self.recipient, self.other.id))
        self.assertNotIn(20, self.bot.role_drafts)
        self.bot.action("rconfirm", confirm, 20, self.now, True)
        rows, = self.db.execute("SELECT COUNT(*) FROM access_roles WHERE role='s'").fetchone()
        self.assertEqual(1, rows)

    def test_role_rejects_unknown_foreign_or_unprivileged_account(self):
        grant = self.bot.students.grant_role
        for actor, recipient in ((20, None), (20, 42), (20, vk_chat(40)), (30, 20)):
            self.assertFalse(grant("a", "fixture", actor, self.now, recipient))
        self.assertFalse(grant("s", "candidate", 20, self.now, 30))
        self.assertFalse(grant("a", "owner", 20, self.now, 901))

    def test_directory_journal_and_broadcast_for_admins_on_both_platforms(self):
        for app in (self.bot, self.vk):
            self.assertEqual(3, app.students.user_directory()[0])
            rows = app.students.activity(0, None, 10)[2]
            self.assertEqual({"telegram", "vk"}, {row[5] for row in rows})
        for actor in (20, 901):
            self.assertEqual({"all", "telegram", "vk"}, set(self.bot.broadcast_targets(actor)))
        self.bot.broadcast_drafts[20] = ("nonce", "fixture message", "all")
        self.bot.action("broadcast_send", "nonce:all", 20, self.now, True)
        recipients = self.db.execute("SELECT chat FROM notification_outbox").fetchall()
        self.assertEqual({20, 30, vk_chat(40)}, {chat for chat, in recipients})
        self.bot.broadcast_drafts[20] = ("other", "second message", "all")
        with self.db:
            self.db.execute("DELETE FROM access_roles WHERE chat=20")
        self.bot.admin_action("broadcast_send", "other:all", 20, self.now)
        self.assertEqual(3, self.db.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0])
        self.assertEqual({}, self.bot.broadcast_targets(20))

    def test_owner_reports_can_be_delivered_after_demotion_only_if_the_new_role_allows_them(self):
        journal = delivery_scope(self.db, "telegram", 901, "log")
        analytics = delivery_scope(self.db, "telegram", 901, "analytics")
        with self.db:
            self.db.execute("INSERT INTO access_roles(role,chat,username,platform) VALUES ('a',901,'fixture','telegram')")
        with patch.dict("os.environ", {"TELEGRAM_OWNER_ID": "902"}):
            self.assertTrue(queued_access_allowed(self.bot, 901, journal))
            self.assertFalse(queued_access_allowed(self.bot, 901, analytics))

    def test_role_recheck_at_delivery_including_unmarked_old_messages(self):
        api = Mock(platform="telegram")
        channel = PendingReplies(api, self.db, {}, chat=20)
        channel.call("sendMessage", chat_id=20, text="restricted fixture")
        raw, = self.db.execute("SELECT params FROM ui_delivery ORDER BY id DESC LIMIT 1").fetchone()
        marked = json.loads(raw)
        self.assertEqual("admin", marked["_access"])
        with self.db:
            self.db.execute("DELETE FROM access_roles WHERE chat=20")
        for params in (marked, {"chat_id": 20, "text": "restricted fixture"},
                       {"_access": "owner", "chat_id": 20, "text": "restricted fixture"}):
            params.pop("_action", None)
            send_outbox_reply(api, self.bot, 1, "sendMessage", params, "log", None, None)
            self.assertNotIn("restricted fixture", api.call.call_args.kwargs["text"])

    def test_new_and_existing_schedule_edits(self):
        self.assertEqual(0, self.db.execute("SELECT COUNT(*) FROM cohort_edits").fetchone()[0])
        with self.db:
            for index in range(5):
                self.db.execute("""INSERT INTO cohort_edits(cohort,day,subgroup,lesson_key,cancelled,note)
                    VALUES ('fixture','2000-01-01',1,?,?,?)""", (str(index), index % 2, "user note"))
        rows = self.db.execute("SELECT * FROM cohort_edits ORDER BY lesson_key").fetchall()
        Edits(self.db, self.bot.notifications)
        self.assertEqual(rows, self.db.execute("SELECT * FROM cohort_edits ORDER BY lesson_key").fetchall())
