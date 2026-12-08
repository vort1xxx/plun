_registered = False


def get_router():
    from .menu import router
    return router


def register():
    global _registered
    if _registered:
        return
    from core.handlers import add_bot_event_handler
    from .module_logging import configure_logging
    configure_logging()
    add_bot_event_handler('ON_PLAYEROK_BOT_INIT', on_playerok_init)
    _registered = True


async def on_playerok_init(bot):
    from .worker import ACTIVE, start
    ACTIVE.set()
    start(bot)
