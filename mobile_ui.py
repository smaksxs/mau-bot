"""Short mobile choices. Labels are presentation only, never callback identifiers."""
from collections import Counter
import re

from schedule import lesson_time


def ambiguous(labels, prefix=18):
    """Mark items whose distinguishing text could disappear on a narrow screen."""
    keys = [s.casefold()[:prefix] for s in labels]
    counts = Counter(keys)
    return [counts[key] > 1 for key in keys]


def group_choices(groups, labels):
    notes = []
    for i, (group, conflict) in enumerate(zip(groups, ambiguous(labels))):
        if not conflict and len(labels[i]) <= 35:
            continue
        profile = group.profile or group.name
        brief = {"Электропривод и автоматика": "Электропривод",
                 "Высоковольтные электроэнергетика и электротехника": "Высоковольтный профиль"}.get(profile, profile)
        if len(brief) > 27:
            brief = group.code
        notes.append(f"{i+1}. {group.code} · {group.form} · {labels[i]}")
        labels[i] = f"{i+1} · {brief}"
    return notes


def teacher_choices(events, labels):
    notes = []
    for i, (event, conflict) in enumerate(zip(events, ambiguous(labels))):
        if not conflict:
            continue
        groups = list(dict.fromkeys(g.code for g, _ in event.members))
        count = len(groups)
        unit = ("групп" if 11 <= count % 100 <= 14 else
                {1:"группа", 2:"группы", 3:"группы", 4:"группы"}.get(count % 10, "групп"))
        lesson = event.lesson
        notes.append(f"{i+1}. {labels[i]} · {lesson_time(lesson)}"
                     + (f" · {lesson.room}" if lesson.room else "") + "\n" + ", ".join(groups))
        labels[i] = f"{i+1} · {count} {unit} · {lesson.title}"
    return notes


def lesson_choices(targets):
    labels = [t.label for t in targets]
    notes = []
    for i, (target, conflict) in enumerate(zip(targets, ambiguous(labels))):
        if not conflict:
            continue
        lesson = target.lesson
        title = lesson.title
        kind = ""
        for pattern, name in ((r"\bзач[её]т\b", "Зачёт"), (r"\(пр\.?\)", "Практика"),
                              (r"\(л/пр\)", "Лекция и практика"), (r"\(лаб\.?\)", "Лабораторная"),
                              (r"\(л\)", "Лекция")):
            if re.search(pattern, title, re.I):
                kind = name + " · "
                title = re.sub(pattern, "", title, flags=re.I).strip()
                break
        notes.append(f"{i+1}. {labels[i]} · {lesson_time(lesson)}"
                     + (f" · {lesson.room}" if lesson.room else ""))
        labels[i] = f"{i+1} · {lesson.slot}-я {kind}{title}"
    return labels, notes


def label_vk_pairs(rows, group_by_id):
    """Annotate only ambiguous two-column choices on the current VK page."""
    notes = []
    for row in rows:
        if len(row) != 2 or not any(ambiguous([item["text"] for item in row], 15)):
            continue
        groups = [group_by_id[item["callback_data"].split(":")[-1]] for item in row]
        by_form = groups[0].form != groups[1].form
        for item, group in zip(row, groups):
            n = len(notes) + 1
            notes.append(f"{n}. {group.course} курс · {group.form} · {group.code}")
            label = group.form if by_form else group.code.split("_")[-1]
            item["text"] = f"{n} · {label}"
    return notes
