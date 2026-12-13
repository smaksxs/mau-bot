from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import cache
from hashlib import blake2s
from html import escape
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
import sys
from struct import error as StructError
from time import monotonic
from urllib.request import Request, urlopen
from xml.etree.ElementTree import ParseError
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from catalog import CLOUD, DATA, DEFAULT, GROUP, normalize
from word97 import main_story

WEEKDAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
COURSE_DATE = r"\d{1,2}\.\d{1,2}(?:\.(?:\d{4}|\d{2}))?(?!\d)"
RANGE = rf"{COURSE_DATE}(?:\s*[-–—]\s*{COURSE_DATE})?"
LESSON = re.compile(rf"^({RANGE}(?:\s*[,;]\s*{RANGE})*)\s+(.+)$")
PERIOD = re.compile(rf"({COURSE_DATE})\s*(?:г\.\s*)?[-–—]\s*({COURSE_DATE})")
HOURS = re.compile(r"^(\d{1,2}[.:]\d{2})\s*[-–—]\s*(\d{1,2}[.:]\d{2})$")
PARITY = re.compile(r"\s+(неч[её]т|ч[её]т)\.?(?:\s*[/\\]\s*(неч[её]т|ч[её]т)\.?)?$", re.I)
SUBGROUP_NUMBERS = re.compile(r"[12](?:\s*(?:[/\\,;+\-]|\bи\b)\s*[12])*", re.I)
CREDIT = re.compile(r"\bзач(?:[её]т(?:а|у|ом|ы|ов)?\b|\.(?!\w)|(?=\s*\)))", re.I)
INFO_CREDIT_DAY = date(2026, 12, 10)
CLASS_EXTENSIONS = {".xlsx", ".xls"}
WORD_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
ASSESSMENT_CANCELLATION = re.compile(r"\b(?:отмен[её]н[а-яё]*|отмена|не состоится)\b", re.I)
EXAM_DATE = r"\d{1,2}\.\d{1,2}\.(?:\d{4}|\d{2})(?!\d)"
DOC_DATE_CELL = rf"(?:{EXAM_DATE}[^\x07]*|[-–—]\s*|)"
DOC_ROW = re.compile(
    rf"(?:^|\x07{{2,}})(?:(\d{{1,2}}\.?)\x07)?([^\x07]+)"
    rf"\x07({DOC_DATE_CELL})\x07([^\x07]*)\x07([^\x07]*)"
    rf"\x07({DOC_DATE_CELL})\x07([^\x07]*)\x07([^\x07]*)\x07([^\x07]*)"
)
SNAPSHOT_DATE = date(2026, 12, 7)
MOSCOW = timezone(timedelta(hours=3))
SCHEDULE_DIVIDER = "─────────────────"


class ScheduleError(Exception):
    pass


def clean(value):
    return " ".join(str(value).split()) if value is not None else ""


def full_date(text):
    day, month, year = map(int, text.split("."))
    return date(year if year >= 100 else 2000 + year, month, day)


def in_ranges(day, ranges):
    for interval in re.split(r"\s*[,;]\s*", ranges):
        first, *end = re.split(r"\s*[-–—]\s*", interval)
        start_tuple = tuple(reversed(list(map(int, first.split(".")[:2]))))
        end_tuple = tuple(reversed(list(map(int, end[0].split(".")[:2])))) if end else start_tuple
        key = day.month, day.day
        if start_tuple <= end_tuple:
            if start_tuple <= key <= end_tuple:
                return True
        elif key >= start_tuple or key <= end_tuple:
            return True
    return False


def time_text(value):
    hours, minute = re.split(r"[.:]", value, maxsplit=1)
    return f"{hours.zfill(2)}:{minute.ljust(2, '0')}"


def minutes(value):
    hours, minute = map(int, time_text(value).split(":"))
    return hours * 60 + minute


def clock(value):
    return f"{value // 60:02}:{value % 60:02}"


def interval(value):
    match = HOURS.fullmatch(value)
    return tuple(map(minutes, match.groups())) if match else None


def lesson_window(value):
    window = interval(value)
    if window:
        return window
    if re.fullmatch(r"(?:[01]?\d|2[0-3])[.:][0-5]\d?", value):
        return minutes(value), None
    return None


def window_text(start, end):
    return f"{clock(start)}–{clock(end)}" if end is not None else f"{clock(start)} · время начала"


def lesson_time(lesson):
    return window_text(lesson.start, lesson.end)


@dataclass(frozen=True)
class Lesson:
    slot: int
    start: int
    end: int | None
    title: str
    room: str
    teacher: str

    @property
    def key(self):
        identity = f"{self.slot}|{self.title.casefold()}"
        return blake2s(identity.encode("utf-8"), digest_size=10).hexdigest()


@dataclass(frozen=True)
class LessonEdit:
    cancelled: bool = False
    note: str = ""
    common_note: str = ""
    individual_note: bool = False
    cancelled_by: str = ""


@dataclass
class Day:
    lessons: list[Lesson]
    notes: list[str]
    published: bool = True
    edits: dict[str, LessonEdit] = field(default_factory=dict)
    slots: dict[int, tuple[int, int | None]] = field(default_factory=dict)
    subgroups: dict[Lesson, int] = field(default_factory=dict)


@dataclass
class Weekly:
    start: date
    end: date
    rows: list
    subject: int
    teacher: int
    room: int
    subgroup_column: int | None


@dataclass
class Dated:
    days: dict
    slots: dict[date, dict[int, tuple[int, int | None]]] = field(default_factory=dict)


@cache
def subgroup_reference():
    return json.loads((DATA / "subgroups.json").read_text(encoding="utf-8"))


def subgroup_numbers(value):
    value = re.sub(r"(?<=\d)\.0+(?!\d)", "", value.strip())
    if not SUBGROUP_NUMBERS.fullmatch(value):
        return ()
    return tuple(map(int, re.findall("[12]", value)))


def row_subgroups(row, column):
    return subgroup_numbers(row[column]) if column is not None and column < len(row) else ()


def tables_have_subgroups(tables):
    return any(
        isinstance(table, Weekly) and any(
            row[table.subject] and row_subgroups(row, table.subgroup_column) for row in table.rows
        )
        for table in tables
    )


def validate_office_archive(archive):
    entries = archive.infolist()
    if len(entries) > 3000 or sum(entry.file_size for entry in entries) > 48_000_000:
        raise ScheduleError("Слишком большой распакованный документ расписания.")


def workbook_sheets(data, filename):
    if filename.lower().endswith(".xls"):
        wheel = DATA / "sources" / "xlrd-2.0.2-py2.py3-none-any.whl"
        if wheel.is_file() and str(wheel) not in sys.path:
            sys.path.append(str(wheel))
        import xlrd
        try:
            book = xlrd.open_workbook(file_contents=data)
        except xlrd.XLRDError as exc:
            raise ScheduleError("Не удалось прочитать таблицу Excel.") from exc
        for sheet in book.sheets():
            if sheet.visibility == 0:
                yield [
                    [xlrd.xldate_as_datetime(cell.value, book.datemode)
                     if cell.ctype == xlrd.XL_CELL_DATE else cell.value for cell in sheet.row(i)]
                    for i in range(sheet.nrows)
                ], {}
        return
    with ZipFile(BytesIO(data)) as archive:
        validate_office_archive(archive)
    book = load_workbook(BytesIO(data), data_only=True)
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state != "visible":
                continue
            merged = {}
            for cells in sheet.merged_cells.ranges:
                if cells.min_col == cells.max_col and cells.max_row <= 1200:
                    value = sheet.cell(cells.min_row, cells.min_col).value
                    for row in range(cells.min_row + 1, cells.max_row + 1):
                        merged[row - 1, cells.min_col - 1] = value
            yield list(sheet.iter_rows(max_row=min(sheet.max_row, 1200),
                                       max_col=min(sheet.max_column, 50), values_only=True)), merged
    finally:
        book.close()


def semester_range(header):
    for line in header:
        if "теоретическ" not in line.lower():
            continue
        match = PERIOD.search(line)
        if not match:
            continue
        first, last = (list(map(int, value.split("."))) for value in match.groups())
        if len(last) == 3:
            end = full_date(match[2])
        else:
            academic = re.search(r"(20\d\d)\s*[-–]\s*(20\d\d)", " ".join(header))
            if not academic:
                continue
            end = date(int(academic[1 if last[1] >= 8 else 2]), last[1], last[0])
        start = (full_date(match[1]) if len(first) == 3 else
                 date(end.year - (first[1] > end.month), first[1], first[0]))
        return start, end
    return None


def sheet_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean(value)
    match = re.search(r"\b\d{1,2}\.\d{1,2}\.(?:20\d\d|\d{2})\b", text)
    return full_date(match[0]) if match else None


def dated_sheet(rows, merged, index, subject):
    days = {}
    slots = {}
    current = None
    slot = 0
    for number, row in enumerate(rows[index + 2:], index + 2):
        raw_date = row[subject - 2]
        day = sheet_date(raw_date)
        if day:
            current, slot = day, 0
            days.setdefault(day, [])
        elif clean(raw_date):
            current = None
        window = lesson_window(clean(row[subject - 1]))
        if current is None or not window:
            continue
        slot += 1
        slots.setdefault(current, {})[slot] = window
        title = clean(row[subject])
        if not title:
            continue
        details = [clean(row[col] or merged.get((number, col))) if col < len(row) else ""
                   for col in (subject + 1, subject + 2)]
        days[current].append(Lesson(slot, *window, title, *details))
    return Dated(days, slots) if days else None


def class_tables(data, group=DEFAULT, filename="schedule.xlsx"):
    result = []
    for raw, merged in workbook_sheets(data, filename):
        rows = [list(map(clean, row)) for row in raw]
        for index, row in enumerate(rows):
            headers = [cell.lower() for cell in row]
            if "дата" in headers and "время" in headers:
                subject = next((i for i, cell in enumerate(row) if normalize(cell).startswith(normalize(group.code))), None)
                if subject is not None and subject >= 2:
                    table = dated_sheet(raw, merged, index, subject)
                    if table:
                        result.append(table)
                continue
            if "дисциплина" not in headers or not any(label.startswith("дни") for label in headers):
                continue
            header = [cell for line in rows[:index] for cell in line]
            dates = semester_range(header)
            if not dates or not any(normalize(group.code) in normalize(cell) for cell in header):
                continue
            subject = headers.index("дисциплина")
            room = next(i for i, label in enumerate(headers) if label.startswith("ауд"))
            teacher = next(i for i, label in enumerate(headers)
                           if "преподавател" in label or label.startswith("ф.и.о"))
            subgroup_column = next((i for i, label in enumerate(headers)
                                    if re.sub(r"[\s№./\\-]", "", label) in
                                    {"пгр", "подгруппы", "подгруппа", "пгруппы"}), None)
            result.append(Weekly(*dates, rows[index + 1:], subject, teacher, room, subgroup_column))
            break
    if not result:
        raise ScheduleError("Не удалось найти действующий лист с расписанием группы.")
    return result


def classes_for(day, tables, subgroup, group=DEFAULT):
    dated = [table for table in tables if isinstance(table, Dated)]
    exact = [lesson for table in dated for lesson in table.days.get(day, [])]
    if any(day in table.days for table in dated):
        slots = {slot: window for table in dated for slot, window in table.slots.get(day, {}).items()}
        return Day(list(dict.fromkeys(exact)), [], slots=slots)
    matching = [table for table in tables if isinstance(table, Weekly) and table.start <= day <= table.end]
    if not matching:
        covered = any(min(table.days) <= day <= max(table.days) for table in dated)
        return Day([], [], published=covered)
    table = max(matching, key=lambda item: item.start)
    rows, subject, teacher, room = table.rows, table.subject, table.teacher, table.room
    lessons, notes = [], []
    lesson_groups = {}
    slots = {}
    published_slots = set()
    weekday = None
    window = None
    slot = 0
    for row in rows:
        if row[0] in WEEKDAYS:
            weekday = WEEKDAYS.index(row[0])
            window = None
            slot = 0
        if weekday != day.weekday():
            continue
        if row[1]:
            window = lesson_window(row[1])
            if window:
                slot += 1
                slots[slot] = window
        if not window or not row[subject]:
            continue
        match = LESSON.match(row[subject])
        dates, title = match.groups() if match else ("", row[subject])
        parity = PARITY.search(title)
        groups = row_subgroups(row, table.subgroup_column)
        location = row[room]
        applies = True
        if parity:
            title = title[:parity.start()]
            even = day.isocalendar().week % 2 == 0
            first_parity_is_even = not parity[1].lower().startswith("не")
            if parity[2]:
                position = int(even != first_parity_is_even)
                rooms = re.split(r"\s+[/\\]\s+|[/\\](?=к\s*\d)", location, flags=re.I)
                if len(groups) == 2:
                    groups = (groups[position],)
                if len(rooms) == 2:
                    location = rooms[position]
            else:
                applies = even == first_parity_is_even
        title = title.replace("\\", "/")
        in_subgroup = subgroup is None or not groups or subgroup in groups
        if applies and (not dates or in_ranges(day, dates)):
            published_slots.add(slot)
            if in_subgroup:
                lesson = Lesson(slot, *window, title, location, row[teacher])
                lessons.append(lesson)
                lesson_groups.setdefault(lesson, set()).update(groups or (1, 2))
        # The separate date column records the credit assessment.
        if teacher > subject + 2:
            note = row[subject + 2]
            if note and in_subgroup:
                if re.fullmatch(rf"{RANGE}(?:\s*[,;]\s*{RANGE})*", note):
                    if in_ranges(day, note):
                        notes.append(f"⚠️ {title} · зачёт {note}")
                else:
                    notes.append(f"⚠️ {title} · заметка МАУ «{note}»")

    # Fill only slots absent from the workbook on that date, using dated subgroup entries.
    day_key = day.isoformat()
    parity_key = "odd" if day.isocalendar().week % 2 else "even"
    for entry in subgroup_reference() if group.code == GROUP else []:
        slot = entry["slot"]
        if (entry["group"] == subgroup and entry["dow"] == day.isoweekday()
                and entry["from"] <= day_key <= entry["to"]
                and entry.get("parity", parity_key) == parity_key
                and slot in slots and slot not in published_slots):
            title = f"{entry['subject']} ({entry['type']})"
            lesson = Lesson(slot, *slots[slot], title, entry["room"], entry["teacher"])
            lessons.append(lesson)
            lesson_groups.setdefault(lesson, set()).add(subgroup)
    if group == DEFAULT and day == INFO_CREDIT_DAY:
        for lesson in lessons:
            if lesson.title.casefold() == "информатика (л)":
                credit = f"⚠️ {lesson.title} · зачёт"
                if not any(note.startswith(credit) for note in notes):
                    notes.append(f"{credit} {day:%d.%m}")
                break
    return Day(sorted(set(lessons), key=lambda item: (item.start, item.title)),
               list(dict.fromkeys(notes)), slots=slots,
               subgroups={lesson: next(iter(groups)) for lesson, groups in lesson_groups.items() if len(groups) == 1})


def credit_dates(note, start, end):
    limit = end + timedelta(days=31)
    for value in re.split(r"\s*[,;]\s*", note):
        if not re.fullmatch(COURSE_DATE, value):
            continue
        values = [value] if value.count(".") == 2 else [
            f"{value}.{year}" for year in range(start.year, limit.year + 1)
        ]
        for candidate in values:
            try:
                day = full_date(candidate)
            except ValueError:
                continue
            if start <= day <= limit:
                yield day


@dataclass(frozen=True)
class CreditDetails:
    when: str
    room: str
    teacher: str
    regular_slot: bool = False
    cancelled: bool = False

    def __str__(self):
        fields = [f"🕒 {self.when or 'Время не указано'}", f"📍 {self.room or 'Кабинет не указан'}"]
        if self.teacher:
            fields.append(f"👤 {self.teacher}")
        if self.regular_slot and (self.when or self.room):
            fields.append("по расписанию пары")
        return " · ".join(fields)


def assessment_completed(day, title, details, now):
    if (details.cancelled or ASSESSMENT_CANCELLATION.search(title)
            or title.casefold().startswith("консультация:")):
        return False
    local = now.astimezone(MOSCOW)
    window = interval(details.when) if not details.regular_slot else None
    if not window or not all(0 <= value < 1440 for value in window):
        return local.date() > day
    start, end = window
    ends = datetime.combine(day, datetime.min.time(), tzinfo=MOSCOW)
    ends += timedelta(minutes=end, days=int(end < start))
    return local >= ends


def credit_entries(tables, subgroup, group):
    entries = {}
    weekly_days = set()
    for table in tables:
        if isinstance(table, Dated):
            for day, lessons in table.days.items():
                for lesson in lessons:
                    if CREDIT.search(lesson.title):
                        entries[(day, lesson.title)] = CreditDetails(lesson_time(lesson), lesson.room, lesson.teacher)
            continue
        subject = table.subject
        weekday = window = None
        for row in table.rows:
            if row[0] in WEEKDAYS:
                weekday = WEEKDAYS.index(row[0])
                window = None
            if row[1]:
                window = lesson_window(row[1])
            raw_title = row[subject]
            match = LESSON.match(raw_title)
            title = match[2] if match else raw_title
            if not title:
                continue
            if CREDIT.search(title):
                weekly_days.update(table.start + timedelta(days=offset)
                                   for offset in range((table.end - table.start).days + 1))
            if table.teacher <= subject + 2:
                continue
            parity = PARITY.search(title)
            clean_title = (title[:parity.start()] if parity else title).replace("\\", "/")
            groups = row_subgroups(row, table.subgroup_column)
            for day in credit_dates(row[subject + 2], table.start, table.end):
                selected, room = groups, row[table.room]
                if parity and parity[2]:
                    first_even = not parity[1].lower().startswith("не")
                    position = int((day.isocalendar().week % 2 == 0) != first_even)
                    if len(groups) == 2:
                        selected = (groups[position],)
                    rooms = re.split(r"\s+[/\\]\s+|[/\\](?=к\s*\d)", room, flags=re.I)
                    if len(rooms) == 2:
                        room = rooms[position]
                if subgroup is None or not selected or subgroup in selected:
                    when = window_text(*window) if window else ""
                    entries[(day, clean_title)] = CreditDetails(
                        when, room, row[table.teacher], regular_slot=weekday != day.weekday()
                    )

    if group == DEFAULT:
        weekly_days.add(INFO_CREDIT_DAY)
    for day in sorted(weekly_days):
        for lesson in classes_for(day, tables, subgroup, group).lessons:
            if CREDIT.search(lesson.title) or (
                group == DEFAULT and day == INFO_CREDIT_DAY and lesson.title.casefold() == "информатика (л)"
            ):
                entries[(day, lesson.title)] = CreditDetails(lesson_time(lesson), lesson.room, lesson.teacher)
    return entries


def adjacent_class_days(day, tables, subgroup, group):
    ranges = [(table.start, table.end) if isinstance(table, Weekly)
              else (min(table.days), max(table.days)) for table in tables
              if isinstance(table, Weekly) or table.days]
    candidates = set()
    for start, end in ranges:
        start, end = max(start, date(1900, 1, 1)), min(end, date(2100, 12, 31))
        candidates.update(start + timedelta(days=offset) for offset in range((end - start).days + 1))
    previous = next((candidate for candidate in sorted(candidates, reverse=True)
                     if candidate < day and classes_for(candidate, tables, subgroup, group).lessons), None)
    following = next((candidate for candidate in sorted(candidates)
                      if candidate > day and classes_for(candidate, tables, subgroup, group).lessons), None)
    return previous, following


def exam_rows(name, data):
    if name.lower().endswith(".docx"):
        with ZipFile(BytesIO(data)) as doc:
            validate_office_archive(doc)
            try:
                xml = fromstring(doc.read("word/document.xml"))
            except (ParseError, DefusedXmlException) as exc:
                raise ScheduleError("Некорректный XML в расписании сессии.") from exc
        return [
            [clean(" ".join(t.text or "" for t in cell.findall(".//w:t", WORD_NS)))
             for cell in row.findall("w:tc", WORD_NS)]
            for row in xml.findall(".//w:tr", WORD_NS)
        ]
    story = main_story(data)
    tables = story.partition("Дисциплина\x07")[2]
    return [[clean(cell) for cell in match.groups()] for match in DOC_ROW.finditer(tables)]


def exam_events(name, data, *, credits=False):
    events = []
    for cells in exam_rows(name, data):
        if len(cells) < 8 or (cells[0] and not cells[0].rstrip(".").isdigit()):
            continue
        title = cells[1]
        if credits and not CREDIT.search(title):
            continue
        for index, kind in [(2, "Консультация"), (5, "Экзамен")]:
            if credits and index == 2:
                continue
            day, start, room = cells[index:index + 3]
            match = re.search(EXAM_DATE, day)
            if match:
                event_date = full_date(match[0])
                when = time_text(start) if re.fullmatch(r"\d{1,2}[.:]\d{2}", start) else start
                teacher = cells[8] if len(cells) > 8 else ""
                label = title if credits else f"{kind}: {title}"
                cancelled = any(ASSESSMENT_CANCELLATION.search(field) for field in (title, day, start, room))
                events.append((event_date, when, label, CreditDetails(when, room, teacher, cancelled=cancelled)))
    if not events and not credits:
        raise ScheduleError("Файл сессии есть, но даты в нём не удалось разобрать.")
    return sorted(set(events), key=lambda event: (event[0], event[1], event[2], str(event[3])))


def group_file(archive_bytes, extensions, group=GROUP):
    with ZipFile(BytesIO(archive_bytes)) as archive:
        for entry in archive.infolist():
            path = PurePosixPath(entry.filename)
            names = {normalize(re.sub(r"\s+Монч$", "", name, flags=re.I))
                     for name in path.stem.split(",")}
            if normalize(group) in names and path.suffix.lower() in extensions:
                if entry.file_size > 4_000_000:
                    raise ScheduleError("Файл расписания превышает ожидаемый размер.")
                return path.name, archive.read(entry)
    return None


@cache
def snapshot_has_subgroups(group):
    snapshot = DATA / "sources" / f"{group.classes}.zip"
    if not snapshot.is_file():
        return False
    try:
        selected = group_file(snapshot.read_bytes(), CLASS_EXTENSIONS, group.code)
        return bool(selected and tables_have_subgroups(class_tables(selected[1], group, selected[0])))
    except (ScheduleError, OSError, BadZipFile, InvalidFileException, ValueError, StopIteration):
        return False


def download_archive(share):
    request = Request(CLOUD + share + "/download", headers={"User-Agent": "MAU-ScheduleBot/1.0"})
    with urlopen(request, timeout=15) as response:
        data = response.read(16_000_001)
    if len(data) > 16_000_000:
        raise ScheduleError("Архив МАУ превышает ожидаемый размер.")
    with ZipFile(BytesIO(data)) as archive:
        archive.infolist()
    return data


class Mau:
    def __init__(self, store=None):
        self.store = store
        self.archives = {}
        self.parsed = {}
        self.class_source = None
        self.exam_source = None

    def archive(self, share):
        if self.store is not None:
            return self.saved_archive(share)
        cached = self.archives.get(share)
        if cached and monotonic() < cached[0]:
            return cached[1:]
        try:
            data = download_archive(share)
            entry = (monotonic() + 180, data, datetime.now(MOSCOW))
        except (OSError, BadZipFile, ScheduleError) as exc:
            local = DATA / "sources" / f"{share}.zip"
            if cached:
                entry = (monotonic() + 60, cached[1], cached[2])
            elif local.is_file():
                entry = (monotonic() + 60, local.read_bytes(), SNAPSHOT_DATE)
            else:
                raise ScheduleError("Сейчас не удалось скачать расписание с сайта МАУ.") from exc
        self.archives[share] = entry
        return entry[1:]

    def saved_archive(self, share):
        revision = self.store.revision(share)
        _, _, checked, problem, _, _ = self.store.state(share)
        cached = self.archives.get(share)
        if cached and cached[0] == revision:
            return cached[1], source_stamp(cached[2], checked, problem)
        stored = self.store.read(share) if revision is not None else None
        if stored:
            revision, data = stored
            stamp = datetime.fromisoformat(revision)
            stamp = stamp.astimezone(MOSCOW) if stamp.tzinfo else stamp.replace(tzinfo=MOSCOW)
        else:
            snapshot = DATA / "sources" / f"{share}.zip"
            if not snapshot.is_file():
                if problem == "coverage_loss":
                    raise ScheduleError("Расписание опубликовано не полностью. Идёт проверка.")
                if problem == "empty_source":
                    raise ScheduleError("В источнике пока нет расписания. Повтор через час.")
                raise ScheduleError("Источник МАУ временно недоступен. Повтор через час." if problem else
                                    "Ожидается первая загрузка расписания МАУ.")
            data = snapshot.read_bytes()
            stamp = SNAPSHOT_DATE
        self.archives[share] = (revision, data, stamp)
        return data, source_stamp(stamp, checked, problem)

    def load(self, group, share, extensions, parser, kind):
        data, source = self.archive(share)
        key = (group.code, kind)
        cached = self.parsed.get(key)
        if cached and cached[0] is data:
            return cached[1], source
        try:
            selected = group_file(data, extensions, group.code)
            result = parser(*selected) if selected else None
        except (BadZipFile, InvalidFileException, ParseError, DefusedXmlException, StructError,
                KeyError, IndexError, ValueError, StopIteration, UnicodeError) as exc:
            raise ScheduleError("Не удалось прочитать расписание. Возможно, МАУ изменил формат файла.") from exc
        self.parsed[key] = (data, result)
        return result, source

    def has_subgroups(self, group):
        if self.store is not None and self.store.revision(group.classes) is not None:
            try:
                return tables_have_subgroups(self.classes(group))
            except ScheduleError:
                return snapshot_has_subgroups(group)
        cached = self.parsed.get((group.code, "classes"))
        return tables_have_subgroups(cached[1] or []) if cached else snapshot_has_subgroups(group)

    def classes(self, group=DEFAULT):
        tables, self.class_source = self.load(
            group, group.classes, CLASS_EXTENSIONS,
            lambda name, data: class_tables(data, group, name), "classes",
        )
        if tables is None:
            raise ScheduleError("МАУ пока не опубликовал расписание занятий этой группы.")
        return tables

    def has_exams(self, group=DEFAULT):
        try:
            return bool(self.exams(group))
        except ScheduleError:
            return False

    def session_credits(self, group):
        if not group.exams or self.store is None or self.store.revision(group.exams) is None:
            return [], None
        events, source = self.load(group, group.exams, {".doc", ".docx"},
                                   lambda name, data: exam_events(name, data, credits=True), "session_credits")
        return events or [], source

    def exams(self, group=DEFAULT):
        self.exam_source = None
        if group.exams:
            # Packaged example files must not make the session button visible.
            if self.store is None or self.store.revision(group.exams) is None:
                return None
            events, self.exam_source = self.load(group, group.exams, {".doc", ".docx"}, exam_events, "exams")
            return events
        if group.form != "Очная":
            events = []
            for table in self.classes(group):
                if not isinstance(table, Dated):
                    continue
                for day, lessons in table.days.items():
                    for lesson in lessons:
                        if re.search(r"экзамен|консультац|зач[её]т", lesson.title, re.I):
                            details = CreditDetails(lesson_time(lesson), lesson.room, lesson.teacher)
                            events.append((day, clock(lesson.start), lesson.title, details))
            self.exam_source = self.class_source
            return sorted(set(events), key=lambda event: (event[0], event[1], event[2], str(event[3]))) or None
        return None


def date_label(day):
    return f"{WEEKDAYS[day.weekday()]} · {day:%d.%m.%Y}"


def lesson_details(lesson, *, compact=False):
    return "  ·  ".join(filter(None, [
        (lesson.room if lesson.room.casefold().startswith("ауд") else f"Ауд. {lesson.room}")
        if lesson.room and compact else f"📍 {lesson.room}" if lesson.room else "",
        lesson.teacher if compact else f"👤 {lesson.teacher}" if lesson.teacher else "",
    ]))


class CheckedTimestamp(datetime):
    """Timestamp of accepted content, with the most recent download status."""


class CheckedDate(date):
    """Preserve snapshot precision when a remote check failed."""


def source_stamp(stamp, checked, problem):
    if isinstance(stamp, date) and not isinstance(stamp, datetime) and problem:
        result = CheckedDate(stamp.year, stamp.month, stamp.day)
        result.problem = problem
        return result
    if not isinstance(stamp, datetime):
        return stamp
    result = CheckedTimestamp.fromtimestamp(stamp.timestamp(), stamp.tzinfo)
    result.checked = datetime.fromisoformat(checked) if checked else None
    result.problem = problem
    return result


def updated_label(source):
    fmt = "%d.%m.%Y %H:%M" if isinstance(source, datetime) else "%d.%m.%Y"
    label = f"ℹ️ Обновлено: {source:{fmt}}"
    if getattr(source, "problem", None):
        return label + " · последняя сохранённая версия"
    checked = getattr(source, "checked", None)
    if checked and checked.date() != source.date():
        label += f" · проверено {checked:%d.%m %H:%M}"
    return label


def cancellation_text(cancelled_by, *, subgroup=None):
    actor = {"steward": " (правка от старосты)", "teacher": " преподавателем",
             "admin": " (правка от администратора)"}.get(cancelled_by, "")
    scope = f"Подгруппа {subgroup} · " if subgroup is not None else ""
    return f"❌ {scope}Пара отменена{actor}"


class ScheduleText(str):
    """Plain text with markup ranges in Python character offsets."""

    def __new__(cls, text, spans):
        result = super().__new__(cls, text)
        result.spans = spans
        return result


def join_schedule_text(parts, separator="\n\n"):
    parts = list(parts)
    spans = []
    offset = 0
    for part in parts:
        spans.extend((start + offset, end + offset, opening, closing)
                     for start, end, opening, closing in getattr(part, "spans", ()))
        offset += len(part) + len(separator)
    text = separator.join(parts)
    return ScheduleText(text, spans) if spans else text


def schedule_note(note, *, label=None):
    quote = ScheduleText(note, [(0, len(note), "<blockquote>", "</blockquote>")])
    return join_schedule_text((label or "📝 Заметка:", quote), "\n")


def schedule_bold(text):
    return ScheduleText(text, [(0, len(text), "<b>", "</b>")])


def schedule_link(label, url):
    opening = f'<a href="{escape(url, quote=True)}">'
    return ScheduleText(label, [(0, len(label), opening, "</a>")])


def section_heading(label):
    icon, _, title = label.partition(" ")
    return schedule_bold(f"{icon} ›› {title.rstrip('.:')}")


def slice_schedule_text(text, start, end):
    part = text[start:end]
    spans = [(max(first, start) - start, min(last, end) - start, opening, closing)
             for first, last, opening, closing in getattr(text, "spans", ()) if first < end and last > start]
    return ScheduleText(part, spans) if spans else part


def telegram_schedule_payload(text):
    if not isinstance(text, ScheduleText):
        return {"text": text}
    parts = []
    cursor = 0
    for start, end, opening, closing in text.spans:
        parts.extend((escape(text[cursor:start], quote=False), opening,
                      escape(text[start:end], quote=False), closing))
        cursor = end
    parts.append(escape(text[cursor:], quote=False))
    return {"text": "".join(parts), "parse_mode": "HTML"}


def day_block(heading, schedule, *, show_windows=False, show_notes=True):
    lines = [heading]
    if not schedule.published:
        lines.append("На эту дату нет опубликованного расписания.")
    elif not schedule.lessons:
        lines.append("Пар по расписанию нет.")
    previous_slot = None
    for lesson in schedule.lessons:
        if show_windows and previous_slot is not None:
            for slot in range(previous_slot + 1, lesson.slot):
                window = schedule.slots.get(slot)
                when = f" · {window_text(*window)}" if window else ""
                lines.append(f"{slot}-я пара{when}\n❌ Нет пары")
        previous_slot = lesson.slot
        group = schedule.subgroups.get(lesson)
        title = lesson.title + (f" · {group}-я подгр." if group else "")
        item = [schedule_bold(f"{lesson_time(lesson)} · {lesson.slot}-я пара"), title]
        edit = schedule.edits.get(lesson.key, LessonEdit())
        if edit.cancelled:
            item.append(cancellation_text(edit.cancelled_by))
        details = lesson_details(lesson, compact=True)
        if details:
            item.append(details)
        if edit.common_note:
            item.append(schedule_note(edit.common_note))
        if edit.note and edit.note != edit.common_note:
            item.append(schedule_note(edit.note))
        lines.append(join_schedule_text(item, "\n"))
    if show_notes:
        lines.extend(schedule.notes)
    return join_schedule_text(lines)


def day_progress(schedule, now):
    # Parallel entries for the same pair count once. Never infer an unknown end.
    ends = {}
    for lesson in schedule.lessons:
        if not schedule.edits.get(lesson.key, LessonEdit()).cancelled:
            ends.setdefault(lesson.slot, []).append(lesson.end)
    if not ends or any(None in values for values in ends.values()):
        return ""
    local = now.astimezone(MOSCOW)
    minute = local.hour * 60 + local.minute
    done = sum(max(values) <= minute for values in ends.values())
    total = len(ends)
    filled = 10 * done // total
    return f"{'▰' * filled}{'▱' * (10-filled)} {100*done//total}% · {done}/{total}"


def day_message(day, schedule, subgroup, source=None, group=DEFAULT, *, upcoming=None, group_name=None, now=None):
    parity = "нечётная" if day.isocalendar().week % 2 else "чётная"
    scope = f"подгруппа {subgroup} · " if subgroup is not None else ""
    heading = join_schedule_text((section_heading(f"📅 {date_label(day)}"), SCHEDULE_DIVIDER,
                                  f"{group_name or group.name} · {group.course} курс · {scope}{parity} неделя"), "\n")
    if now and day == now.astimezone(MOSCOW).date() and (progress := day_progress(schedule, now)):
        heading = join_schedule_text((heading, schedule_bold(progress)), "\n")
    text = day_block(heading, schedule, show_windows=True, show_notes=False)
    footer = []
    if upcoming:
        footer.append(f"\nБлижайшие занятия — {date_label(upcoming)}.")
    if schedule.notes:
        footer.extend((SCHEDULE_DIVIDER, *schedule.notes))
    if source:
        footer.extend((SCHEDULE_DIVIDER, updated_label(source)))
    return join_schedule_text((text, *footer), "\n")


class WeekText(ScheduleText):
    """A weekly view already fitted to one platform message."""
    LIMIT = 4000


def compact_day(schedule, *, teachers):
    lines = []
    for lesson in schedule.lessons:
        edit = schedule.edits.get(lesson.key, LessonEdit())
        group = schedule.subgroups.get(lesson)
        title = lesson.title + (f" · {group}-я подгр." if group else "")
        when = schedule_bold(f"{lesson.slot}. {lesson_time(lesson)}")
        lines.append(join_schedule_text((when, title), " · "))
        if edit.cancelled:
            lines.append(cancellation_text(edit.cancelled_by))
        details = lesson_details(lesson, compact=True) if teachers else lesson.room
        if details:
            lines.append(details)
        if edit.note or edit.common_note:
            lines.append("📝 Заметка к паре")
    if not schedule.lessons:
        lines.append("Пар нет." if schedule.published else "Расписание не опубликовано.")
    if schedule.notes:
        lines.append("📝 Заметка на день")
    return join_schedule_text(lines, "\n")


def day_summary(schedule):
    if not schedule.lessons:
        return compact_day(schedule, teachers=False)
    edits = [schedule.edits.get(item.key, LessonEdit()) for item in schedule.lessons]
    cancelled = sum(bool(edit.cancelled) for edit in edits)
    active = [item for item, edit in zip(schedule.lessons, edits) if not edit.cancelled]
    parts = []
    if active:
        parts.append(f"Занятий: {len(active)} · начало в {clock(min(item.start for item in active))}")
    if cancelled:
        parts.append(f"❌ Отменено: {cancelled}")
    if schedule.notes or any(edit.note or edit.common_note for edit in edits):
        parts.append("📝 Есть заметки")
    return " · ".join(parts)


def week_message(days, subgroup, source, group_name, course, *, limit):
    from message_format import utf16_length

    monday, sunday = days[0][0], days[-1][0]
    parity = "нечётная" if monday.isocalendar().week % 2 else "чётная"
    scope = f"подгруппа {subgroup} · " if subgroup is not None else ""
    heading = section_heading(f"🗓 Неделя {monday:%d.%m}–{sunday:%d.%m.%Y}")
    info = f"{group_name} · {course} курс · {scope}{parity} неделя"
    for mode in ("full", "compact", "rooms", "summary"):
        blocks = [heading, SCHEDULE_DIVIDER, info]
        for day, schedule in days:
            title = section_heading(f"📅 {WEEKDAYS[day.weekday()]} · {day:%d.%m}")
            if mode == "full":
                block = day_block(title, schedule)
            else:
                body = (day_summary(schedule) if mode == "summary"
                        else compact_day(schedule, teachers=mode == "compact"))
                block = join_schedule_text((title, body), "\n")
            blocks.extend((SCHEDULE_DIVIDER, block))
        if mode != "full":
            blocks.extend((SCHEDULE_DIVIDER, "Подробности — по кнопкам дат ниже."))
        if source:
            blocks.extend((SCHEDULE_DIVIDER, updated_label(source)))
        text = join_schedule_text(blocks, "\n")
        if utf16_length(text) <= limit and len(text.spans) <= 90:
            return WeekText(text, text.spans), mode != "full"
    return WeekText(heading + "\nВыбери дату для просмотра расписания.", heading.spans), True


