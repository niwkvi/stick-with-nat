from aiogram.fsm.state import State, StatesGroup


class Flow(StatesGroup):
    title = State()  # new pack: waiting for a title
    emoji = State()  # finished draft: waiting for emoji
    rename = State()  # pack: waiting for a new title
    sticker_emoji = State()  # existing sticker: waiting for emoji
    sticker_keywords = State()  # existing sticker: waiting for keywords
    add_pack = State()  # waiting for a sticker from a pack made elsewhere
    cover = State()  # pack: waiting for a cover picture
