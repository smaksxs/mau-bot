"""VK community Bots Long Poll, inline menus and private messages."""

import hashlib
import hmac
from html.parser import HTMLParser
from time import monotonic
import json
import re
import secrets
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from keyboards import NEXT_PAGE, PREVIOUS_PAGE, VK_BUTTONS, VK_COLUMNS, VK_ROWS, clarify_back_buttons, fits_vk
from platforms import VK_BASE, primary_owner, vk_chat
from profile_display import telegram_name
from transport import TransportError, retrying
from message_format import vk_entities, vk_format_data


class FormattedMessage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.items = []
        self.text_offset = 0
        self.bold_start = None
        self.link = None

    def handle_data(self, data):
        self.parts.append(data)
        self.text_offset += len(data.encode("utf-16-le")) // 2

    def handle_starttag(self, tag, attrs):
        if tag == "blockquote":
            self.handle_data("│ ")
        elif tag in ("b", "strong") and self.bold_start is None:
            self.bold_start = self.text_offset

        elif tag == "a":
            url = dict(attrs).get("href", "")
            if re.fullmatch(r"https://(?:t\.me/[a-zA-Z0-9_]{1,32}|vk\.com/id[1-9]\d{0,9})", url):
                self.link = (self.text_offset, url)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            start, url = self.link
            if self.text_offset > start:
                self.items.append({"type": "url", "offset": start,
                                   "length": self.text_offset - start, "url": url})
            self.link = None
        if tag in ("b", "strong") and self.bold_start is not None:
            if self.text_offset > self.bold_start:
                self.items.append({"type": "bold", "offset": self.bold_start,
                                   "length": self.text_offset - self.bold_start})
            self.bold_start = None


def request_json(url, params, timeout, *, long_poll=False):
    data = urlencode(params)
    request = Request(url + "?" + data) if long_poll else Request(url, data=data.encode())
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        error = TransportError("нет связи")
        error.network_cause = type(getattr(exc, "reason", exc)).__name__
        raise error from None


def vk_api_error(payload):
    code = payload.get("error_code", payload.get("code")) if isinstance(payload, dict) else None
    if type(code) is not int:
        return TransportError("некорректный ответ")
    if code in (900, 901, 902):
        return TransportError(403)
    if code in (6, 9, 29):
        return TransportError(429, 3)
    return TransportError(f"VK API {code}")


class VKSendUnconfirmed(TransportError):
    def __init__(self, response):
        super().__init__("некорректный ответ")
        self.shape = type(response).__name__ if type(response) is not int else "negative_id"


def sent_message_id(response, peer):
    # Community sends can be acknowledged with 0 when a global message ID is unavailable.
    if type(response) is int and response >= 0:
        return response
    item = response[0] if isinstance(response, list) and len(response) == 1 else response
    if isinstance(item, dict) and peer is not None and item.get("peer_id") == peer:
        if "error" in item:
            raise vk_api_error(item["error"])
        conversation_id = item.get("conversation_message_id")
        if type(conversation_id) is int and conversation_id > 0:
            return conversation_id
        message_id = item.get("message_id")
        if type(message_id) is int and message_id >= 0:
            return message_id
    raise VKSendUnconfirmed(response)


class VK:
    platform = "vk"
    poll_wait = 25
    label = "ВКонтакте"
    user_hint = "ссылку на профиль пользователя ВКонтакте или его ID."

    def __init__(self, token, group, db):
        self.token, self.group, self.db = token, int(group), db
        self.server = None
        self.next_profile_refresh = 0
        self.keyboard_key = token.encode()
        self.db.execute("""CREATE TABLE IF NOT EXISTS vk_menus
                           (id TEXT PRIMARY KEY, peer INTEGER, body TEXT, pages TEXT, created INTEGER)""")

    def api(self, method, *, version="5.199", **params):
        result = request_json(
            "https://api.vk.com/method/" + method, dict(params, access_token=self.token, v=version), 15
        )
        if not isinstance(result, dict):
            if method == "messages.send":
                raise VKSendUnconfirmed(result)
            raise TransportError("некорректный ответ")
        if "error" in result:
            raise vk_api_error(result["error"])
        if method == "messages.send":
            return sent_message_id(result.get("response"), params.get("peer_id"))
        if "response" not in result:
            raise TransportError("некорректный ответ")
        response = result["response"]
        if method == "messages.edit" and (type(response) is not int or response != 1):
            raise TransportError("некорректный ответ")
        return response

    def resolve_profile(self, text):
        match = re.fullmatch(r"(?:(?:https://)?vk\.com/|@)?([a-zA-Z0-9_.]{1,64})/?", text.strip(), re.I)
        if not match:
            return None
        handle = match[1].lower()
        numeric = re.fullmatch(r"(?:id)?([1-9]\d{0,9})", handle)
        uid = int(numeric[1]) if numeric else None
        if uid is None:
            resolved = self.api("utils.resolveScreenName", screen_name=handle)
            if not isinstance(resolved, dict) or resolved.get("type") != "user":
                return None
            uid = resolved.get("object_id")
        try:
            chat = vk_chat(uid)
        except ValueError:
            return None
        users = self.api("users.get", user_ids=uid)
        if not users or users[0].get("id") != uid or users[0].get("deactivated"):
            return None
        return chat

    def refresh_profiles(self):
        if monotonic() < self.next_profile_refresh:
            return
        self.next_profile_refresh = monotonic() + 15
        rows = self.db.execute("""SELECT u.chat FROM bot_users u
            LEFT JOIN account_profiles p USING(chat)
            WHERE u.platform='vk' AND COALESCE(p.checked_at,0)<unixepoch()-86400
            ORDER BY COALESCE(p.checked_at,0),u.chat LIMIT 100""").fetchall()
        ids = [chat - VK_BASE for chat, in rows]
        if not ids:
            return
        try:
            profiles = self.api("users.get", user_ids=",".join(map(str, ids)), fields="screen_name")
        except TransportError as error:
            self.next_profile_refresh = monotonic() + max(60, error.retry_after)
            print(f"[vk] Обновление имён профилей: {error.code}", flush=True)
            return
        if not isinstance(profiles, list):
            return
        profiles = {user.get("id"): user for user in profiles if isinstance(user, dict)}
        with self.db:
            for user_id in ids:
                user = profiles.get(user_id, {})
                has_full_name = all(isinstance(user.get(field), str) and user[field].strip()
                                    for field in ("first_name", "last_name"))
                name = telegram_name(user) if has_full_name and not user.get("deactivated") else ""
                screen = user.get("screen_name")
                if not isinstance(screen, str) or not re.fullmatch(r"[a-zA-Z0-9_.]{1,64}", screen):
                    screen = None
                self.db.execute("""INSERT INTO account_profiles VALUES (?,?,?,unixepoch())
                    ON CONFLICT(chat) DO UPDATE SET name=COALESCE(excluded.name,account_profiles.name),
                    screen_name=COALESCE(excluded.screen_name,account_profiles.screen_name),
                    checked_at=excluded.checked_at""", (vk_chat(user_id), name or None, screen))

    @staticmethod
    def label_for(title):
        title = title.replace("🗓 Выбрать дату", "🗓 Ввести дату")
        shortened = {
            "Автоматизация тех. процессов и производств": "Автоматизация тех. процессов и пр-в",
            "Автоматизация тех. процессов промышленных предприятий": "Автоматизация тех. процессов пром. п/п",
        }
        for full, short in shortened.items():
            title = title.replace(full, short)
        if len(title) > 40:
            terms = {
                "Программно-аппаратные комплексы": "Программно-аппаратн. компл.",
                "Безопасность жизнедеятельности": "Безопасность жизнедеят.",
                "Физика конденсированного состояния": "Физика конденсир. состояния",
                "Электротехника и электроника": "Электротехника и электрон.",
                "Информационные технологии": "Информ. технологии",
                "Иностранный язык": "Иностр. язык",
                "Физическая культура и спорт": "Физкультура и спорт",
                "промышленных предприятий": "пром. предприятий",
                "подгруппа": "подгр.",
            }
            for full, short in terms.items():
                title = re.sub(re.escape(full), short, title, flags=re.I)
                if len(title) <= 40:
                    break
        if len(title) <= 40:
            return title
        return (title[:40].rsplit(" ", 1)[0] if " " in title[:40] else title[:39]) + "…"

    def sign(self, peer, action):
        return hmac.new(self.keyboard_key, f"{peer}:{action}".encode(), hashlib.sha256).hexdigest()[:20]

    def key(self, peer, title, action):
        payload = json.dumps({"button": [action, self.sign(peer, action)]}, separators=(",", ":"))
        if len(payload.encode()) > 255:
            raise TransportError("Слишком длинные данные кнопки")
        return {"action": {"type": "callback", "label": title[:40], "payload": payload}, "color": "secondary"}

    def menu_auth(self, peer):
        chat = vk_chat(peer)
        return [primary_owner(self.db, "vk") == chat, list(self.db.execute(
            "SELECT role,teacher,steward_cohort FROM access_roles WHERE chat=? ORDER BY role", (chat,)))]

    @staticmethod
    def separate_row(item):
        action = item["callback_data"]
        return ((action.startswith("thwrite:") and action.endswith(":all"))
                or (action.startswith("an:") and item["text"] in (PREVIOUS_PAGE, NEXT_PAGE)))

    def render(self, peer, body, rows, *, section=False, format_data=None):
        if section:
            if not fits_vk(rows):
                raise TransportError("Клавиатура страницы превышает лимит ВКонтакте")
            return self.page(peer, body, [rows], None, 0)
        lines = []
        for row in rows:
            for index in range(0, len(row), VK_COLUMNS):
                line = row[index:index + VK_COLUMNS]
                if (len(line) == 1 and lines and len(lines[-1]) == 1
                        and all(not self.separate_row(item) and len(self.label_for(item["text"])) <= 24
                                for item in (*lines[-1], *line))):
                    lines[-1] += line
                else:
                    lines.append(list(line))
        if sum(map(len, lines)) <= VK_BUTTONS and len(lines) > VK_ROWS:
            for index in range(len(lines) - 1, 0, -1):
                if len(lines) <= VK_ROWS:
                    break
                if (len(lines[index]) == len(lines[index - 1]) == 1
                        and not any(self.separate_row(item) for item in lines[index] + lines[index - 1])):
                    lines[index - 1] += lines.pop(index)
        pages = [lines]
        if not fits_vk(lines):
            controls = []
            content = []
            for line in lines:
                visible = []
                for item in line:
                    if item["callback_data"] in ("home", "pushhome") or item["text"].startswith("↪️ "):
                        controls.append(item)
                    else:
                        visible.append(item)
                if visible:
                    content.append(visible)
            controls = [controls[start:start + 2] for start in range(0, len(controls), 2)]
            # The generic renderer only paginates one list. Keep end controls on each page.
            row_limit = VK_ROWS - 1 - len(controls)
            button_limit = VK_BUTTONS - 2 - sum(map(len, controls))
            if row_limit < 1 or button_limit < 1:
                raise TransportError("Клавиатура страницы превышает лимит ВКонтакте")
            pages = [[]]
            count = 0
            for line in content:
                for start in range(0, len(line), button_limit):
                    row = line[start:start + button_limit]
                    if count + len(row) > button_limit or len(pages[-1]) >= row_limit:
                        pages.append([])
                        count = 0
                    pages[-1].append(row)
                    count += len(row)
            pages = [selected + controls for selected in pages]
        key = None
        if len(pages) > 1:
            key = secrets.token_hex(8)
            with self.db:
                self.db.execute("DELETE FROM vk_menus WHERE created < unixepoch()-604800")
                self.db.execute(
                    "INSERT INTO vk_menus VALUES(?,?,?,?,unixepoch())",
                    (key, peer, body, json.dumps({"layout": 3, "auth": self.menu_auth(peer), "pages": pages, "format_data": format_data}, ensure_ascii=False)),
                )
        return self.page(peer, body, pages, key, 0)

    def page(self, peer, body, pages, key, index):
        used = set()
        buttons = []
        rows = pages[index]
        if key:
            nav = [
                {"text": title, "callback_data": f"vkpage:{key}:{number}"}
                for title, number in ((PREVIOUS_PAGE, index - 1), (NEXT_PAGE, index + 1))
                if 0 <= number < len(pages)
            ]
            rows = clarify_back_buttons([*rows, nav])
            body += f"\n\nСтраница {index + 1} из {len(pages)}"
        for row in rows:
            keys = []
            for item in row:
                label = self.label_for(item["text"])
                if label in used:
                    base = label.rstrip("…")
                    number = 2
                    while (label := f"{base[:36]} ·{number}") in used:
                        number += 1
                used.add(label)
                keys.append(self.key(peer, label, item["callback_data"]))
            buttons.append(keys)
        return body, json.dumps({"inline": True, "buttons": buttons}, ensure_ascii=False)

    def deliver(self, peer, text, keyboard, cmid=None, random_id=None, *, format_data=None):
        opts = {"peer_id": peer, "message": text, "keyboard": keyboard}
        if format_data:
            opts["format_data"] = format_data
        if cmid:
            try:
                return self.write_message("messages.edit", cmid=cmid, **opts)
            except TransportError as error:
                if error.code not in ("VK API 909", "VK API 15", "VK API 920"):
                    raise
                retrying(error)
        random_id = random_id or secrets.randbelow(2147483646) + 1
        try:
            return self.write_message("messages.send", random_id=random_id, **opts)
        except VKSendUnconfirmed as error:
            try:
                confirmation = self.confirm_send(peer, random_id)
            except TransportError:
                confirmation = None
            print(f"[vk] Подтверждение отправки: формат={error.shape}, в истории={confirmation is not None}", flush=True)
            if confirmation is not None:
                return confirmation
            raise

    def confirm_send(self, peer, random_id):
        history = self.api("messages.getHistory", peer_id=peer, count=50)
        items = history.get("items") if isinstance(history, dict) else None
        if isinstance(items, list):
            for item in items:
                if (isinstance(item, dict) and item.get("peer_id") == peer and item.get("out") == 1
                        and item.get("from_id") == -self.group and item.get("random_id") == random_id):
                    cmid = item.get("conversation_message_id")
                    if type(cmid) is int and cmid > 0:
                        return cmid
        return None

    def write_message(self, method, **params):
        if "format_data" not in params:
            return self.api(method, **params)
        try:
            return self.api(method, version="5.245", **params)
        except TransportError as error:
            if error.code not in ("VK API 100", "VK API 8"):
                raise
            retrying(error)
            print(f"[vk] {method}: форматирование отклонено, отправляю текст. {error}", flush=True)
            items = json.loads(params.pop("format_data"))["items"]
            raw = params["message"].encode("utf-16-le")
            for item in sorted((item for item in items if item["type"] == "url"),
                               key=lambda item: item["offset"], reverse=True):
                end = 2 * (item["offset"] + item["length"])
                raw = raw[:end] + f" ({item['url']})".encode("utf-16-le") + raw[end:]
            params["message"] = raw.decode("utf-16-le")
            return self.api(method, **params)

    def call(self, method, **p):
        if method == "answerCallbackQuery":
            event, peer = p["callback_query_id"]
            opts = {}
            if p.get("text"):
                opts["event_data"] = json.dumps(
                    {"type": "show_snackbar", "text": p["text"]}, ensure_ascii=False
                )
            try:
                return self.api(
                    "messages.sendMessageEventAnswer", event_id=event, peer_id=peer, user_id=peer, **opts
                )
            except TransportError as error:
                print(f"[vk] Подтверждение нажатия: {error}", flush=True)
                return
        peer = p["chat_id"] - VK_BASE
        vk_chat(peer)
        if method == "getChat":
            return {"type": "private", "id": p["chat_id"], "username": f"id{peer}"}
        body = p["text"]
        if not p.get("entities"):
            body = re.sub(r"(?m)^(─{2,})$", lambda m: m[0][:-1], body)
        format_data = vk_format_data(p.get("entities", ()))
        if p.get("parse_mode") == "HTML":
            parser = FormattedMessage()
            parser.feed(body)
            body = "".join(parser.parts)
            if parser.items:
                format_data = json.dumps({"version": "1", "items": parser.items}, ensure_ascii=False)
        markup = p.get("reply_markup", {})
        body, keyboard = self.render(peer, body, markup.get("inline_keyboard", []),
                                     section=markup.get("vk_section_page", False), format_data=format_data)
        result = self.deliver(peer, body, keyboard, p.get("message_id"), p.get("random_id"),
                              format_data=format_data)
        return {"message_id": result}

    def normalize(self, event):
        if not isinstance(event, dict) or event.get("group_id") != self.group:
            return None
        obj = event.get("object", {})
        if not isinstance(obj, dict):
            return None
        kind = event.get("type")
        if kind == "message_new":
            msg = obj.get("message", {})
            if not isinstance(msg, dict):
                return None
            peer = msg.get("peer_id")
            if msg.get("out") or peer != msg.get("from_id") or not isinstance(msg.get("text"), str) or not msg["text"].strip():
                return None
        elif kind == "message_event":
            peer = obj.get("peer_id")
            if peer != obj.get("user_id"):
                return None
        else:
            return None
        if type(peer) is not int or not 0 < peer < 2_000_000_000:
            return None
        chat = {"type": "private", "id": vk_chat(peer)}
        user = {"id": chat["id"], "username": f"id{peer}"}
        if kind == "message_new":
            mid = msg.get("conversation_message_id") or msg.get("id")
            if type(mid) is not int or mid <= 0:
                return None
            message = {"chat": chat, "from": user, "text": msg["text"]}
            if entities := vk_entities(msg["text"], msg.get("format_data")):
                message["entities"] = entities
            return f"m:{peer}:{mid}", {"message": message}
        if not isinstance(obj.get("event_id"), str) or type(obj.get("conversation_message_id")) is not int:
            return None
        payload = obj.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return None
        # VK payload is a JSON object.
        if isinstance(payload, dict):
            payload = payload.get("button")
        if not isinstance(payload, list) or len(payload) != 2 or not all(isinstance(s, str) for s in payload):
            return None
        action, signature = payload
        if not signature.isascii() or not hmac.compare_digest(self.sign(peer, action), signature):
            return None
        return "b:" + obj["event_id"], {
            "callback_query": {
                "from": user,
                "id": (obj["event_id"], peer),
                "message": {"chat": chat, "message_id": obj["conversation_message_id"]},
                "data": action,
            }
        }

    def valid_menu_page(self, query):
        _, _, value = query["data"].partition(":")
        key, _, index = value.rpartition(":")
        if not re.fullmatch(r"[a-f0-9]{16}", key) or not index.isdigit() or len(index) > 4:
            return False
        row = self.db.execute("SELECT pages FROM vk_menus WHERE id=? AND peer=? AND created >= unixepoch()-604800",
                              (key, query["id"][1])).fetchone()
        if not row:
            return False
        cached = json.loads(row[0])
        return (isinstance(cached, dict) and cached.get("layout") == 3 and cached["auth"] == json.loads(json.dumps(self.menu_auth(query["id"][1])))
                and int(index) < len(cached["pages"]))

    def menu_page(self, query):
        _, key, page = query["data"].split(":")
        event, peer = query["id"]
        self.call("answerCallbackQuery", callback_query_id=(event, peer))
        row = self.db.execute("SELECT body,pages FROM vk_menus WHERE id=? AND peer=?", (key, peer)).fetchone()
        format_data = None
        if row and self.valid_menu_page(query):
            cached = json.loads(row[1])
            format_data = cached.get("format_data")
            body, keyboard = self.page(peer, row[0], cached["pages"], key, int(page))
        else:
            body, keyboard = self.render(
                peer, "Открой меню заново.", [[{"text": "🏠 Главное меню", "callback_data": "home"}]]
            )
        self.deliver(peer, body, keyboard, query["message"]["message_id"], format_data=format_data)

    def poll(self, position):
        if not self.server:
            self.server = self.api("groups.getLongPollServer", group_id=self.group)
        server = self.server
        endpoint = urlsplit(server["server"])
        host = endpoint.hostname or ""
        if (endpoint.scheme != "https" or endpoint.username or endpoint.password or
                not any(host == domain or host.endswith("." + domain) for domain in ("vk.com", "vk.ru"))):
            raise TransportError("Некорректный адрес Long Poll")
        result = request_json(
            server["server"],
            dict(act="a_check", key=server["key"], ts=position or server["ts"], wait=self.poll_wait),
            self.poll_wait + 15,
            long_poll=True,
        )
        if not isinstance(result, dict):
            raise TransportError("некорректный ответ")
        failed = result.get("failed")
        if failed:
            print(f"[vk] Long Poll failed={failed}, восстановление сессии", flush=True)
            if failed == 1:
                return [], str(result["ts"])
            self.server = None
            return [], None if failed == 3 else position
        if not isinstance(result.get("updates"), list) or type(result.get("ts")) not in (str, int):
            raise TransportError("некорректный ответ")
        events = []
        for event in result["updates"]:
            try:
                entry = self.normalize(event)
            except (TypeError, ValueError, KeyError, AttributeError, IndexError, UnicodeError):
                continue
            if entry:
                events.append(entry)
        return events, str(result["ts"])
