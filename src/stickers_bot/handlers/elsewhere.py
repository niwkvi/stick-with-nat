"""Stickers and packs made outside this bot: copy them, bookmark them, recreate them here.

Telegram has no way for a bot to list a user's packs, and a bot may only edit sets it
created. So outside packs are read-only bookmarks the user adds by sending a sticker,
and "recreate" copies one into a new set that this bot can edit.
"""

from __future__ import annotations

import contextlib
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .. import ui
from ..db import Database, OutsidePack
from ..drafts import Draft, DraftStore
from ..media import looks_square
from ..service import (
    describe_formats,
    explain,
    new_set_name,
    not_square,
    send_sticker_file,
    sticker_format,
    visible_sizes,
)
from ..states import Flow
from .packs import render_pack, show_sticker_menu, start_recreate
from .studio import open_in_studio, route_draft

router = Router(name="elsewhere")

MAX_REMEMBERED = 30  # foreign stickers kept in FSM data for their buttons


@router.message(Flow.add_pack, F.sticker)
async def on_pack_sticker(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    st = message.sticker
    if not st.set_name:
        await message.answer(
            "this sticker isn't part of a pack. try one from the pack you want",
            reply_markup=ui.back_kb("packs"),
        )
        return
    await state.set_state(None)
    own = await db.get_pack(st.set_name, message.from_user.id)
    if own:
        await message.answer(f"<b>{escape(own.title)}</b> is already here")
        await render_pack(message, bot, db, own, edit=False)
        return
    await save_outside(message, bot, db, message.from_user.id, st.set_name)


@router.message(Flow.add_pack)
async def on_pack_not_sticker(message: Message) -> None:
    await message.answer(
        "that isn't a sticker. send any sticker from the pack you want to add",
        reply_markup=ui.back_kb("packs"),
    )


@router.message(F.sticker)
async def on_sticker(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    # ownership comes only from our own records: Telegram lets the bot edit every set it
    # created, whoever asks, so trusting a sticker's set name would let users edit others' packs
    st = message.sticker
    # a sticker is a new topic: whatever was asked before (title, keywords...) no longer applies
    await state.set_state(None)
    if st.type == "custom_emoji":
        await message.answer("emoji packs are on the way. for now it's regular stickers only")
        return
    pack = await db.get_pack(st.set_name, message.from_user.id) if st.set_name else None
    if pack:
        await show_sticker_menu(message, bot, db, pack, st.file_unique_id, edit=False)
        return

    foreign = (await state.get_data()).get("foreign") or {}
    foreign = dict(list(foreign.items())[-(MAX_REMEMBERED - 1) :])
    foreign[st.file_unique_id] = {
        "file_id": st.file_id,
        "format": sticker_format(st),
        "emoji": st.emoji,
        "set": st.set_name,
    }
    await state.update_data(foreign=foreign)
    ((w, h),) = await visible_sizes(bot, [st])
    text = f"not one of yours, but it can be\n{ui.size_badge(w, h)}"
    kb = ui.foreign_kb(
        st.file_unique_id,
        square=looks_square(w, h),
        editable=not st.is_animated,
        has_pack=bool(st.set_name),
    )
    await message.reply(text, reply_markup=kb)


@router.callback_query(ui.ForeignCB.filter())
async def on_foreign(
    cb: CallbackQuery,
    callback_data: ui.ForeignCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    info = ((await state.get_data()).get("foreign") or {}).get(callback_data.uid)
    if not info:
        await cb.answer("send me that sticker again, please", show_alert=True)
        return
    await cb.answer()
    match callback_data.action:
        case "save":
            if info.get("set"):
                await save_outside(cb.message, bot, db, cb.from_user.id, info["set"])
        case "download":
            await send_sticker_file(bot, cb.message.chat.id, info["file_id"], info["format"])
        case "studio":
            await state.update_data(new_from_draft=False)
            await open_in_studio(
                bot, cb.message.chat.id, cb.from_user.id, info["file_id"],
                info["format"] == "video", "crop", None, drafts, emoji_hint=info["emoji"],
            )  # fmt: skip
        case _:
            draft = Draft(copy_file_id=info["file_id"], copy_format=info["format"], emoji_hint=info["emoji"])
            drafts.put(cb.from_user.id, draft)
            await state.update_data(new_from_draft=False)
            await route_draft(cb.message, cb.from_user.id, bot, state, db, drafts, draft)


async def save_outside(message: Message, bot: Bot, db: Database, user_id: int, set_name: str) -> None:
    try:
        sticker_set = await bot.get_sticker_set(set_name)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    if sticker_set.sticker_type != "regular":
        await message.answer("only regular sticker packs for now")
        return
    outside = await db.save_outside(user_id, sticker_set.name, sticker_set.title)
    await render_outside(message, bot, db, outside, user_id, edit=False)


async def render_outside(
    message: Message, bot: Bot, db: Database, outside: OutsidePack, user_id: int, edit: bool
) -> None:
    try:
        sticker_set = await bot.get_sticker_set(outside.name)
    except TelegramBadRequest:
        await db.forget_outside(outside.id, user_id)
        await message.answer(f"<b>{escape(outside.title)}</b> no longer exists, so i took it off your list")
        return
    stickers = sticker_set.stickers
    odd = sum(await not_square(bot, stickers))
    text = ui.outside_text(outside, len(stickers), describe_formats(sticker_set), odd)
    kb = ui.outside_kb(outside)
    if edit:
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_text(text, reply_markup=kb)
            return
    await message.answer(text, reply_markup=kb)


@router.callback_query(ui.OutsideCB.filter())
async def on_outside(
    cb: CallbackQuery,
    callback_data: ui.OutsideCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    outside = await db.get_outside(callback_data.oid, cb.from_user.id)
    if not outside:
        await cb.answer("this pack isn't in your list anymore", show_alert=True)
        return
    await cb.answer()
    match callback_data.action:
        case "open":
            await render_outside(cb.message, bot, db, outside, cb.from_user.id, edit=True)
        case "recreate":
            await cb.message.edit_text(ui.recreate_text(outside), reply_markup=ui.recreate_kb(outside))
        case "keep":
            await recreate_keeping_name(cb.message, bot, state, db, drafts, outside, cb.from_user.id)
        case "rename":
            await state.clear()
            await state.update_data(recreate_from=outside.name)
            await state.set_state(Flow.title)
            await cb.message.edit_text(ui.ASK_TITLE, reply_markup=ui.back_kb("outside", outside.id))
        case "forget":
            await db.forget_outside(outside.id, cb.from_user.id)
            await cb.message.edit_text(f"forgot <b>{escape(outside.title)}</b>. the pack itself is untouched")


async def recreate_keeping_name(
    message: Message,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
    outside: OutsidePack,
    user_id: int,
) -> None:
    """Keep the title; the link is generated from it like any new pack's.

    The original link can't be reused: Telegram ties its "_by_<bot>" ending to the creator.
    """
    name = await new_set_name(bot, outside.title)
    with contextlib.suppress(TelegramBadRequest):
        await message.edit_reply_markup(reply_markup=None)
    await state.clear()
    await start_recreate(message, bot, state, db, drafts, user_id, outside.name, name, outside.title)
