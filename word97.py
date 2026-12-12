"""Read the main story from Word 97–2003 files used by MAU."""

from struct import unpack, unpack_from

END = 0xFFFFFFFE
FREE = 0xFFFFFFFF


def u32(data, at):
    return unpack_from("<I", data, at)[0]


def u16(data, at):
    return unpack_from("<H", data, at)[0]


def words(data):
    return unpack(f"<{len(data) // 4}I", data)


def streams(data, *names):
    if data[:8] != bytes.fromhex("d0cf11e0a1b11ae1"):
        raise ValueError("Ожидался документ Word .doc")
    sector_size = 1 << u16(data, 30)
    mini_size = 1 << u16(data, 32)
    if sector_size not in (512, 4096) or mini_size != 64:
        raise ValueError("Неизвестный формат контейнера Word")

    def sector(index):
        start = (index + 1) * sector_size
        part = data[start:start + sector_size]
        if len(part) != sector_size:
            raise ValueError("Повреждённый сектор Word")
        return part

    def chain(index, allocation, read):
        parts = []
        seen = set()
        while index != END:
            if index >= len(allocation) or index in seen:
                raise ValueError("Повреждённая цепочка Word")
            seen.add(index)
            parts.append(read(index))
            index = allocation[index]
        return b"".join(parts)

    fat_sectors = list(words(data[76:512]))
    next_difat = u32(data, 68)
    for _ in range(min(u32(data, 72), len(data) // sector_size)):
        if next_difat == END:
            break
        *indices, next_difat = words(sector(next_difat))
        fat_sectors.extend(indices)
    fat = tuple(
        entry for index in [i for i in fat_sectors if i != FREE][:u32(data, 44)]
        for entry in words(sector(index))
    )
    directory = chain(u32(data, 48), fat, sector)
    entries = {}
    for pos in range(0, len(directory), 128):
        entry = directory[pos:pos + 128]
        if entry[66] in (2, 5):
            name = entry[:u16(entry, 64) - 2].decode("utf-16-le")
            entries[name] = (u32(entry, 116), u32(entry, 120))
    root = chain(entries["Root Entry"][0], fat, sector)
    mini_fat = words(chain(u32(data, 60), fat, sector))

    def read_stream(name):
        first, size = entries[name]
        if size < u32(data, 56):
            return chain(first, mini_fat, lambda i: root[i * mini_size:(i + 1) * mini_size])[:size]
        return chain(first, fat, sector)[:size]

    return {name: read_stream(name) for name in names if name in entries}


def main_story(data):
    parts = streams(data, "WordDocument", "0Table", "1Table")
    word = parts["WordDocument"]
    flags = u16(word, 10)
    if flags & 0x0100:
        raise ValueError("Документ Word зашифрован")
    table = parts["1Table" if flags & 0x0200 else "0Table"]
    # MS-DOC sections 2.4.1 and 3.1. These offsets select the text piece table.
    start, size = unpack_from("<II", word, 0x1A2)
    clx = table[start:start + size]
    offset = 0
    while clx[offset] == 1:
        offset += 3 + u16(clx, offset + 1)
    if clx[offset] != 2:
        raise ValueError("В документе Word нет таблицы текста")
    length = u32(clx, offset + 1)
    plc = clx[offset + 5:offset + 5 + length]
    if len(plc) != length or length < 16 or (length - 4) % 12:
        raise ValueError("Повреждена таблица текста Word")
    count = (length - 4) // 12
    positions = words(plc[:4 * (count + 1)])
    last_character = u32(word, 0x4C)
    result = []
    for index in range(count):
        first, last = positions[index:index + 2]
        if first >= last_character:
            break
        characters = min(last, last_character) - first
        fc = u32(plc, 4 * (count + 1) + 8 * index + 2)
        compressed = bool(fc & 0x40000000)
        position = (fc & 0x3FFFFFFF) // (2 if compressed else 1)
        size = characters * (1 if compressed else 2)
        piece = word[position:position + size]
        if len(piece) != size:
            raise ValueError("Повреждён текст Word")
        result.append(piece.decode("cp1251" if compressed else "utf-16-le"))
    return "".join(result)
