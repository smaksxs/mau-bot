"""Access required to deliver a previously rendered private reply."""

from platforms import platform_of, primary_owner


def delivery_scope(db, platform, chat, feature=None):
    if type(chat) is not int or platform_of(chat) != platform:
        return "invalid"
    if chat == primary_owner(db, platform):
        if feature in ("log", "directory", "broadcast", "rights", "admin"):
            return "admin"
        return "owner"
    if db.execute("SELECT 1 FROM access_roles WHERE role='a' AND chat=? AND platform=?",
                  (chat, platform)).fetchone():
        return "admin"
    return "public"


def queued_access_allowed(bot, chat, required):
    # Replies rendered before access metadata existed can contain either platform's data.
    if required == "public":
        return type(chat) is int and platform_of(chat) == bot.platform
    current = delivery_scope(bot.db, bot.platform, chat)
    if required == "admin":
        return current in ("owner", "admin")
    return required == "owner" and current == "owner"
