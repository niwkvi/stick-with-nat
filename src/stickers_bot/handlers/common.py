"""Commands, the home menu, fallbacks and the global error handler."""

from __future__ import annotations

import contextlib
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, ErrorEvent, Message

from .. import ui
from ..db import Database
from ..drafts import DraftStore
from ..states import Flow
from .elsewhere import render_outside
from .packs import render_pack, render_packs, start_new_pack
from .studio import safe_delete, show_draft

logger = logging.getLogger(__name__)

commands = Router(name="commands")  # registered first, so commands work in any state
router = Router(name="fallback")  # registered last


@commands.callback_query(~F.message.func(lambda m: isinstance(m, Message)))
async def on_stale_button(cb: CallbackQuery) -> None:
    # Telegram hides messages older than 48 h from bots, so their buttons can't be edited
    await cb.answer("this message is too old to use. send /start", show_alert=True)


@commands.callback_query(ui.BackCB.filter())
async def on_back(
    cb: CallbackQuery,
    callback_data: ui.BackCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    """Abandon the current step and return to where it started."""
    await cb.answer()
    user_id, to = cb.from_user.id, callback_data.to
    draft = drafts.get(user_id)
    if to == "studio" and draft:
        # only the step is abandoned: the draft's context, like a new pack's title, is still needed
        await state.set_state(None)
        await safe_delete(bot, cb.message.chat.id, cb.message.message_id)
        await show_draft(bot, cb.message.chat.id, draft)
        return
    await state.clear()
    if to == "pack" and (pack := await db.get_pack_by_id(callback_data.ref, user_id)):
        await render_pack(cb.message, bot, db, pack, edit=True)
        return
    if to == "packs":
        await render_packs(cb.message, db, user_id, edit=True)
        return
    if to == "outside" and (outside := await db.get_outside(callback_data.ref, user_id)):
        await render_outside(cb.message, bot, db, outside, user_id, edit=True)
        return
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_text(ui.WELCOME, reply_markup=ui.home_kb())


@commands.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    # navigating away abandons half-finished intents, e.g. a pending "replace" target
    await state.clear()
    await message.answer(ui.WELCOME, reply_markup=ui.home_kb())


@commands.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(ui.HELP, reply_markup=ui.back_home_kb())


@commands.message(Command("new"))
async def cmd_new(message: Message, state: FSMContext, drafts: DraftStore) -> None:
    await start_new_pack(message, state, drafts)


@commands.message(Command("packs"))
async def cmd_packs(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await render_packs(message, db, message.from_user.id, edit=False)


@commands.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, drafts: DraftStore) -> None:
    await state.clear()
    drafts.drop(message.from_user.id)
    await message.answer(ui.CANCELLED, reply_markup=ui.home_kb())


@commands.callback_query(ui.MenuCB.filter())
async def on_menu(
    cb: CallbackQuery, callback_data: ui.MenuCB, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    await cb.answer()
    match callback_data.action:
        case "home":
            await state.clear()
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_text(ui.WELCOME, reply_markup=ui.home_kb())
        case "help":
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_text(ui.HELP, reply_markup=ui.back_home_kb())
        case "new":
            await start_new_pack(cb.message, state, drafts, edit=True)
        case "packs":
            await state.clear()
            await render_packs(cb.message, db, cb.from_user.id, edit=True)
        case "browse":  # under a result: keep "added to …" and show the packs below it
            await state.clear()
            await render_packs(cb.message, db, cb.from_user.id, edit=False)
        case "add_pack":
            await state.clear()
            await state.set_state(Flow.add_pack)
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_text(ui.ASK_PACK_STICKER, reply_markup=ui.back_kb("packs"))


@router.callback_query()
async def stale_button(cb: CallbackQuery) -> None:
    # anything no handler took: a choice that expired, or a button from an older version of the bot
    await cb.answer("this button is out of date. send /start", show_alert=True)


@router.message(F.text)
async def fallback_text(message: Message) -> None:
    await message.answer(ui.FALLBACK, reply_markup=ui.home_kb())


async def on_error(event: ErrorEvent, bot: Bot) -> None:
    """Log unexpected failures and tell the user instead of leaving them waiting."""
    logger.error("Failed to handle update %s", event.update.update_id, exc_info=event.exception)
    query = event.update.callback_query
    if query:
        with contextlib.suppress(TelegramAPIError):
            await query.answer()
    message = event.update.message or (query.message if query else None)
    if message:
        with contextlib.suppress(TelegramAPIError):
            await bot.send_message(message.chat.id, "something went wrong on my side. try again in a moment")


@router.message()
async def fallback_other(message: Message) -> None:
    # voice notes, locations and the like: still say what the bot can do instead of staying silent
    await message.answer(ui.FALLBACK, reply_markup=ui.home_kb())
