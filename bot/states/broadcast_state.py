from aiogram.filters.state import StatesGroup, State


class BroadcastFSM(StatesGroup):
    """FSM states for the broadcast flow: draft → preview → sending."""
    waiting_message = State()
    waiting_confirm = State()
