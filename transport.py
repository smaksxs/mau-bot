"""API errors shared by the independent transport workers."""

from contextlib import contextmanager
from contextvars import ContextVar
from http.client import HTTPException
from time import sleep
from html import unescape
import re
import json
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from keyboards import telegram_inline_rows


RETRY_OBSERVER = ContextVar("reply_retry_observer", default=None)
NEW_SEND_OBSERVER = ContextVar("new_send_observer", default=None)


@contextmanager
def watch_new_send(observer):
    token = NEW_SEND_OBSERVER.set(observer)
    try:
        yield
    finally:
        NEW_SEND_OBSERVER.reset(token)


@contextmanager
def watch_retries(observer):
    token = RETRY_OBSERVER.set(observer)
    try:
        yield
    finally:
        RETRY_OBSERVER.reset(token)


def retrying(error):
    if observer := RETRY_OBSERVER.get():
        observer(error)


class TransportError(Exception):
    def __init__(self, code, retry_after=0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(str(code))


class TelegramError(TransportError):
    def __init__(self, method, code, description="", retry_after=0):
        detail = f" ({description})" if description else ""
        super().__init__(f"Telegram API {method}: {code}{detail}")
        self.method = method
        self.code = code
        self.description = description.casefold()
        self.retry_after = retry_after

    def bad_request(self, *reasons):
        return self.code == 400 and any(reason in self.description for reason in reasons)


def transport_failure(platform, error):
    """Keep only infrastructure codes and never persist API text or request payloads."""
    code = error.code
    if code == 429:
        return "delivery_error", "api_limit", "429"
    if code == "нет связи":
        cause = getattr(error, "network_cause", None)
        if cause is None and isinstance(error, TelegramError):
            cause = error.description
        if cause and "timeout" in cause.lower():
            return "unknown", "network", "timeout"
        return "unknown", "network", "no_connection"
    if code in ("некорректный ответ", 408, 500, 502, 503, 504):
        return "unknown", platform + "_api", str(code) if isinstance(code, int) else "invalid_response"
    if isinstance(code, int):
        return "delivery_error", platform + "_api", str(code)
    if isinstance(code, str) and re.fullmatch(r"VK API [0-9]{1,6}", code):
        return "delivery_error", "vk_api", code.removeprefix("VK API ")
    return "delivery_error", platform + "_api", "adapter_error"


def telegram_once(token, method, parameters, timeout):
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(parameters, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    status = None
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        status = exc.code
        try:
            with exc:
                result = json.loads(exc.read(4096))
        except (OSError, HTTPException, ValueError):
            result = {}
    except (OSError, HTTPException, ValueError) as exc:
        cause = getattr(exc, "reason", exc)
        raise TelegramError(method, "нет связи", type(cause).__name__) from None
    if isinstance(result, dict):
        if status is None and result.get("ok") and "result" in result:
            payload = result["result"]
            if method == "sendMessage" and not (isinstance(payload, dict) and type(payload.get("message_id")) is int):
                raise TelegramError(method, "некорректный ответ")
            if method == "editMessageText" and not (payload is True or
                    isinstance(payload, dict) and type(payload.get("message_id")) is int):
                raise TelegramError(method, "некорректный ответ")
            return payload
    else:
        result = {}
    code = result.get("error_code", status or "некорректный ответ")
    description = " ".join(str(result.get("description") or "").replace(token, "[token]").split())[:240]
    extra = result.get("parameters")
    retry_after = extra.get("retry_after") if isinstance(extra, dict) else None
    retry_after = retry_after if isinstance(retry_after, int) and retry_after > 0 else 0
    error = TelegramError(method, code, description, retry_after)
    if method == "editMessageText" and error.bad_request("message is not modified"):
        return True
    raise error


def telegram(token, method, *, retry=True, **parameters):
    observer = NEW_SEND_OBSERVER.get()
    if method == "sendMessage" and observer is not None:
        observer()
        retry = False
    retry = retry and method in ("sendMessage", "editMessageText", "getChat")
    timeout = (2 if method == "answerCallbackQuery" else
               5 if method in ("sendMessage", "editMessageText", "getChat") else parameters.get("timeout", 0) + 15)
    delays = (0.4, 1.2, None) if retry else (None,)
    for attempt, delay in enumerate(delays, 1):
        try:
            result = telegram_once(token, method, parameters, timeout)
        except TelegramError as exc:
            if delay is None:
                raise
            if exc.code == 429:
                delay = exc.retry_after or 1
                if delay > 3:
                    raise
            elif exc.code not in ("нет связи", "некорректный ответ", 408, 500, 502, 503, 504):
                raise
            sleep(delay)
            if method in ("sendMessage", "editMessageText"):
                retrying(exc)
        else:
            if attempt > 1:
                print(f"Telegram API {method}: успешно с попытки {attempt}", flush=True)
            return result

class Telegram:
    platform = "telegram"
    label = "Telegram"
    user_hint = "Telegram-юзернейм. Например, @student123."
    poll_wait = 25

    def __init__(self, token):
        self.token = token

    def call(self, method, **params):
        keyboard = params.get("reply_markup")
        if isinstance(keyboard, dict) and "inline_keyboard" in keyboard:
            params["reply_markup"] = dict(keyboard, inline_keyboard=telegram_inline_rows(keyboard["inline_keyboard"]))
        try:
            return self._formatted(method, params)
        except TelegramError as exc:
            if method != "editMessageText" or not exc.bad_request(
                "message to edit not found", "message can't be edited",
                "message can not be edited", "there is no text in the message to edit"
            ):
                raise
            params.pop("message_id", None)
            retrying(exc)
            return self._formatted("sendMessage", params)

    def _formatted(self, method, params):
        try:
            return telegram(self.token, method, **params)
        except TelegramError as exc:
            if not exc.bad_request("can't parse entities") or not (params.get("parse_mode") == "HTML" or params.get("entities")):
                raise
            if method in ("sendMessage", "editMessageText"):
                retrying(exc)
        plain = dict(params)
        if plain.pop("parse_mode", None) == "HTML":
            plain["text"] = unescape(re.sub(r"</?(?:b|i|blockquote)>", "", plain["text"]))
        plain.pop("entities", None)
        return telegram(self.token, method, **plain)

    def poll(self, position):
        rows = self.call(
            "getUpdates", offset=int(position or 0), timeout=self.poll_wait, allowed_updates=["message", "callback_query"]
        )
        if not isinstance(rows, list):
            raise TelegramError("getUpdates", "некорректный ответ")
        identified = [row for row in rows if isinstance(row, dict) and type(row.get("update_id")) is int]
        events = []
        for row in identified:
            query = row.get("callback_query")
            message = query.get("message") if isinstance(query, dict) else row.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("chat"), dict):
                continue
            if query is not None:
                if not (isinstance(query, dict) and isinstance(query.get("data"), str)
                        and isinstance(query.get("from"), dict) and isinstance(query.get("id"), str)):
                    continue
                events.append((str(row["update_id"]), {"callback_query": query}))
            elif isinstance(message.get("from"), dict) and isinstance(message.get("text"), str):
                events.append((str(row["update_id"]), {"message": message}))
        return events, str(max(r["update_id"] for r in identified) + 1) if identified else position
