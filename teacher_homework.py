"""Teacher homework screens, including previously sent list and delete buttons."""

from datetime import date
from hashlib import blake2s
import re
from typing import NamedTuple

from catalog import GROUPS, Group
from editor import Target
from keyboards import vk_item_capacity
from schedule import clock, join_schedule_text, section_heading
from teacher_schedule import TeachingLesson


class TeachingSelection(NamedTuple):
    teacher: str
    day: date
    event: TeachingLesson
    members: tuple[tuple[Group, Target], ...]


def version(text):
    return blake2s(text.encode("utf-8"), digest_size=6).hexdigest()


class TeacherHomework:
    def __init__(self, bot):
        self.bot = bot

    def list(self, teacher, index, today, status="", *, removing=False):
        from bot import button, homework_buttons

        back = f"thw:{teacher}:{index}" if removing else f"thome:{teacher}"
        controls = [[button("↪️ Назад", back)]]
        if not removing:
            controls.insert(0, homework_buttons(f"tcal:w:{teacher}:{today:%Y-%m}", f"thremove:{teacher}:{index}"))
        size = min(4, vk_item_capacity(controls)) if self.bot.platform == "vk" else 4
        index, total, entries = self.bot.students.teacher_homework_page(teacher, index, size)
        heading = "🗑 Выбери ДЗ, которое нужно удалить" if removing else "📚 Домашнее задание преподавателя"
        blocks = [section_heading(heading), status]
        rows = []
        for number, (key, cohort, day, start, end, title, body) in enumerate(entries, index * size + 1):
            preview = " ".join(body.split())
            preview = preview[:224] + "…" if len(preview) > 225 else preview
            blocks.append(f"{number}. {self.heading(cohort, day, start, end, title)}\n→ {preview}")
            destination = "thdel" if removing else "thcard"
            label = f"🗑 {number}. {preview[:30]}" if removing else f"Открыть ДЗ {number}"
            rows.append([button(label, f"{destination}:{teacher}:{key}:{index}")])
        if not entries:
            blocks.append("Заданий пока нет.")
        prefix = "thremove" if removing else "thw"
        return self.bot.section_page(join_schedule_text(filter(None, blocks)), rows, index, total,
                                     lambda n: f"{prefix}:{teacher}:{n}", controls, menu=False)

    def heading(self, cohort_id, day, start, end, title):
        cohort = GROUPS.get(cohort_id)
        label = self.bot.teaching_group(cohort) if cohort else "Группа отсутствует в каталоге"
        time = clock(start) if end is None else f"{clock(start)}–{clock(end)}"
        return f"{date.fromisoformat(day):%d.%m.%Y} · {time}\n{title}\n{label}"

    def lookup(self, teacher, key):
        if re.fullmatch(r"[0-9]{1,18}", key):
            return self.bot.students.teacher_assignment(teacher, int(key))
        return None

    def action(self, kind, value, chat, now, status=""):
        from bot import button, page, page_number

        teacher, _, tail = value.partition(":")
        if not self.bot.teacher_allowed(chat, teacher, homework=True):
            return self.bot.reject("Домашнее задание этого преподавателя недоступно.")
        if kind in ("thw", "thremove"):
            return self.list(teacher, page_number(tail), now.date(), removing=kind == "thremove")
        key, _, page_text = tail.partition(":")
        index = page_number(page_text)
        if kind == "thdel":
            removed = re.fullmatch(r"[0-9]{1,18}", key) and self.bot.students.remove_teacher_homework(
                teacher, int(key), chat, now)
            if not removed:
                self.bot.accepted = False
            return self.list(teacher, index, now.date(), "ДЗ удалено." if removed else "Задание уже недоступно.",
                             removing=True)
        assignment = self.lookup(teacher, key)
        back = [button("↪️ К моим заданиям", f"thw:{teacher}:{index}")]
        if assignment is None:
            return self.bot.reject("Задание больше недоступно.", [back], menu=False)
        *details, body = assignment
        heading = self.heading(*details)
        return page(join_schedule_text(filter(None, (section_heading("📚 Домашнее задание"), status, heading, body))),
                    [[button("✏️ Исправить текст", f"thfix:{teacher}:{key}:{index}:{version(body)}")], back], menu=False)

    def edit(self, value, chat, now, body=None):
        """Check the card version when opening the prompt and again when saving."""
        teacher, _, tail = value.partition(":")
        key, _, tail = tail.partition(":")
        index, _, expected = tail.partition(":")
        if not self.bot.teacher_allowed(chat, teacher, homework=True):
            return self.bot.reject("Домашнее задание этого преподавателя недоступно.")
        assignment = self.lookup(teacher, key)
        card = f"{teacher}:{key}:{index}"
        if not assignment or version(assignment[-1]) != expected:
            return self.action("thcard", card, chat, now, "Задание изменилось. Проверь актуальный текст.")
        if body is None:
            return None
        saved = self.bot.students.revise_teacher_homework(teacher, int(key), assignment[-1], body, chat, now)
        status = "✅ Текст задания исправлен." if saved else "Задание изменилось. Проверь актуальный текст."
        return self.action("thcard", card, chat, now, status)

    def add(self, selection, text, chat, now):
        if not self.bot.students.add_teacher_homework(selection.teacher, selection.members, selection.day, text, chat, now):
            return self.bot.reject("Домашнее задание этого преподавателя недоступно.")
        return self.list(selection.teacher, 0, now.date(), "✅ ДЗ добавлено")
