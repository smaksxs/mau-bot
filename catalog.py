from dataclasses import dataclass
from hashlib import blake2s
import json
from pathlib import Path

DATA = Path(__file__).resolve().parent
GROUP = "АФ_ИСТ-ПАКб26о-1"
SITE = "https://www.arcticsu.ru/studentu/raspisanie/"
CLOUD = "https://cloud.arcticsu.ru/s/"
IST = "Информационные системы и технологии"


DIRECTION_LABELS = {
    IST: "ИСиТ",
    "Автоматизация технологических процессов и производств": "Автоматизация тех. процессов и производств",
    "Автоматизация технологических процессов промышленных предприятий": "Автоматизация тех. процессов промышленных предприятий",
}


def direction_label(direction):
    return DIRECTION_LABELS.get(direction, direction)


def group_profile(group):
    return "Геология и полезные ископаемые" if group.direction == "Геология" else direction_label(group.profile)


def direction_display(name, platform):
    return "Тех. Физика" if platform == "vk" and name == "Техническая физика" else name


def group_details(group, subgroup=None, *, platform="telegram"):
    first = f"{direction_display(group.name, platform)} · {group.course} курс · {group.form.lower()} форма"
    profile = direction_display(group_profile(group), platform)
    if profile:
        first += f"\nПрофиль: {profile}"
    if subgroup:
        first += f" · подгруппа {subgroup}"
    return first


@dataclass(frozen=True)
class Group:
    code: str
    direction: str
    profile: str
    course: int
    form: str
    classes: str
    exams: str = ""

    @property
    def id(self):
        return short_id(self.code)

    @property
    def name(self):
        return direction_label(self.direction)


def short_id(text):
    return blake2s(text.encode("utf-8"), digest_size=5).hexdigest()


GROUPS = {group.id: group for group in (
    Group(**row) for row in json.loads((DATA / "catalog.json").read_text(encoding="utf-8"))
    if row["form"] in {"Очная", "Заочная"}
)}
DEFAULT = next(group for group in GROUPS.values() if group.code == GROUP)
DIRECTIONS = {short_id(group.direction): group.direction for group in GROUPS.values()}


def normalize(code):
    key = "".join(code.casefold().split()).replace("–", "-").replace("ё", "е")
    if key[1:].startswith("бм-мцм"):
        key = key[0] + key[2:]
    return key
