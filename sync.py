from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import sqlite3
from time import sleep

from catalog import DATA, GROUPS
from schedule import Dated, WEEKDAYS, lesson_window
from schedule import CLASS_EXTENSIONS, MOSCOW, ScheduleError, class_tables, download_archive, exam_events, group_file

RETRY_DELAY = timedelta(hours=1)
EXAM_EXTENSIONS = {".doc", ".docx"}


class ScheduleStore:
    def __init__(self, database):
        self.database = database
        self.database.execute("""
            CREATE TABLE IF NOT EXISTS schedule_archives (
                share TEXT PRIMARY KEY,
                period TEXT NOT NULL,
                fetched_at TEXT NOT NULL,
                archive BLOB NOT NULL
            )
        """)

        self.database.execute("""
            CREATE TABLE IF NOT EXISTS schedule_source_state (
                share TEXT PRIMARY KEY, digest TEXT, coverage TEXT, checked_at TEXT,
                error TEXT, pending_digest TEXT, approved_digest TEXT, review_since TEXT
            )
        """)

        if "missing_groups" not in {row[1] for row in self.database.execute("PRAGMA table_info(schedule_source_state)")}:
            self.database.execute("ALTER TABLE schedule_source_state ADD COLUMN missing_groups TEXT")

    def state(self, share):
        return self.database.execute("""
            SELECT digest,coverage,checked_at,error,pending_digest,approved_digest
            FROM schedule_source_state WHERE share=?
        """, (share,)).fetchone() or (None,) * 6

    def failure(self, share, now, reason, pending=None, missing=()):
        with self.database:
            self.database.execute("""
                INSERT INTO schedule_source_state(share,error,pending_digest,review_since,missing_groups) VALUES(?,?,?,?,?)
                ON CONFLICT(share) DO UPDATE SET error=excluded.error,missing_groups=excluded.missing_groups,
                    review_since=CASE WHEN pending_digest IS excluded.pending_digest
                                      THEN COALESCE(review_since, excluded.review_since)
                                      ELSE excluded.review_since END,
                    pending_digest=excluded.pending_digest,
                    approved_digest=CASE WHEN approved_digest=excluded.pending_digest THEN approved_digest END
            """, (share, reason, pending, now.isoformat(), json.dumps(sorted(missing))))

    def period(self, share):
        row = self.database.execute("SELECT period FROM schedule_archives WHERE share=?", (share,)).fetchone()
        return row[0] if row else None

    def revision(self, share):
        row = self.database.execute("SELECT fetched_at FROM schedule_archives WHERE share=?", (share,)).fetchone()
        return row[0] if row else None

    def class_revisions(self):
        class_sources = {group.classes for group in GROUPS.values()}
        return tuple(row for row in self.database.execute(
            "SELECT share,fetched_at FROM schedule_archives ORDER BY share") if row[0] in class_sources)

    def read(self, share):
        return self.database.execute(
            "SELECT fetched_at, archive FROM schedule_archives WHERE share=?", (share,)
        ).fetchone()

    def save(self, share, period, now, data, *, revalidate=False, coverage=None, digest=None, notices=()):
        with self.database:
            current = self.period(share)
            if current is not None and (current > period or current == period and not revalidate):
                return False
            digest = digest or sha256(data).hexdigest()
            old_digest = self.state(share)[0]
            if old_digest is None and current is not None:
                old_digest = sha256(self.read(share)[1]).hexdigest()
            self.database.execute("""
                INSERT INTO schedule_source_state(share,digest,coverage,checked_at) VALUES(?,?,?,?)
                ON CONFLICT(share) DO UPDATE SET digest=excluded.digest,
                    coverage=COALESCE(excluded.coverage,coverage),checked_at=excluded.checked_at,
                    error=NULL,pending_digest=NULL,approved_digest=NULL,review_since=NULL,missing_groups=NULL
            """, (share, digest, json.dumps(sorted(coverage)) if coverage is not None else None, now.isoformat()))
            if old_digest == digest:
                self.database.execute("UPDATE schedule_archives SET period=? WHERE share=? AND period < ?",
                                      (period, share, period))
                return False
            changed = self.database.execute("""
                INSERT INTO schedule_archives (share, period, fetched_at, archive)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(share) DO UPDATE SET period=excluded.period,
                    fetched_at=excluded.fetched_at, archive=excluded.archive
                WHERE excluded.period > schedule_archives.period
                   OR (? AND excluded.period = schedule_archives.period
                         AND excluded.archive <> schedule_archives.archive)
            """, (share, period, now.isoformat(), data, revalidate))
            if changed.rowcount and notices:
                self.database.executemany("""
                    INSERT INTO notification_outbox(chat,message,schedule_notice,queued_at)
                    VALUES(?,?,?,unixepoch())""", notices)
            return bool(changed.rowcount)


def current_period(now):
    return now.astimezone(MOSCOW).replace(minute=0, second=0, microsecond=0).isoformat()


def catalog_sources():
    sources = defaultdict(list)
    for group in GROUPS.values():
        sources[group.classes].append((group, "classes"))
        if group.exams:
            sources[group.exams].append((group, "exams"))
    return sources


def class_counts(tables):
    counts = Counter()
    for table in tables:
        if isinstance(table, Dated):
            counts.update({day.isoformat(): len(items) for day, items in table.days.items() if items})
            continue
        weekday = window = None
        for row in table.rows:
            if row[0] in WEEKDAYS:
                weekday = WEEKDAYS.index(row[0])
                window = None
            if row[1]:
                window = lesson_window(row[1])
            if weekday is not None and window and row[table.subject]:
                counts[f"{table.start}/{table.end}/{weekday}"] += 1
    return counts


def add_counts(coverage, kind, key, counts):
    if counts:
        coverage.add((kind, key))
        for bucket, count in counts.items():
            coverage.add((f"{kind}@{bucket}={count}", key))


def reduced(old, new):
    # Compare per date or weekly sheet and weekday, without storing names.
    def sizes(values):
        return {(label.rsplit("=", 1)[0], key): int(label.rsplit("=", 1)[1])
                for label, key in values if "@" in label}
    current = sizes(new)
    lost = {(label, key) for label, key in old - new if "@" not in label}
    for (bucket, key), count in sizes(old).items():
        if current.get((bucket, key), 0) < count:
            lost.add((bucket.partition("@")[0], key))
    return lost


def validate_archive(data, entries):
    coverage = set()
    has_part_time_classes = False
    found_part_time_classes = False
    for group, kind in entries:
        if kind == "classes":
            part_time = group.form == "Заочная"
            has_part_time_classes |= part_time
            selected = group_file(data, CLASS_EXTENSIONS, group.code)
            if not selected:
                if part_time:
                    continue
                raise ScheduleError(f"В архиве нет занятий: {group.name}, {group.course} курс, {group.profile}")
            name, content = selected
            tables = class_tables(content, group, name)
            if not tables:
                raise ScheduleError("В документе нет таблиц занятий.")
            add_counts(coverage, kind, group.id, class_counts(tables))
            found_part_time_classes |= part_time
        else:
            selected = group_file(data, EXAM_EXTENSIONS, group.code)
            if selected:
                counts = Counter((event[0].isoformat() + "/" + event[2].partition(":")[0])
                                 for event in exam_events(*selected))
                add_counts(coverage, kind, group.id, counts)
    if has_part_time_classes and not found_part_time_classes:
        raise ScheduleError("В архиве нет ни одного расписания заочных групп.")

    return coverage


def refresh_due(store, now, sources, retry_after, stop=None):
    period = current_period(now)
    for share, groups in sources.items():
        if stop is not None and stop.is_set():
            return
        if share in retry_after and now < retry_after[share]:
            continue
        try:
            previous = store.period(share)
            # A legacy archive can already carry this period without a successful
            # check recorded in schedule_source_state. Revalidate it once.
            recheck = previous == period and not store.state(share)[2]
            if previous is not None and previous >= period and not recheck:
                continue
            data = download_archive(share)
            digest = sha256(data).hexdigest()
            old_digest, raw_coverage, _, _, _, approved = store.state(share)
            old = {tuple(item) for item in json.loads(raw_coverage or "[]")}
            detailed = any("@" in label for label, _ in old)
            if digest == old_digest and raw_coverage is not None and (detailed or not old):
                coverage = old
            else:
                coverage = validate_archive(data, groups)
                if previous is None:
                    if not coverage:
                        retry_after[share] = now + RETRY_DELAY
                        store.failure(share, now, "empty_source")
                        continue
                    old = {(kind, group.id) for group, kind in groups}
                    snapshot = DATA / "sources" / f"{share}.zip"
                    if snapshot.is_file():
                        old = validate_archive(snapshot.read_bytes(), groups) or old
                elif not detailed and (old or raw_coverage is None):
                    old = validate_archive(store.read(share)[1], groups)
                if not coverage and not old and approved != digest:
                    retry_after[share] = now + RETRY_DELAY
                    store.failure(share, now, "empty_source")
                    continue
                missing = reduced(old, coverage)
                if missing and approved != digest:
                    retry_after[share] = now + RETRY_DELAY
                    store.failure(share, now, "coverage_loss", digest, missing)
                    print(f"МАУ: уменьшилось покрытие источника, групп: {len(missing)}", flush=True)
                    continue
            notices = ()
            if previous is not None and old_digest and digest != old_digest and any(k == "classes" for _, k in groups):
                from notifications import schedule_notices
                notices = schedule_notices(store.database, groups, store.read(share)[1], data, now)
            changed = store.save(share, period, now, data, revalidate=recheck,
                                 coverage=coverage, digest=digest, notices=notices)
        except Exception as exc:
            # A damaged file or failed download must leave the previous SQLite row intact.
            retry_after[share] = now + RETRY_DELAY
            store.failure(share, now, type(exc).__name__)
            print(f"МАУ: источник не обновился, повтор через час ({type(exc).__name__}).", flush=True)
        else:
            retry_after.pop(share, None)
            if changed:
                print(f"МАУ: обновлено содержимое источника за {period[:10]}.", flush=True)


def run_sync(database_path, teacher_index=None, stop=None, retry_after=None):
    sources = catalog_sources()
    if retry_after is None:
        retry_after = {}
    with closing(sqlite3.connect(database_path, timeout=10)) as database:
        store = ScheduleStore(database)
        from schedule import Mau
        from teacher_schedule import TeacherSchedule

        teachers = TeacherSchedule(Mau(store), teacher_index)
        teachers.refresh()
        while stop is None or not stop.is_set():
            refresh_due(store, datetime.now(MOSCOW), sources, retry_after, stop)
            if stop is not None and stop.is_set():
                return
            teachers.refresh()
            now = datetime.now(MOSCOW)
            delay = 60 - now.second - now.microsecond / 1_000_000
            if stop is None:
                sleep(delay)
            else:
                stop.wait(delay)
