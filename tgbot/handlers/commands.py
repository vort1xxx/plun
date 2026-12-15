from aiogram import F, Router, types
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext

from settings import Settings as sett
from core.utils import restart

from .. import templates as templ
from ..helpful import throw_float_message, do_auth
from ..menu_navigation import (
    BUMP_GROUPS_SHORTCUT, MENU_SHORTCUTS, new_main_menu, show_shortcut_keyboard,
)


router = Router()


@router.message(Command("start"))
async def handler_start(message: types.Message, state: FSMContext):
    await state.set_state(None)
    
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    await new_main_menu(state, message.bot)
    await show_shortcut_keyboard(message)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.menu_text(),
        reply_markup=templ.menu_kb()
    )



async def open_holdboost(message, state):
    from core.modules import get_modules

    registered = next((module for module in get_modules() if module._dir_name == "holdboost_module"), None)
    if registered is not None:
        command = "/holdboost"
        event = message.model_copy(update={
            "text": command,
            "entities": [types.MessageEntity(type="bot_command", offset=0, length=len(command))],
        })
        for target in registered.telegram_bot_routers:
            if await target.propagate_event(update_type="message", event=event, state=state,
                                            bot=message.bot) is not UNHANDLED:
                return
    await message.answer("Модуль HoldBoost не подключён. Проверьте раздел «Модули» в главном меню.")


@router.message(F.chat.type == "private", F.text.in_(MENU_SHORTCUTS))
async def open_shortcut(message: types.Message, state: FSMContext):
    users = sett.get("config")["telegram"]["bot"]["signed_users"]
    if not message.from_user or str(message.from_user.id) not in {str(uid) for uid in users}:
        return await do_auth(message, state)
    await state.clear()
    if message.text == BUMP_GROUPS_SHORTCUT:
        from core.autobump_groups.menu import show_main
        await show_main(message)
    else:
        await open_holdboost(message, state)
    try:
        await message.delete()
    except TelegramAPIError:
        pass


@router.message(Command("restart"))
async def handler_restart(message: types.Message, state: FSMContext):
    await state.set_state(None)
    
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    
    await throw_float_message(
        state=state,
        message=message,
        text="🔄️ <b>Перезагружаю бота</b>, подождите...",
        reply_markup=templ.destroy_kb()
    )
    
    restart(from_tg=True)
