"""Display platform accounts without rewriting their stored identifiers."""

import re

from platforms import VK_BASE
from schedule import schedule_link


def account_label(viewer, chat, platform, username=None, name=None, screen_name=None):
    if platform == "vk":
        if chat is not None and 0 < chat - VK_BASE < 2_000_000_000:
            public_id = f"id{chat - VK_BASE}"
            label = (name or "").strip() or screen_name or username or public_id
            return schedule_link(label, f"https://vk.com/{public_id}")
        return username or "Профиль недоступен"
    username = username or ""
    if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", username):
        return schedule_link(username, f"https://t.me/{username}") if viewer == "vk" else f"@{username}"
    return (name or "").strip() or f"ID {chat}"


def telegram_name(user):
    return " ".join(
        " ".join(value.split())[:64]
        for key in ("first_name", "last_name")
        if isinstance(value := user.get(key), str) and value.strip()
    )
