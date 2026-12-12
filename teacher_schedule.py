from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
import re

from catalog import DEFAULT, GROUPS, short_id
from editor import lesson_targets
from schedule import Dated, ScheduleError, Weekly, subgroup_reference

TEACHER_NAME = re.compile(r"\b([а-яёa-z]+(?:-[а-яёa-z]+)*)\s+([а-яёa-z])\s*\.\s*([а-яёa-z])\s*\.?",
                          re.IGNORECASE)
SUBJECT_FORMAT = re.compile(
    r"\s*\((?:л|лек|лекция|пр|прак|практика|лб|лаб|сем)\.?"
    r"(?:\s*[/\\]\s*(?:л|лек|пр|прак|лб|лаб|сем)\.?)*\)$"
    r"|(?:\s+|\s*\()(?:зач[её]т|экзамен|консультация)\)?$", re.I,
)
MAX_TABLE_DAYS = 370

def teacher_key(name):
    return "".join(re.findall(r"[а-яa-z0-9]+", name.casefold().replace("ё", "е")))


@lru_cache(maxsize=1024)
def teacher_names(raw):
    names = []
    for surname, first, second in TEACHER_NAME.findall(raw):
        label = f"{surname} {first.upper()}. {second.upper()}."
        names.append((short_id(teacher_key(label)), label))
    return tuple(names)


@dataclass(frozen=True)
class TeachingLesson:
    code: str
    members: tuple

    @property
    def lesson(self):
        return self.members[0][1].lesson


class TeacherIndex:
    def __init__(self):
        self.snapshot = None


class TeacherSchedule:
    def __init__(self, mau, shared=None):
        self.mau = mau
        self.shared = shared if shared is not None else TeacherIndex()
        self.background_reader = shared is not None
        self.cache = {}
        self.subject_cache = {}
        self.source_dates = {}

    def catalog(self):
        if self.background_reader:
            snapshot = self.shared.snapshot
            if snapshot is None:
                return {}
            _, teachers, self.source_dates, self.subject_cache = snapshot
            return teachers
        return self.refresh()

    def refresh(self):
        store = getattr(self.mau, "store", None)
        if store is None:
            return self.build_catalog()

        revision = store.class_revisions()
        saved = self.shared.snapshot
        if saved is not None and saved[0] == revision:
            self.source_dates = saved[2].copy()
            return saved[1]
        teachers = self.build_catalog()
        if store.class_revisions() == revision:
            subjects = {}
            for _, sources in teachers.values():
                for cohort, tables, days in sources:
                    if cohort.id not in subjects:
                        subjects[cohort.id] = (tables, self.index_subjects(cohort, tables, days))
            self.subject_cache = subjects
            self.shared.snapshot = revision, teachers, self.source_dates.copy(), subjects
        return teachers

    def build_catalog(self):
        teachers = {}
        self.source_dates = {}
        for cohort in GROUPS.values():
            try:
                tables = self.mau.classes(cohort)
            except ScheduleError:
                continue
            self.source_dates[cohort.id] = self.mau.class_source
            cached = self.cache.get(cohort.id)
            if not cached or cached[0] is not tables:
                names, days = self.table_index(tables, cohort)
                self.cache[cohort.id] = (tables, names, days)
            else:
                _, names, days = cached
            for key, label in names.items():
                teacher, sources = teachers.setdefault(key, (label, []))
                sources.append((cohort, tables, days))
        return teachers

    def updated_at(self, cohorts):
        dates = [self.source_dates.get(cohort.id) for cohort in cohorts]
        return min(filter(None, dates), key=lambda stamp: stamp.isoformat(), default=None)

    @staticmethod
    def table_index(tables, cohort):
        names, days = {}, set()
        for table in tables:
            if isinstance(table, Weekly):
                for row in table.rows:
                    names.update(teacher_names(row[table.teacher]))
                days.update(table.start + timedelta(days=offset)
                            for offset in range(min(MAX_TABLE_DAYS, (table.end - table.start).days + 1)))
            elif isinstance(table, Dated):
                days.update(table.days)
                for lessons in table.days.values():
                    for lesson in lessons:
                        names.update(teacher_names(lesson.teacher))
        if cohort == DEFAULT:
            for entry in subgroup_reference():
                names.update(teacher_names(entry["teacher"]))
        active = {}
        for day in sorted(days):
            for target in lesson_targets(day, tables, cohort):
                active.update(teacher_names(target.lesson.teacher))
            if names.keys() <= active.keys():
                break
        return active, days

    @staticmethod
    def index_subjects(cohort, tables, days):
        by_teacher = defaultdict(dict)
        for day in sorted(days):
            for target in lesson_targets(day, tables, cohort):
                title = target.lesson.title
                while match := SUBJECT_FORMAT.search(title):
                    title = title[:match.start()].rstrip(" ,–—")
                if title:
                    for teacher, _ in teacher_names(target.lesson.teacher):
                        by_teacher[teacher].setdefault(teacher_key(title), title)
        return by_teacher

    def subjects(self, teacher_id, sources):
        subjects = {}
        for cohort, tables, days in sources:
            cached = self.subject_cache.get(cohort.id)
            if not cached or cached[0] is not tables:
                self.subject_cache[cohort.id] = cached = (tables, self.index_subjects(cohort, tables, days))
            for key, title in cached[1].get(teacher_id, {}).items():
                subjects.setdefault(key, title)
        return sorted(subjects.values(), key=str.casefold)

    @staticmethod
    def lessons(teacher_id, sources, day):
        events = defaultdict(list)
        for cohort, tables, days in sources:
            if day not in days:
                continue
            for target in lesson_targets(day, tables, cohort):
                lesson = target.lesson
                if not any(key == teacher_id for key, _ in teacher_names(lesson.teacher)):
                    continue
                signature = (lesson.start, lesson.end, lesson.title.casefold(), lesson.room.casefold(),
                             tuple(sorted({key for key, _ in teacher_names(lesson.teacher)})))
                events[signature].append((cohort, target))
        return sorted((TeachingLesson(short_id(repr(signature)), tuple(members))
                       for signature, members in events.items()),
                      key=lambda item: (item.lesson.start, item.lesson.title, item.lesson.room))

    def neighbours(self, teacher_id, sources, day):
        days = {candidate for _, _, dates in sources for candidate in dates}
        previous = next((other for other in sorted(days, reverse=True) if other < day
                         and self.lessons(teacher_id, sources, other)), None)
        following = next((other for other in sorted(days) if other > day
                          and self.lessons(teacher_id, sources, other)), None)
        return previous, following
