import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

DEFAULT_CONFIG = {"enabled": False, "groups": []}
LOCAL_TZ = timezone(timedelta(hours=2))


def clock_minutes(value, allow_midnight=False):
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise ValueError("Время укажите в формате ЧЧ:ММ.")
    hour, minute = map(int, value.split(":"))
    if allow_midnight and hour == 24 and minute == 0:
        return 1440
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Некорректное время.")
    return hour * 60 + minute


def parse_window(text):
    parts = re.split(r"\s*[-–—]\s*", text.strip())
    if len(parts) != 2:
        raise ValueError("Введите окно проверки: 18:00 - 20:00 (Калининград).")
    start, end = parts
    if clock_minutes(start) == clock_minutes(end, True):
        raise ValueError("Начало и конец должны отличаться. Весь день: 00:00 - 24:00.")
    return start, end


WEEKDAYS = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
WEEKDAY_KEYS = tuple(map(str, range(len(WEEKDAYS))))


def window_for_day(group, day):
    overrides = group.get("weekday_windows", {})
    if day not in overrides:
        return group["window_start"], group["window_end"]
    value = overrides[day]
    return None if value is None else parse_window(value)


def window_starting_on(midnight, group):
    window = window_for_day(group, str(midnight.weekday()))
    if window is None:
        return None
    start, end = clock_minutes(window[0]), clock_minutes(window[1], True)
    return (midnight + timedelta(minutes=start),
            midnight + timedelta(minutes=end + (1440 if end < start else 0)))


def local_midnight(local):
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def active_window(timestamp, group):
    local = datetime.fromtimestamp(timestamp, LOCAL_TZ)
    midnight = local_midnight(local)
    today = window_starting_on(midnight, group)
    if today and today[0] <= local < today[1]:
        start, end = today
        if end > midnight + timedelta(days=1):
            tomorrow = window_starting_on(midnight + timedelta(days=1), group)
            if tomorrow:
                end = min(end, tomorrow[0])
        return start.timestamp(), end.timestamp()
    yesterday = window_starting_on(midnight - timedelta(days=1), group)
    if yesterday:
        start, end = yesterday
        # A new day's explicit window takes over from an overlapping overnight one.
        if today:
            end = min(end, today[0])
        if start <= local < end:
            return start.timestamp(), end.timestamp()
    return None


def next_check(timestamp, group):
    if active_window(timestamp, group):
        return timestamp
    local = datetime.fromtimestamp(timestamp, LOCAL_TZ)
    midnight = local_midnight(local)
    for offset in range(8):
        window = window_starting_on(midnight + timedelta(days=offset), group)
        if window and window[0] > local:
            return window[0].timestamp()
    return None


def parse_period(text):
    match = re.fullmatch(r"\s*(\d+)\s*(с|сек|секунд|s|м|мин|минут|m|h|ч|час|часов|д|дней|d)?\s*", text.casefold())
    if not match:
        raise ValueError("Введите период: 30 мин, 2 ч, 1 д. Число без единицы означает минуты.")
    amount, unit = int(match[1]), match[2] or "мин"
    seconds = amount * (1 if unit in ("с", "сек", "секунд", "s") else 3600 if unit in ("h", "ч", "час", "часов") else 86400 if unit in ("d", "д", "дней") else 60)
    if not 1 <= seconds <= 30 * 86400:
        raise ValueError("Период должен быть от 1 секунды до 30 дней.")
    return seconds


def period_label(seconds):
    if seconds % 60:
        return f"{seconds} сек."
    if seconds % 86400 == 0:
        return f"{seconds // 86400} д."
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч."
    return f"{seconds // 60} мин."


def money(value):
    try:
        result = Decimal(str(value).replace(",", "."))
        if not result.is_finite() or result < 0:
            raise ValueError
        return result
    except (InvalidOperation, ValueError):
        raise ValueError("API вернул некорректную цену поднятия.") from None


def validate_config(raw):
    if not isinstance(raw, dict) or type(raw.get("enabled", False)) is not bool or not isinstance(raw.get("groups", []), list):
        raise ValueError("Некорректная конфигурация групп.")
    groups, group_ids, item_ids = [], set(), set()
    if len(raw.get("groups", [])) > 100:
        raise ValueError("Не более 100 групп.")
    for row in raw.get("groups", []):
        if not isinstance(row, dict):
            raise ValueError("Группа должна быть объектом.")
        gid, name = row.get("id"), row.get("name")
        if not isinstance(gid, str) or not re.fullmatch(r"[a-f0-9]{12}", gid) or gid in group_ids:
            raise ValueError("Некорректный или повторяющийся ID группы.")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("Название группы: 1–80 символов.")
        group_ids.add(gid)
        interval = row.get("check_interval_seconds", row.get("interval_seconds", 30))
        position = row.get("position", 5)
        if position == 0 and "check_interval_seconds" not in row:
            position = 1
        if type(interval) is not int or not 1 <= interval <= 2592000:
            raise ValueError("Период группы: 1 секунда–30 дней.")
        if type(position) is not int or not 1 <= position <= 100000:
            raise ValueError("Порог позиции: 1–100000.")
        start, end = row.get("window_start", "18:00"), row.get("window_end", "20:00")
        if not isinstance(start, str) or not isinstance(end, str):
            raise ValueError("Время должно быть строкой ЧЧ:ММ.")
        start, end = parse_window(f"{start} - {end}")
        raw_week = row.get("weekday_windows", {})
        if not isinstance(raw_week, dict) or set(raw_week) - set(WEEKDAY_KEYS):
            raise ValueError("Некорректное расписание по дням недели.")
        week = {}
        for day in WEEKDAY_KEYS:
            if day not in raw_week:
                continue
            value = raw_week[day]
            if value is not None and not isinstance(value, str):
                raise ValueError("Время дня должно быть строкой ЧЧ:ММ - ЧЧ:ММ или выключено.")
            week[day] = None if value is None else " - ".join(parse_window(value))
        if type(row.get("enabled", False)) is not bool or not isinstance(row.get("items", []), list):
            raise ValueError("Некорректные настройки группы.")
        items = []
        if len(row.get("items", [])) > 500:
            raise ValueError("Не более 500 товаров в группе.")
        for item in row.get("items", []):
            if not isinstance(item, dict):
                raise ValueError("Товар должен быть объектом.")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,80}", item_id) or item_id in item_ids:
                raise ValueError("Некорректный ID товара или товар уже находится в другой группе.")
            item_ids.add(item_id)
            title = item.get("name", item_id)
            if not isinstance(title, str) or len(title) > 500:
                raise ValueError("Некорректное название товара.")
            items.append({"id": item_id, "name": title})
        groups.append(dict(id=gid, name=name.strip(), enabled=row.get("enabled", False) and row.get("mode", "links") == "links",
                           check_interval_seconds=interval, window_start=start, window_end=end,
                           position=position, items=items))
        if week:
            groups[-1]["weekday_windows"] = week
    return {"enabled": raw.get("enabled", False), "groups": groups}


def position_requires_bump(position, threshold):
    if type(position) is not int or position < 1:
        return None
    return position > threshold


class CatalogPositions:
    """Short-lived category scans in the same default order as the storefront."""

    def __init__(self, account, page_size=24, max_pages=20):
        self.account = account
        self.page_size = page_size
        self.max_pages = max_pages
        self._categories = {}

    def invalidate(self):
        # A paid move can change the positions of every row in the category.
        self._categories.clear()

    def position(self, item, deadline=None):
        """Only verified ranks are eligible for automatic raising."""
        return self._position(item, deadline, display=False)

    def display_position(self, item, deadline=None):
        """Deduplicated estimates are available only in the read-only menu."""
        return self._position(item, deadline, display=True)

    def _position(self, item, deadline, *, display):
        from time import monotonic

        category_id = getattr(getattr(item, "category", None), "id", None)
        item_id = getattr(item, "id", None)
        if not isinstance(category_id, str) or not category_id or not isinstance(item_id, str) or not item_id:
            return None
        key = category_id, display
        scan = self._categories.get(key)
        now = monotonic()
        if not scan or now - scan["time"] >= (65 if display else 15):
            scan = {"time": now, "ids": {}, "cursor": None, "seen": set(),
                    "pages": 0, "ended": False, "overlap": False}
            self._categories[key] = scan
        while item_id not in scan["ids"] and not scan["ended"] and scan["pages"] < self.max_pages:
            if deadline is not None and monotonic() >= deadline:
                return None
            try:
                page = self.account.get_items(category_id=category_id, count=self.page_size, after_cursor=scan["cursor"])
                ids = [row.id for row in page.items]
                info = page.page_info
                cursor = info.end_cursor
                follows = info.has_next_page
                if (not all(isinstance(value, str) and value for value in ids)
                        or type(follows) is not bool
                        or (follows and (not ids or not isinstance(cursor, str) or not cursor or cursor in scan["seen"]))):
                    raise ValueError("Разрыв в выдаче Playerok")
                unique = list(dict.fromkeys(value for value in ids if value not in scan["ids"]))
                if len(unique) != len(ids):
                    if not display:
                        raise ValueError("Повторы в выдаче Playerok")
                    scan["overlap"] = True
                start = len(scan["ids"]) + 1
                scan["ids"].update((value, rank) for rank, value in enumerate(unique, start))
                scan["seen"].add(cursor)
                scan["cursor"] = cursor
                scan["ended"] = not follows
                scan["pages"] += 1
            except Exception:
                # A partial page may be shuffled. Never fall back to sequence
                # or priorityPosition, and do not spend money on an unknown rank.
                scan["ids"].clear()
                scan["ended"] = True
                return None
        rank = scan["ids"].get(item_id)
        return f"≈{rank}" if rank is not None and scan["overlap"] else rank
