import asyncio
import hashlib
import json
import logging
from html import escape
from io import BytesIO
from urllib.parse import urlparse

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from settings import Settings as MainSettings
from tgbot.helpful import do_auth
from plbot.playerokbot import get_playerok_bot

from ..logic import parse_secret, valid_template, validate_config
from ..meta import NAME
from ..module_logging import get_log_bytes
from ..storage import LOCK, get_config, save_config
from .states import Setup

router = Router()
logger = logging.getLogger(NAME)


def authorized(user_id):
    users = (MainSettings.get("config") or {}).get("telegram", {}).get("bot", {}).get("signed_users", [])
    return any(str(user_id) == str(user) for user in users)


async def check_message(message, state):
    if message.from_user and authorized(message.from_user.id):
        return True
    await state.clear()
    await do_auth(message, state)
    return False


async def check_callback(callback):
    if authorized(callback.from_user.id):
        await callback.answer()
        return True
    await callback.answer("Сначала авторизуйтесь в боте.", show_alert=True)
    return False


def token(mapping):
    return hashlib.sha256(json.dumps(mapping, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]


def button(text, action):
    return [InlineKeyboardButton(text=text, callback_data="twofa:" + action)]


def keyboard(config):
    return InlineKeyboardMarkup(inline_keyboard=[
        button(f"🔌 Выдача кодов: {'ВКЛ' if config['enabled'] else 'ВЫКЛ'}", "toggle:enabled"),
        button("➕ Привязать товар / заменить секрет", "add"),
        button("📋 Мои привязки", "list"),
        button("⚙️ Настройки", "settings"),
        [InlineKeyboardButton(text="🧩 Все модули", callback_data="mm:list:0")],
    ])


def settings_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        button("✉️ Шаблон сообщения", "template"),
        button("💾 Сохранить конфиг", "save"),
        button("📤 Выгрузить конфиг", "export"),
        button("📥 Загрузить конфиг", "import"),
        button("🧾 Скачать журнал", "logs"),
        button("↩️ В меню", "menu"),
    ])


async def prompt(message, text, back="menu"):
    # Inline markup lets MenuNavigation edit the active message instead of creating a new one.
    await message.answer(text, parse_mode=None, reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[button("↩️ Отмена", back)],
    ))


async def show(message, note=""):
    config = get_config()
    text = ("⚙️ <b>Выдача 2FA → Playerok</b>\n\n"
            f"Привязано товаров: <b>{len(config['mappings'])}</b>\n"
            f"Команда покупателя: <code>{escape(config['command'])}</code>\n"
            "Настройки сохраняются автоматически.")
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard(config))


async def show_settings(message, note=""):
    text = "⚙️ <b>Настройки выдачи 2FA</b>\n\nПосле отправки кода оплаченный товар отмечается переданным."
    if note:
        text += "\n\n" + escape(note)
    await message.answer(text, parse_mode="HTML", reply_markup=settings_keyboard())


async def resolve_item(raw):
    raw = raw.strip()
    bot = get_playerok_bot()
    if bot is None or getattr(bot, "account", None) is None:
        return None
    if "://" in raw:
        uri = urlparse(raw)
        if uri.hostname not in ("playerok.com", "www.playerok.com"):
            return None
        kwargs = {"slug": uri.path.rstrip("/").split("/")[-1]}
    else:
        kwargs = {"id": raw}
    try:
        item = await asyncio.to_thread(bot.account.get_item, **kwargs)
        owner = getattr(getattr(item, "user", None), "id", None)
        if owner is not None and str(owner) != str(bot.account.id):
            return None
        return item
    except Exception:
        return None


@router.message(Command(NAME))
async def menu(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    await state.clear()
    await show(message)


@router.callback_query(F.data == "twofa:menu")
async def callback_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    await show(callback.message)


@router.callback_query(F.data == "twofa:settings")
async def settings_menu(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    await show_settings(callback.message)


@router.callback_query(F.data == "twofa:toggle:enabled")
async def toggle(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    with LOCK:
        config = get_config()
        config["enabled"] = not config["enabled"]
        save_config(config)
    await show(callback.message)


@router.callback_query(F.data == "twofa:save")
async def save(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    with LOCK:
        save_config(get_config())
    await show_settings(callback.message, "✅ Настройки сохранены.")


@router.callback_query(F.data == "twofa:add")
async def add(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    await state.set_state(Setup.item)
    await prompt(callback.message, "Пришлите ссылку или ID вашего опубликованного товара Playerok.")


@router.message(Setup.item, F.text)
async def item_entered(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    item = await resolve_item(message.text)
    if item is None:
        return await prompt(message, "Товар не найден. Проверьте ссылку и запуск Playerok-бота.")
    name = str(item.name or item.id)
    await state.update_data(item_id=str(item.id), item_name=name)
    await state.set_state(Setup.label)
    await prompt(message, f"Товар найден: {name}\nВведите название аккаунта или логин (до 150 символов).")


@router.callback_query(F.data.startswith("twofa:edit:"))
async def edit_mapping(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    expected = callback.data.rsplit(":", 1)[-1]
    row = next((row for row in get_config()["mappings"] if token(row) == expected), None)
    if row is None:
        return await show(callback.message, "Список изменился. Откройте привязки заново.")
    await state.update_data(item_id=row["item_id"], item_name=row["item_name"], edit_token=expected)
    await state.set_state(Setup.label)
    await prompt(callback.message, f"Товар: {row['item_name']}\nТекущий аккаунт: {row['label']}\n"
                 "Введите новое название или «-», чтобы оставить прежнее.", "list")


@router.message(Setup.label, F.text)
async def label_entered(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    values = await state.get_data()
    editing = bool(values.get("edit_token"))
    back = "list" if editing else "menu"
    label = message.text.strip()
    if not 1 <= len(label) <= 150:
        return await prompt(message, "Название аккаунта должно содержать от 1 до 150 символов.", back)
    await state.update_data(label=None if editing and label == "-" else label)
    await state.set_state(Setup.secret)
    text = "Пришлите TOTP-секрет в Base32 или ссылку otpauth://totp/… Нужен секрет, а не шестизначный код."
    if editing:
        text += "\nОтправьте «-», чтобы оставить текущий секрет."
    await prompt(message, text, back)


@router.message(Setup.secret, F.text)
async def secret_entered(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    values = await state.get_data()
    editing = values.get("edit_token")
    back = "list" if editing else "menu"
    keep_secret = editing and message.text.strip() == "-"
    try:
        if not keep_secret:
            parsed = parse_secret(message.text)
    except ValueError as exc:
        return await prompt(message, str(exc), back)

    try:
        await message.delete()
    except Exception:
        pass

    stale = False
    try:
        with LOCK:
            config = get_config()
            mappings = config["mappings"]
            index = next((i for i, row in enumerate(mappings) if row["item_id"] == values["item_id"]), None)
            old = mappings[index] if index is not None else None
            if editing and (old is None or token(old) != editing):
                stale = True
            else:
                row = {key: values[key] for key in ("item_id", "item_name", "label")}
                if row["label"] is None:
                    row["label"] = old["label"]
                credentials = old if keep_secret else parsed
                row.update({key: credentials[key] for key in ("secret", "digits", "period", "algorithm")})
                row["access_hours"] = 0 if old is None else old["access_hours"]
                if index is None:
                    mappings.append(row)
                else:
                    mappings[index] = row
                save_config(config)
    except (ValueError, OSError) as exc:
        logger.error("Ошибка сохранения привязки: error=%s", type(exc).__name__)
        return await prompt(message, "Не удалось сохранить привязку. Проверьте настройки и попробуйте снова.", back)

    await state.clear()
    if stale:
        return await show(message, "Привязка изменилась. Откройте список заново.")
    logger.info("Привязка сохранена: item=%s", values["item_id"])
    if editing:
        await show_mappings(message, note="✅ Привязка обновлена.")
    else:
        await show(message, "✅ Привязка сохранена.")


async def show_mappings(message, page=0, note=""):
    mappings = get_config()["mappings"]
    if not mappings:
        return await show(message, note or "Привязок пока нет.")
    page = max(0, min(page, (len(mappings) - 1) // 5))
    start = page * 5
    lines, buttons = ["📋 <b>Мои привязки</b>"], []
    if note:
        lines.append(escape(note))
    for index, mapping in enumerate(mappings[start:start + 5], start=start + 1):
        duration = f"{mapping['access_hours']} ч." if mapping["access_hours"] else "без ограничения"
        lines.append(f"\n{index}. <b>{escape(mapping['item_name'][:100])}</b>\n"
                     f"Аккаунт: {escape(mapping['label'][:80])}\n"
                     f"Доступ: {duration}; код: {mapping['digits']} цифр / {mapping['period']} сек.\n"
                     f"ID: <code>{escape(mapping['item_id'])}</code>")
        expected = token(mapping)
        buttons.append(button(f"✏️ Редактировать {index}", "edit:" + expected)
                       + button(f"🗑 Удалить {index}", "delete:" + expected))
    pages = []
    if page > 0:
        pages += button("◀️", f"list:{page - 1}")
    if start + 5 < len(mappings):
        pages += button("▶️", f"list:{page + 1}")
    if pages:
        buttons.append(pages)
    buttons.append(button("↩️ В меню", "menu"))
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.regexp(r"^twofa:list(?::[0-9]{1,3})?$"))
async def list_mappings(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    page = int(callback.data.split(":")[2]) if callback.data.count(":") == 2 else 0
    await show_mappings(callback.message, page)


@router.callback_query(F.data.startswith("twofa:delete:"))
async def delete_mapping(callback: types.CallbackQuery):
    if not await check_callback(callback):
        return
    expected = callback.data.rsplit(":", 1)[-1]
    with LOCK:
        config = get_config()
        row = next((row for row in config["mappings"] if token(row) == expected), None)
        if row is not None:
            config["mappings"].remove(row)
            save_config(config)
    await show_mappings(callback.message, note="Привязка удалена." if row else "Список изменился.")


@router.callback_query(F.data == "twofa:template")
async def template_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    await state.set_state(Setup.template)
    await prompt(callback.message, "Введите шаблон. Обязательно {code}, также доступны {account}, {item}, {seconds}.\nТекущий:\n" + get_config()["template"], "settings")


@router.message(Setup.template, F.text)
async def template_entered(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    template = message.text.strip()
    if not valid_template(template):
        return await prompt(message, "Нужен {code}. Разрешены {account}, {item}, {seconds}, длина до 2000 символов, без спецификаторов формата.", "settings")
    with LOCK:
        config = get_config()
        config["template"] = template
        save_config(config)
    await state.clear()
    await show_settings(message, "✅ Шаблон сохранён.")


@router.callback_query(F.data == "twofa:export")
async def export_config(callback: types.CallbackQuery):
    if not await check_callback(callback):
        return
    payload = {"format": "twofa-playerok-config", "version": 1, "config": get_config()}
    document = BufferedInputFile(json.dumps(payload, ensure_ascii=False, indent=2).encode(), filename="twofa_config.json")
    await callback.message.answer_document(document, caption="Конфигурация 2FA содержит секреты аккаунтов. Храните файл как пароль.")


@router.callback_query(F.data == "twofa:import")
async def import_prompt(callback: types.CallbackQuery, state: FSMContext):
    if not await check_callback(callback):
        return
    await state.clear()
    await state.set_state(Setup.import_config)
    await prompt(callback.message, "Пришлите twofa_config.json. Текущие настройки и привязки будут заменены.", "settings")


@router.message(Setup.import_config, F.document)
async def import_file(message: types.Message, state: FSMContext):
    if not await check_message(message, state):
        return
    if message.document.file_size and message.document.file_size > 1_000_000:
        return await prompt(message, "Максимальный размер файла — 1 МБ.", "settings")
    try:
        file = await message.bot.get_file(message.document.file_id)
        buffer = BytesIO()
        await message.bot.download_file(file.file_path, destination=buffer)
        if len(buffer.getvalue()) > 1_000_000:
            raise ValueError("Файл слишком большой.")
        payload = json.loads(buffer.getvalue().decode("utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("format") != "twofa-playerok-config" or payload.get("version") != 1:
            raise ValueError("Нужен конфиг формата twofa-playerok-config версии 1.")
        config = validate_config(payload.get("config"))
        save_config(config)
    except (ValueError, TypeError, OSError):
        return await prompt(message, "Не удалось загрузить конфиг. Проверьте формат, секреты, настройки и доступ к файлам.", "settings")
    await state.clear()
    try:
        await message.delete()
    except Exception:
        pass
    logger.info("Импортировано привязок: %s", len(config["mappings"]))
    await show_settings(message, "✅ Конфигурация загружена.")


@router.callback_query(F.data == "twofa:logs")
async def logs(callback: types.CallbackQuery):
    if not await check_callback(callback):
        return
    await callback.message.answer_document(BufferedInputFile(get_log_bytes(), filename="twofa.log"), caption="Журнал 2FA. Секреты и коды модуль в журнал не записывает.")
