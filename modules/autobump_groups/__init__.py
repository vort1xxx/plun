
from .meta import *
from .menu import router
from .module_logging import configure_logging
from .worker import on_bot_init, on_enabled, on_disabled

configure_logging()


BOT_EVENT_HANDLERS = {
    "ON_MODULE_ENABLED": [on_enabled], "ON_MODULE_DISABLED": [on_disabled],
    "ON_PLAYEROK_BOT_INIT": [on_bot_init],
}
PLAYEROK_EVENT_HANDLERS = {}
TELEGRAM_BOT_ROUTERS = [router]
