"""Preserve native message formatting across command parsing and delivery."""

import json
from urllib.parse import urlsplit

VK_STYLES = {"bold", "italic", "underline"}
TELEGRAM_STYLES = VK_STYLES | {
    "strikethrough", "spoiler", "code", "pre", "blockquote", "expandable_blockquote",
}


class FormattedText(str):
    def __new__(cls, text, entities):
        result = super().__new__(cls, text)
        result.entities = entities
        return result

    def slice(self, start, end):
        return FormattedText(self[start:end], slice_entities(self, self.entities, start, end))


def with_heading(heading, body, entities, details=""):
    if details:
        details += "\n\n"
    prefix = heading + ("\n" if details else "\n\n") + details
    offset = utf16_length(prefix)
    return FormattedText(prefix + body, [
        {"type": "bold", "offset": 0, "length": utf16_length(heading)},
        *(dict(item, offset=item["offset"] + offset) for item in entities),
    ])


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def safe_link(url):
    if not isinstance(url, str) or not url or any(char.isspace() for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"https", "http"} and bool(parsed.hostname)
    except ValueError:
        return False


def slice_entities(text, entities, start, end=None):
    """Clip UTF-16 ranges to a Python text slice and rebase offsets."""
    if not isinstance(entities, (tuple, list)) or not entities:
        return []
    lower = utf16_length(text[:start])
    upper = utf16_length(text[:end])
    clipped = []
    for item in entities:
        if not isinstance(item, dict):
            continue
        kind, offset, length = (item.get(key) for key in ("type", "offset", "length"))
        if not isinstance(kind, str) or type(offset) is not int or type(length) is not int or offset < 0:
            continue
        left, right = max(lower, offset), min(upper, offset + length)
        if left >= right:
            continue
        entry = {"type": kind, "offset": left - lower, "length": right - left}
        if kind == "text_link" and safe_link(item.get("url")):
            entry["url"] = item["url"]
        elif kind not in TELEGRAM_STYLES:
            continue
        if kind == "pre" and isinstance(item.get("language"), str):
            entry["language"] = item["language"]
        clipped.append(entry)
    return clipped


def prefixed_slice(text, piece, entities):
    """Extract a trimmed suffix, including its formatting."""
    end = len(text.rstrip())
    return slice_entities(text, entities, end - len(piece), end)


def vk_entities(text, format_data):
    if isinstance(format_data, str):
        try:
            format_data = json.loads(format_data)
        except ValueError:
            return []
    items = format_data.get("items") if isinstance(format_data, dict) else None
    if not isinstance(items, list):
        return []
    return slice_entities(text, [
        dict(item, type="text_link") if item.get("type") == "url" else item
        for item in items if isinstance(item, dict)
    ], 0)


def vk_format_data(entities):
    items = []
    for entry in entities:
        if entry["type"] in VK_STYLES:
            items.append(entry)
        elif entry["type"] == "text_link":
            items.append(dict(entry, type="url"))
    return json.dumps({"version": "1", "items": items}, ensure_ascii=False) if items else None
