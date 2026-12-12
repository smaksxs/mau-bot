from dataclasses import dataclass

from catalog import GROUP
from schedule import Lesson, LessonEdit, classes_for, lesson_time, tables_have_subgroups

NOTE_LIMIT = 500


@dataclass(frozen=True)
class Target:
    lesson: Lesson
    groups: tuple[int, ...]
    show_subgroups: bool

    @property
    def code(self):
        return "".join(map(str, self.groups)) + "-" + self.lesson.key

    @property
    def label(self):
        scope = f"({self.groups[0]}-я подгр.) · " if len(self.groups) == 1 else ""
        return f"{self.lesson.slot}-я пара · {scope}{self.lesson.title}"

    @property
    def heading(self):
        heading = f"{self.lesson.title}\n{lesson_time(self.lesson)}"
        if not self.show_subgroups:
            return heading
        groups = "обе подгруппы" if len(self.groups) == 2 else f"подгруппа {self.groups[0]}"
        return f"{heading} · {groups}"


def lesson_targets(day, tables, cohort):
    by_lesson = {}
    for group in (1, 2):
        for lesson in classes_for(day, tables, group, cohort).lessons:
            by_lesson.setdefault(lesson, []).append(group)
    show_subgroups = tables_have_subgroups(tables)
    targets = [Target(lesson, tuple(groups), show_subgroups) for lesson, groups in by_lesson.items()]
    return sorted(targets, key=lambda target: (target.lesson.start, target.groups, target.lesson.title))


class Edits:
    def __init__(self, database, notifications=None):
        self.database = database
        self.notifications = notifications
        self.database.execute("""
            CREATE TABLE IF NOT EXISTS cohort_edits (
                cohort TEXT NOT NULL,
                day TEXT NOT NULL,
                subgroup INTEGER NOT NULL,
                lesson_key TEXT NOT NULL,
                cancelled INTEGER NOT NULL DEFAULT 0,
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (cohort, day, subgroup, lesson_key)
            )
        """)
        if self.database.execute("SELECT 1 FROM sqlite_master WHERE name='lesson_edits'").fetchone():
            with self.database:
                self.database.execute("""
                    INSERT OR IGNORE INTO cohort_edits(cohort, day, subgroup, lesson_key, cancelled, note)
                    SELECT ?, day, subgroup, lesson_key, cancelled, note FROM lesson_edits
                """, (GROUP,))

        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in self.database.execute("PRAGMA table_info(cohort_edits)")}
            if "common_note" not in columns:
                self.database.execute("ALTER TABLE cohort_edits ADD COLUMN common_note TEXT NOT NULL DEFAULT ''")
            if "individual_note" not in columns:
                self.database.execute("ALTER TABLE cohort_edits ADD COLUMN individual_note INTEGER NOT NULL DEFAULT 0")
            if "cancelled_by" not in columns:
                self.database.execute("ALTER TABLE cohort_edits ADD COLUMN cancelled_by TEXT NOT NULL DEFAULT ''")

    def for_day(self, cohort, day, group):
        rows = self.database.execute(
            """SELECT lesson_key, cancelled, note, common_note, individual_note, cancelled_by
               FROM cohort_edits WHERE cohort=? AND day=? AND subgroup=?""",
            (cohort.code, day.isoformat(), group),
        )
        return {key: LessonEdit(bool(cancelled), note, common, bool(individual), actor)
                for key, cancelled, note, common, individual, actor in rows}

    def save(self, cohort, day, target, *, cancelled=None, cancelled_by="", note=None, on_change=None):
        self.save_batch(((cohort, target),), day, cancelled=cancelled, cancelled_by=cancelled_by,
                        note=note, on_change=on_change)

    def save_batch(self, members, day, *, cancelled=None, cancelled_by="", note=None, common_note=None,
                   legacy_common=None, on_change=None):
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            if legacy_common:
                legacy_members, body = legacy_common
                self.database.executemany("""
                    UPDATE cohort_edits SET common_note=?, note=''
                    WHERE cohort=? AND day=? AND subgroup=? AND lesson_key=? AND common_note='' AND note=? AND individual_note=0
                """, [(body, cohort.code, day.isoformat(), group, target.lesson.key, body)
                      for cohort, target in legacy_members for group in target.groups])
            changed = False
            for cohort, target in members:
                changed = self.save_target(cohort, day, target, cancelled, note, common_note, cancelled_by) or changed
            if on_change and changed:
                on_change()

    def save_target(self, cohort, day, target, cancelled, note, common_note=None, cancelled_by=""):
        previous = {group: self.for_day(cohort, day, group).get(target.lesson.key, LessonEdit())
                    for group in target.groups}
        changed = any((cancelled is not None and edit.cancelled != cancelled)
                      or (note is not None and (edit.note != note or not edit.individual_note))
                      or (common_note is not None and edit.common_note != common_note)
                      for edit in previous.values())
        if changed:
            self.database.executemany("""
                INSERT INTO cohort_edits(cohort, day, subgroup, lesson_key, cancelled, note, common_note,
                                         individual_note, cancelled_by)
                VALUES (?, ?, ?, ?, COALESCE(?, 0), COALESCE(?, ''), COALESCE(?, ''), ?, ?)
                ON CONFLICT(cohort, day, subgroup, lesson_key) DO UPDATE SET
                    cancelled = COALESCE(?, cohort_edits.cancelled),
                    note = COALESCE(?, cohort_edits.note),
                    common_note = COALESCE(?, cohort_edits.common_note),
                    individual_note = MAX(excluded.individual_note, cohort_edits.individual_note),
                    cancelled_by = excluded.cancelled_by
            """, [(cohort.code, day.isoformat(), group, target.lesson.key,
                   cancelled, note, common_note, note is not None,
                   cancelled_by if cancelled is True and not edit.cancelled else
                   "" if cancelled is False else edit.cancelled_by,
                   cancelled, note, common_note) for group, edit in previous.items()])
            if self.notifications is not None:
                notify_note = note
                if common_note is not None:
                    notify_note = common_note
                    previous = {group: LessonEdit(edit.cancelled, edit.common_note) for group, edit in previous.items()}
                self.notifications.enqueue(cohort, day, target, previous, cancelled, notify_note)
        return changed
