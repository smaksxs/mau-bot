import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from bot import Bot
from message_format import utf16_length
from platforms import vk_chat
import runtime
from runtime import connect, flush, initialize, process
from schedule import Mau
from sync import ScheduleStore
from transport import Telegram, TelegramError
from vk import VK


class DeliveryFormatting(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root) / "bot.sqlite3"
        initialize(self.path)
        self.db = connect(self.path)
        self.tg = Telegram("fixture")
        self.vk = VK("fixture", 5, self.db)
        self.apps = {api.platform: Bot(Mau(ScheduleStore(self.db)), self.db, api.platform)
                     for api in (self.tg, self.vk)}
        self.addCleanup(self.db.close)

    @staticmethod
    def update(chat, username, text, entities=()):
        return {"message": {"chat": {"id": chat, "type": "private"},
                            "from": {"id": chat, "username": username}, "text": text, "entities": entities}}

    def test_personal_delivery_rebases_after_command_and_sender_header(self):
        for api, sender, username, recipient in (
            (self.tg, 10, "reader", 11), (self.vk, vk_chat(10), "id11", vk_chat(11)),
        ):
            app = self.apps[api.platform]
            now = runtime.datetime.now(runtime.MOSCOW)
            app.students.observe(recipient, {"username": username}, now)
            prefix = f"  !say @{username}   😀 "
            entity = {"type": "italic", "offset": utf16_length(prefix), "length": 4}
            with patch.object(app, "is_admin", return_value=True):
                process(api, app, "personal", self.update(sender, "owner", prefix + "тест  ", [entity]))
                with patch("transport.telegram_once", return_value={"id": 11, "type": "private", "username": username}) as tg, \
                        patch.object(self.vk, "api", return_value=1) as vk:
                    flush(api, app)
            if api is self.tg:
                personal = next(call.args[2] for call in tg.call_args_list
                                if call.args[1] == "sendMessage" and call.args[2]["chat_id"] == recipient)
                actual_text, spans = personal["text"], personal["entities"]
            else:
                personal = next(call.kwargs for call in vk.call_args_list if call.kwargs.get("peer_id") == 11)
                actual_text, spans = personal["message"], json.loads(personal["format_data"])["items"]
            self.assertTrue(actual_text.endswith("😀 тест"))
            self.assertEqual(spans, [dict(entity, offset=utf16_length(actual_text.removesuffix("тест")))])

    def test_broadcast_from_vk_saves_nested_styles_and_links_for_both_workers(self):
        admin = vk_chat(10)
        app = self.apps["vk"]
        for platform, chat in (("telegram", 11), ("vk", admin)):
            self.apps[platform].students.observe(chat, {"username": "reader"}, runtime.datetime.now(runtime.MOSCOW))
        with self.db:
            self.db.execute("INSERT INTO access_roles(role,username,chat,platform) VALUES('a','fixture',?,'vk')",
                            (admin,))
        app.prompts[admin] = (None, "broadcast", "")
        text = "  📚 Курс"
        data = {"version": "1", "items": [
            {"type": "bold", "offset": 2, "length": 7},
            {"type": "url", "offset": 5, "length": 4, "url": "https://example.com/course"},
        ]}
        _, update = self.vk.normalize({"group_id": 5, "type": "message_new", "object": {"message": {
            "peer_id": 10, "from_id": 10, "id": 1, "text": text, "format_data": json.dumps(data),
        }}})
        process(self.vk, app, "broadcast", update)
        nonce = app.broadcast_drafts[admin][0]
        now = runtime.datetime.now(runtime.MOSCOW)
        app.action("broadcast_scope", f"{nonce}:all", admin, now, True)
        app.action("broadcast_send", f"{nonce}:all", admin, now, True)
        for api in (self.tg, self.vk):
            with patch.object(runtime, "transport", return_value=api), patch.object(runtime, "sleep", side_effect=EOFError), \
                    patch("transport.telegram_once", return_value=1) as tg, patch.object(self.vk, "api", return_value=1) as vk:
                with self.assertRaises(EOFError):
                    runtime.deliveries(self.path, api.platform)
            if api is self.tg:
                params = tg.call_args.args[2]
                self.assertEqual(params["text"], "📚 Курс")
                link = params["entities"][1]
                self.assertEqual(link["type"], "text_link")
                self.assertEqual(params["entities"][0]["length"], 7)
            else:
                params = next(call.kwargs for call in vk.call_args_list if "format_data" in call.kwargs)
                self.assertEqual(params["message"], "📚 Курс")
                link = json.loads(params["format_data"])["items"][1]
                self.assertEqual(link["type"], "url")
            self.assertEqual((link["offset"], link["length"], link["url"]), (3, 4, "https://example.com/course"))

    def test_telegram_entity_rejection_keeps_body_literal(self):
        with patch("transport.telegram_once", side_effect=[
            TelegramError("sendMessage", 400, "can't parse entities"), 1,
        ]) as send:
            self.tg.call("sendMessage", chat_id=11, text="<b>literal</b>",
                         entities=[{"type": "bold", "offset": 0, "length": 3}])
        self.assertEqual(send.call_args.args[2], {"chat_id": 11, "text": "<b>literal</b>"})
