from aiogram.fsm.state import State, StatesGroup


class Setup(StatesGroup):
    item = State()
    label = State()
    secret = State()
    template = State()
    import_config = State()
