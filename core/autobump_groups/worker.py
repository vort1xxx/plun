import logging
import time
from decimal import Decimal, InvalidOperation
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

import requests

from playerokapi.enums import ItemStatuses, PriorityTypes
from settings import Settings as MainSettings

from .logic import active_window, next_check, CatalogPositions, money, position_requires_bump
from .meta import NAME
from .storage import LOCK, get_config, get_state, save_state

logger = logging.getLogger(NAME)
ACTIVE = Event()
_thread = None
_thread_lock = Lock()
_tick_lock = Lock()


def builtin_enabled():
    return (MainSettings.get("config") or {}).get("playerok", {}).get("auto_bump_items", {}).get("enabled", False)


def runtime_status(plbot, now=None):
    config = get_config()
    if not config['enabled']:
        return "Поднятие по группам выключено в настройках."
    if not ACTIVE.is_set():
        return "Ожидание запуска планировщика групп."
    if builtin_enabled():
        return "Работа приостановлена: включено обычное автоподнятие."
    if plbot is None or getattr(plbot, 'account', None) is None:
        return "Ожидание запуска аккаунта Playerok."
    if not _thread or not _thread.is_alive():
        return "Планировщик не запущен. Перезапустите бот."
    if not config['groups']:
        return "Групп нет. Создайте группу и привяжите товары ссылками."
    groups = [g for g in config['groups'] if g['enabled'] and g['items']]
    if not groups:
        return "Нет включённых групп с привязанными товарами."
    timestamp = time.time() if now is None else now
    if not any(active_window(timestamp, g) for g in groups):
        if not any(next_check(timestamp, g) is not None for g in groups):
            return "В расписании всех включённых групп выключены все дни."
        return "Ожидание заданного времени проверки по Калининграду."
    return "Планировщик работает. Результаты проверок — в разделе «Товары и статус»."


def group_current(gid, item_id, manual=False):
    config = get_config()
    if not ACTIVE.is_set() or (not manual and not config["enabled"]) or builtin_enabled():
        return None
    return next((g for g in config["groups"] if g["id"] == gid and (manual or g["enabled"]) and any(i["id"] == item_id for i in g["items"])), None)


def record(item_id, **values):
    with LOCK:
        state = get_state()
        state["items"].setdefault(item_id, {}).update(values)
        save_state(state)


def holdboost_settings():
    # Keep one source of truth for the API key used to fulfil HoldBoost orders.
    from modules.holdboost_module.settings import Settings
    return (Settings.get("config") or {}).get("holdboost", {})


def holdboost_read(base, key, path):
    response = requests.get(
        base + path, headers={"X-API-Key": key, "Accept": "application/json"},
        timeout=(3, 5), allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("HoldBoost did not return HTTP 200")
    payload = response.json()
    for _ in range(3):
        if not isinstance(payload, dict) or payload.get("success") is False or payload.get("error"):
            raise ValueError("HoldBoost returned an invalid response")
        field = next((name for name in ("data", "result") if name in payload), None)
        if field is None:
            return payload
        payload = payload[field]
    raise ValueError("HoldBoost returned an invalid response envelope")


def holdboost_number(value, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("HoldBoost number is missing")
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or (integer and number != number.to_integral_value()):
        raise ValueError("HoldBoost number is invalid")
    return number


def holdboost_skip_reason():
    """Return a skip reason unless the API funds and both stock counts pass."""
    try:
        config = holdboost_settings()
        key = str(config.get("api_key") or "").strip()
        if not key:
            return "holdboost_no_key"
        base = str(config.get("base_url") or "").strip().rstrip("/")
        url = urlsplit(base)
        if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
            raise ValueError("Invalid HoldBoost API address")
        profile = holdboost_read(base, key, "/v1/external/profile")
        # apiBalance is spendable by API keys; the site's general balance can be higher.
        if holdboost_number(profile.get("apiBalance")) < 100:
            return "holdboost_balance"
        stock = holdboost_read(base, key, "/v1/external/stock")
        month1 = holdboost_number(stock.get("month1"), integer=True)
        month3 = holdboost_number(stock.get("month3"), integer=True)
        if min(month1, month3) < 20:
            return "holdboost_stock"
        return None
    except (requests.RequestException, ValueError, InvalidOperation, OSError, TypeError, AttributeError, ImportError) as exc:
        # Never log credentials, request details, or the API response body.
        logger.warning("Поднятие пропущено: проверка HoldBoost не удалась (%s)", type(exc).__name__)
        return "holdboost_unavailable"


def process_item(account, group, row, now=None, manual=False, catalog=None):
    clock = time.time if now is None else lambda: now
    timestamp = clock()
    window = active_window(timestamp, group)
    if window is None and not manual:
        return
    item_id = row["id"]
    signature = ''
    if window:
        common = {key: group[key] for key in ("window_start", "window_end")}
        parts = (group['id'], group['window_start'], group['window_end'],
                 group['check_interval_seconds'], group['position'], window[0])
        if group.get("weekday_windows") and window != active_window(timestamp, common):
            parts += (window[1],)
        signature = str(parts)
    with LOCK:
        state = get_state()
        previous = state["items"].get(item_id, {})
        if previous.get("uncertain"):
            return
        if previous.get("schedule") != signature:
            previous = {**previous, "schedule": signature, "group_id": group["id"], "item_name": row["name"], "next_at": timestamp, "result": "scheduled"}
            state["items"][item_id] = previous
            save_state(state)
        if not manual and (previous.get("next_at") or 0) > timestamp:
            return
        # Save the next deadline before any remote call; restarting cannot
        # make an overdue item repeatedly buy the same priority.
        deadline = min(timestamp + group['check_interval_seconds'], window[1]) if window else timestamp
        previous.update(next_at=next_check(deadline, group), last_check=timestamp,
                        result="checking", position=None, position_source=None)
        state["items"][item_id] = previous
        save_state(state)
    item = account.get_item(id=item_id)
    if item is None or str(getattr(getattr(item, "user", None), "id", "")) != str(account.id):
        record(item_id, result="not_owned")
        return
    if item.status != ItemStatuses.APPROVED:
        record(item_id, result="inactive")
        return
    if not manual and getattr(item, "priority", PriorityTypes.DEFAULT) == PriorityTypes.DEFAULT:
        record(item_id, result="default_priority")
        return
    if catalog is None and not manual:
        catalog = CatalogPositions(account)
    position = None if manual else catalog.position(item)
    source = "catalog" if position is not None else None
    record(item_id, position=position, position_source=source)
    needed = position_requires_bump(position, group["position"])
    if not manual and needed is not True:
        record(item_id, result="unknown_position" if needed is None else "position_ok", position=position)
        return
    if not manual and active_window(clock(), group) != window:
        record(item_id, result="outside_window", position=position)
        return
    time.sleep(1)
    statuses = account.get_item_priority_statuses(item_id, item.raw_price)
    status = next((status for status in statuses if status.type == PriorityTypes.PREMIUM or money(status.price) > 0), None)
    if status is None:
        record(item_id, result="no_priority", position=position)
        return
    time.sleep(1)
    # This gate only covers scheduled raises, and runs before any paid request.
    if not manual and "boost" in group["name"].casefold():
        reason = holdboost_skip_reason()
        if reason is not None:
            record(item_id, result=reason, error="")
            return
    with LOCK:
        current = group_current(group["id"], item_id, manual)
        if current is None or current != group:
            record(item_id, result="settings_changed")
            return
        if not manual and active_window(clock(), group) != window:
            record(item_id, result="outside_window", position=position)
            return
        record(item_id, uncertain=True, result="attempting", attempted_at=clock(), quoted_price=str(status.price), position=position)
    if catalog is not None:
        catalog.invalidate()
    try:
        account.increase_item_priority_status(item_id, status.id)
    except Exception as exc:
        # A timeout may follow a successful charge. Keep the item paused until
        # the seller explicitly checks and clears this state from the menu.
        record(item_id, uncertain=True, result="uncertain", error=type(exc).__name__)
        logger.error("Неопределённый результат поднятия: item=%s error=%s", item_id, type(exc).__name__)
        return
    record(item_id, uncertain=False, result="raised", last_success=clock(), error="")
    logger.info("Товар поднят: group=%s item=%s price=%s", group["id"], item_id, status.price)


def raise_group(account, gid, now=None):
    """Manual batch shares the scheduler lock and payment uncertainty guard."""
    if not _tick_lock.acquire(blocking=False):
        raise ValueError("Сейчас выполняется другая проверка или поднятие. Попробуйте позже.")
    try:
        if not ACTIVE.is_set():
            raise ValueError("Планировщик групп ещё не запущен.")
        if builtin_enabled():
            raise ValueError("Сначала отключите обычное автоподнятие бота.")
        group = next((g for g in get_config()['groups'] if g['id'] == gid), None)
        if group is None:
            raise ValueError("Группа удалена.")
        if not group['items']:
            raise ValueError("В группе нет привязанных товаров.")
        totals = dict(raised=0, skipped=0, errors=0, uncertain=0)
        for row in group['items']:
            if group_current(gid, row['id'], manual=True) != group:
                totals['skipped'] += 1
                continue
            try:
                process_item(account, group, row, now, manual=True)
                info = get_state()['items'].get(row['id'], {})
                if info.get('uncertain'):
                    totals['uncertain'] += 1
                elif info.get('result') == 'raised':
                    totals['raised'] += 1
                else:
                    totals['skipped'] += 1
            except Exception as exc:
                totals['errors'] += 1
                logger.error("Ошибка ручного поднятия: item=%s error=%s", row['id'], type(exc).__name__)
                try:
                    record(row['id'], result='check_error', error=type(exc).__name__)
                except (OSError, ValueError):
                    pass
        return totals
    finally:
        _tick_lock.release()


def tick(account, now=None):
    if not _tick_lock.acquire(blocking=False):
        return
    try:
        config = get_config()
        if not ACTIVE.is_set() or not config["enabled"] or builtin_enabled():
            return
        catalog = CatalogPositions(account)
        for group in config["groups"]:
            if not group["enabled"] or active_window(time.time() if now is None else now, group) is None:
                continue
            for row in group['items']:
                if group_current(group["id"], row["id"]) is None:
                    break
                try:
                    process_item(account, group, row, now, catalog=catalog)
                except Exception as exc:
                    try:
                        record(row['id'], result='check_error', error=type(exc).__name__)
                    except (OSError, ValueError):
                        pass
                    logger.error("Ошибка проверки товара: item=%s error=%s", row["id"], type(exc).__name__)
    finally:
        _tick_lock.release()


def start(plbot):
    global _thread
    with _thread_lock:
        if _thread and _thread.is_alive():
            return
        def run():
            while True:
                if ACTIVE.wait(5):
                    try:
                        account = getattr(plbot, "account", None)
                        if account is not None:
                            tick(account)
                    except Exception as exc:
                        logger.error("Ошибка планировщика: error=%s", type(exc).__name__)
                    time.sleep(1)
        _thread = Thread(target=run, daemon=True, name="bumpgroups")
        _thread.start()
