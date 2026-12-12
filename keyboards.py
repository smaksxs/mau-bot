"""Layout rules for Telegram and VK inline keyboards."""

VK_ROWS = 6
VK_BUTTONS = 10
VK_COLUMNS = 5
PREVIOUS_PAGE = "◀️ Назад"
NEXT_PAGE = "Далее ▶️"
BUTTON_PAIR_MAX_LABEL = 25
BUTTON_PAIR_MAX_TOTAL = 40
TELEGRAM_ACTION_GROUPS = {
    "today": "schedule",
    "tomorrow": "schedule",
    "calendar": "assessments",
    "credits": "assessments",
    "exams": "assessments",
    "tcal": "assessments",
    "tcredits": "assessments",
    "texams": "assessments",
    "tstart": "student_options",
    "subgroups": "student_options",
    "change": "menu_tools",
    "admin": "menu_tools",
    "tlist": "menu_tools",
    "egroups": "editor_choice",
    "note": "lesson_note",
    "clear": "lesson_note",
    "tnote": "lesson_note",
    "cancel": "lesson_status",
    "restore": "lesson_status",
}
BACK_DESTINATIONS = {
    "home": "🏠 Главное меню",
    "pushhome": "🏠 Главное меню",
    "change": "↪️ К направлениям",
    "admin": "↪️ В админ-панель",
    "stats": "↪️ К пользователям",
    "rights": "↪️ К управлению правами",
    "roles": "↪️ К списку прав",
    "editor": "↪️ К выбору расписания",
    "egroups": "↪️ К выбору группы",
    "tlist": "↪️ К преподавателям",
    "thome": "↪️ К расписанию преподавателя",
    "hw": "↪️ К домашним заданиям",
    "thw": "↪️ К домашним заданиям",
    "tcal": "↪️ К выбору даты",
    "hcal": "↪️ К выбору даты",
    "ecal": "↪️ К выбору даты",
    "tday": "↪️ К списку пар",
    "edate": "↪️ К списку пар",
    "tlesson": "↪️ К изменению пары",
}


def clarify_back_buttons(rows):
    if not any(item["text"] == PREVIOUS_PAGE for row in rows for item in row):
        return rows
    return [[dict(item, text=BACK_DESTINATIONS.get(item["callback_data"].partition(":")[0], item["text"]))
             if item["text"] in ("Назад", "↪️ Назад") else item for item in row] for row in rows]


def telegram_action_group(item):
    title = item["text"]
    action = item.get("callback_data", "")
    kind = action.partition(":")[0]
    if kind == "preview":
        kind = action.split(":", 4)[3] if action.count(":") >= 3 else kind
    if (title in {PREVIOUS_PAGE, NEXT_PAGE} or title.startswith("← ") or title.endswith(" →")
            or kind in ("noop", "input_cancel", "editor", "hgroups", "hw", "thw") or not kind
            or action.startswith("tcal:e:")
            or (kind == "thwrite" and action.endswith(":all"))):
        return None
    if title.startswith(("↪️ ", "🏠 ")):
        return "section_return"
    if action == "tlist:e:0":
        return "editor_choice"
    if action.startswith("tmut:clear:"):
        return "lesson_note"
    return TELEGRAM_ACTION_GROUPS.get(kind, kind)


def pair_fits(left, right):
    left_width, right_width = len(left["text"]), len(right["text"])
    return (max(left_width, right_width) <= BUTTON_PAIR_MAX_LABEL
            and left_width + right_width <= BUTTON_PAIR_MAX_TOTAL)


def compact_button_rows(items):
    rows = []
    for item in items:
        if rows and len(rows[-1]) == 1 and pair_fits(rows[-1][0], item):
            rows[-1].append(item)
        else:
            rows.append([item])
    return rows


def menu_rows(items, *, wide=(), admin=None):
    rows = compact_button_rows(items)
    if admin and rows and len(rows[-1]) == 1 and pair_fits(rows[-1][0], admin):
        rows[-1].append(admin)
        admin = None
    rows.extend([item] for item in wide)
    if admin:
        rows.append([admin])
    return rows


def telegram_inline_rows(rows):
    """Compact neighboring commands in place without dropping or paging buttons."""
    if any(len(row) == 7 and all(item.get("callback_data") == "noop" for item in row) for row in rows):
        return rows  # Preserve the calendar grid and its controls.

    compact = []
    pending = []
    for row in rows:
        if len(row) == 1:
            item = row[0]
            group = telegram_action_group(item)
            if (pending and group and telegram_action_group(pending[0]) == group
                    and pair_fits(pending[0], item)):
                compact.append([pending[0], item])
                pending = []
                continue
            if pending:
                compact.append(pending)
            pending = row
            continue
        if pending:
            compact.append(pending)
            pending = []
        if not row:
            continue
        if all(item.get("callback_data", "").startswith("broadcast_scope:") for item in row):
            compact.append(row)
            continue
        # Keep pre-grouped actions together when their labels fit.
        compact.extend(compact_button_rows(row))
    if pending:
        compact.append(pending)
    return compact


def fits_vk(rows):
    return (len(rows) <= VK_ROWS and sum(map(len, rows)) <= VK_BUTTONS
            and all(0 < len(row) <= VK_COLUMNS for row in rows))


def vk_item_capacity(controls):
    """Capacity for one button per row, reserving both pager buttons."""
    return min(VK_ROWS - len(controls) - 1, VK_BUTTONS - sum(map(len, controls)) - 2)


def vk_item_pages(items, controls):
    """Pack short neighboring items together and leave controls on every page."""
    rows = []
    for item in items:
        if (rows and len(rows[-1]) == 1
                and len(rows[-1][0]["text"]) <= 24 and len(item["text"]) <= 24):
            rows[-1].append(item)
        else:
            rows.append([item])
    if fits_vk(rows + controls):
        return [rows]

    row_limit = VK_ROWS - len(controls) - 1
    button_limit = VK_BUTTONS - sum(map(len, controls)) - 2
    pages = [[]]
    count = 0
    for row in rows:
        if len(pages[-1]) >= row_limit or count + len(row) > button_limit:
            pages.append([])
            count = 0
        pages[-1].append(row)
        count += len(row)
    return pages
