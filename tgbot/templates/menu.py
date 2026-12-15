import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from __init__ import VERSION

from .. import callback_datas as calls


def menu_text():
    txt = textwrap.dedent(f"""
        <b>🏠 Playerok Universal</b> v{VERSION}
        Ваш бот-помощник для Playerok
    """)
    return txt


def menu_kb():
    rows = [
        [InlineKeyboardButton(text="━━━  НАСТРОЙКИ  ━━━", callback_data="null_answer")],
        [
        InlineKeyboardButton(text="💬 Сообщения", callback_data=calls.MessagesPagination(page=0).pack()),
        InlineKeyboardButton(text="❗ Команды", callback_data=calls.CustomCommandsPagination(page=0).pack()),
        ],
        [
        InlineKeyboardButton(text="🚀 Авто-выдача", callback_data=calls.AutoDeliveriesPagination(page=0).pack()),
        InlineKeyboardButton(text="⬆️ Авто-поднятие", callback_data=calls.MenuNavigation(to="bump").pack()),
        ],
        [
        InlineKeyboardButton(text="♻️ Восстановление", callback_data=calls.MenuNavigation(to="restore").pack()),
        InlineKeyboardButton(text="☑️ Подтверждение", callback_data=calls.MenuNavigation(to="complete").pack()),
        ],
        [
        InlineKeyboardButton(text="⚡ Быстрые ответы", callback_data=calls.FastRepliesPagination(page=0).pack()),
        ],
        [
        InlineKeyboardButton(text="🔔 Уведомления", callback_data=calls.MenuNavigation(to="notifications").pack()),
        ],
        [InlineKeyboardButton(text="━━━  СИСТЕМА  ━━━", callback_data="null_answer")],
        [
        InlineKeyboardButton(text="🗒️ Логи", callback_data=calls.MenuNavigation(to="logs").pack()),
        ],
        [
        InlineKeyboardButton(text="🧩 Модули", callback_data="mm:list:0"),
        InlineKeyboardButton(text="🔑 Авторизации", callback_data=calls.SignedUsersPagination(page=0).pack()),
        ],
        [InlineKeyboardButton(text="🗂 Конфиги", callback_data=calls.MenuNavigation(to="configs").pack())],
        [InlineKeyboardButton(text="━━━  УПРАВЛЕНИЕ  ━━━", callback_data="null_answer")],
        [
        InlineKeyboardButton(text="🚀 HoldBoost", callback_data="holdboost:menu"),
        InlineKeyboardButton(text="⬆️ Группы поднятия", callback_data="bg:menu"),
        ],
    ]
    
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb
