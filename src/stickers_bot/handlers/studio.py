"""Media -> sticker studio -> pack."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from html import escape

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message, ReplyParameters

from .. import ui
from ..db import Database, Pack
from ..drafts import Draft, DraftStore, Target
from ..media import ConversionError, EditOptions, animated_source, has_transparency, single_frame
from ..service import explain, is_single_emoji, parse_emojis, with_copy_fallback
from ..states import Flow

router = Router(name="studio")

MAX_DOWNLOAD = 20 * 1024 * 1024  # Bot API getFile limit


async def safe_delete(bot: Bot, chat_id: int, message_id: int | None) -> None:
    if message_id:
        with contextlib.suppress(TelegramBadRequest):
            await bot.delete_message(chat_id, message_id)


async def show_preview(bot: Bot, chat_id: int, draft: Draft) -> None:
    await safe_delete(bot, chat_id, draft.preview_msg_id)
    draft.preview_msg_id = None
    if draft.result:
        preview = await bot.send_sticker(chat_id, BufferedInputFile(draft.result.data, draft.filename))
        draft.preview_msg_id = preview.message_id


async def show_draft(bot: Bot, chat_id: int, draft: Draft) -> None:
    """(Re)send the preview sticker and the look panel under it."""
    await safe_delete(bot, chat_id, draft.editor_msg_id)
    await show_preview(bot, chat_id, draft)
    panel = await bot.send_message(chat_id, ui.editor_text(draft), reply_markup=ui.editor_kb(draft))
    draft.editor_msg_id = panel.message_id


def _pick_source(message: Message) -> tuple[str, int | None, bool, str] | None:
    """-> (file_id, file_size, is_video, default_shape) or None if unsupported."""
    if message.photo:
        p = message.photo[-1]
        return p.file_id, p.file_size, False, "crop"
    if message.animation:
        a = message.animation
        return a.file_id, a.file_size, True, "crop"
    if message.video:
        return message.video.file_id, message.video.file_size, True, "crop"
    if message.video_note:
        return message.video_note.file_id, message.video_note.file_size, True, "circle"
    if message.document:
        d = message.document
        mime = d.mime_type or ""
        if mime == "image/gif" or mime.startswith("video/"):
            return d.file_id, d.file_size, True, "crop"
        if mime.startswith("image/"):
            return d.file_id, d.file_size, False, "auto"
    return None


@router.message(F.photo | F.animation | F.video | F.video_note | F.document)
async def on_media(message: Message, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore) -> None:
    src = _pick_source(message)
    if src is None:
        await message.answer("I work with photos, images, GIFs and videos. This is none of those")
        return
    file_id, size, is_video, shape = src
    if size and size > MAX_DOWNLOAD:
        await message.answer("That file is over 20 MB, and Telegram doesn't let bots download those")
        return

    media = {"file_id": file_id, "is_video": is_video, "shape": shape, "source_msg_id": message.message_id}
    user_id = message.from_user.id
    waiting = drafts.get(user_id)
    if waits_for_pack(waiting):
        # the previous sticker is made and only needs a pack: don't lose it, finish it first
        held = [*((await state.get_data()).get("held") or []), media]
        await state.update_data(held=held)
        packs = await pickable_packs(db, user_id, waiting)
        kb = ui.pick_pack_kb(packs, waiting.id, held=True)
        await message.reply(ui.held_text(len(held)), reply_markup=kb)
        return
    await open_media(bot, message.chat.id, user_id, state, db, drafts, **media)


def waits_for_pack(draft: Draft | None) -> bool:
    """The sticker is made and has its emoji, only the pack is missing."""
    return bool(draft and draft.emojis is not None and not draft.target and not draft.lock.locked())


async def open_media(
    bot: Bot,
    chat_id: int,
    user_id: int,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
    file_id: str,
    is_video: bool,
    shape: str,
    source_msg_id: int,
) -> bool:
    """Open sent media in the studio, or straight at the emoji step in adding mode."""
    data = await state.get_data()
    target = Target(**data["next_target"]) if data.get("next_target") else None
    adding = None
    if not target and data.get("adding_to"):
        adding = await db.get_pack_by_id(data["adding_to"], user_id)
        if adding:  # adding mode: the pack and its shape are known, only the emoji is asked
            target, shape = Target(pack_id=adding.id), adding.shape
    pack_known = bool(target) or bool((data.get("pending_pack") or {}).get("name"))
    await state.set_state(None)
    opened = await open_in_studio(
        bot, chat_id, user_id, file_id, is_video, shape, target, drafts, pack_known,
        adding_title=adding.title if adding else None, source_msg_id=source_msg_id, state=state,
    )  # fmt: skip
    if opened:  # a broken file keeps the target, so the next try still replaces or adds where intended
        await state.update_data(next_target=None)
    return opened


async def open_next_held(
    bot: Bot, chat_id: int, user_id: int, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    """Open the media that waited behind a sticker without a pack, one at a time."""
    held = (await state.get_data()).get("held") or []
    while held:
        media, held = held[0], held[1:]
        await state.update_data(held=held)
        if await open_media(bot, chat_id, user_id, state, db, drafts, **media):
            return


@router.callback_query(ui.HeldCB.filter())
async def on_drop_waiting(
    cb: CallbackQuery, callback_data: ui.HeldCB, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    """Give up the sticker that waited for a pack and go on with the held media."""
    draft = drafts.get(cb.from_user.id)
    if not draft or draft.id != callback_data.draft or not waits_for_pack(draft):
        await cb.answer(ui.EARLIER_STICKER, show_alert=True)
        return
    await cb.answer()
    drafts.drop(cb.from_user.id)
    await state.set_state(None)
    await state.update_data(new_from_draft=None)
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_text("Dropped the previous sticker")
    await open_next_held(bot, cb.message.chat.id, cb.from_user.id, state, db, drafts)


async def open_in_studio(
    bot: Bot,
    chat_id: int,
    user_id: int,
    file_id: str,
    is_video: bool,
    shape: str,
    target: Target | None,
    drafts: DraftStore,
    pack_known: bool = False,
    adding_title: str | None = None,
    source_msg_id: int | None = None,
    state: FSMContext | None = None,
    emoji_hint: str | None = None,
) -> bool:
    """Download media or a sticker, render it and open the look panel, or the emoji step when adding."""
    token = drafts.begin(user_id)
    old = drafts.get(user_id)
    if old:
        await safe_delete(bot, chat_id, old.editor_msg_id)
    status = await bot.send_message(chat_id, ui.PROCESSING)
    await bot.send_chat_action(chat_id, ChatAction.CHOOSE_STICKER)
    try:
        source = (await bot.download(file_id)).read()
        if shape == "auto":  # an image file: may be animated, may be a transparent cut-out
            # square is the house style, but cut-out PNGs keep their transparent edges
            shape = "fit" if await asyncio.to_thread(has_transparency, source) else "crop"
            animation = await asyncio.to_thread(animated_source, source)
            if animation:
                source, is_video = animation, True
        if is_video and (still := await single_frame(source)):
            source, is_video = still, False
        draft = Draft(
            source=source, is_video=is_video, target=target, pack_known=pack_known,
            adding_title=adding_title, source_msg_id=source_msg_id, emoji_hint=emoji_hint,
        )  # fmt: skip
        await drafts.render(draft, EditOptions(shape=shape))
    except ConversionError as exc:
        await status.edit_text(f"{exc}")
        return False
    except TelegramBadRequest as exc:
        await status.edit_text(explain(exc))
        return False
    await safe_delete(bot, chat_id, status.message_id)
    if not drafts.claim(user_id, token):  # cancelled, or newer media arrived while converting
        return False
    drafts.put(user_id, draft)
    if draft.adding_title and state:
        await show_preview(bot, chat_id, draft)
        await state.set_state(Flow.emoji)
        kb = ui.emoji_kb(draft.id, adding=True)
        draft.editor_msg_id = (
            await bot.send_message(chat_id, ui.emoji_step_text(draft), reply_markup=kb)
        ).message_id
        return True
    await show_draft(bot, chat_id, draft)
    return True


async def bound_draft(cb: CallbackQuery, draft_id: int, drafts: DraftStore) -> Draft | None:
    """The draft a button was made for, or None (with an explanation) if it is gone or replaced."""
    draft = drafts.get(cb.from_user.id)
    if not draft:
        await cb.answer(ui.EXPIRED, show_alert=True)
        return None
    if draft.id != draft_id:
        await cb.answer(ui.EARLIER_STICKER, show_alert=True)
        return None
    return draft


@router.callback_query(ui.EditCB.filter(F.action.in_({"shape", "timing"})))
async def on_edit(cb: CallbackQuery, callback_data: ui.EditCB, bot: Bot, drafts: DraftStore) -> None:
    draft = await bound_draft(cb, callback_data.draft, drafts)
    if not draft or draft.is_copy:
        return
    if draft.lock.locked():
        await cb.answer("Still working on the previous change")
        return
    async with draft.lock:
        # computed under the lock, so a quick second tap builds on the first one
        await apply_edit(cb, callback_data, bot, draft, drafts)


async def apply_edit(
    cb: CallbackQuery, callback_data: ui.EditCB, bot: Bot, draft: Draft, drafts: DraftStore
) -> None:
    o = draft.opts
    match callback_data.action:
        case "shape" if callback_data.value in ui.SHAPE_LABELS:
            new = replace(o, shape=callback_data.value)
        case "shape":
            new = o
        case _:
            new = replace(o, speed_up=callback_data.value == "speed")
    if new == o:
        await cb.answer("Already like that")
        return
    await cb.answer()
    await rerender(cb.message, bot, draft, drafts, new)


async def rerender(panel: Message, bot: Bot, draft: Draft, drafts: DraftStore, opts: EditOptions) -> None:
    with contextlib.suppress(TelegramBadRequest):
        await panel.edit_text(ui.editor_text(draft) + "\n\n" + ui.PROCESSING)
    await bot.send_chat_action(panel.chat.id, ChatAction.CHOOSE_STICKER)
    try:
        await drafts.render(draft, opts)
    except ConversionError as exc:
        # the draft keeps its previous options, so the panel still matches the preview
        await panel.answer(f"{exc}")
    if drafts.get(panel.chat.id) is not draft:  # private chat: the chat id is the user id
        return
    await show_draft(bot, panel.chat.id, draft)


@router.callback_query(ui.EditCB.filter(F.action == "cancel"))
async def on_cancel_draft(
    cb: CallbackQuery, callback_data: ui.EditCB, bot: Bot, state: FSMContext, drafts: DraftStore
) -> None:
    draft = await bound_draft(cb, callback_data.draft, drafts)
    if not draft:
        return
    await safe_delete(bot, cb.message.chat.id, draft.preview_msg_id)
    drafts.drop(cb.from_user.id)
    await state.set_state(None)
    text = "⏭ Skipped. Send the next one" if draft.adding_title else "Discarded. Send something new whenever"
    await cb.message.edit_text(text)
    await cb.answer()


@router.callback_query(ui.EditCB.filter(F.action == "look"))
async def on_change_look(cb: CallbackQuery, callback_data: ui.EditCB, bot: Bot, drafts: DraftStore) -> None:
    """Adding mode skips the look step; this opens it for one sticker."""
    draft = await bound_draft(cb, callback_data.draft, drafts)
    if not draft:
        return
    await cb.answer()
    await safe_delete(bot, cb.message.chat.id, cb.message.message_id)
    await show_draft(bot, cb.message.chat.id, draft)


@router.callback_query(ui.EditCB.filter(F.action == "done"))
async def on_done(
    cb: CallbackQuery,
    callback_data: ui.EditCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    draft = await bound_draft(cb, callback_data.draft, drafts)
    if not draft:
        return
    if draft.lock.locked():
        await cb.answer(ui.STILL_WORKING)
        return
    await cb.answer()
    await route_draft(cb.message, cb.from_user.id, bot, state, db, drafts, draft)


async def route_draft(
    panel: Message, user_id: int, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore, draft: Draft
) -> None:
    """Studio is done: a replacement goes straight in (keeping its emoji), anything else asks for one."""
    with contextlib.suppress(TelegramBadRequest):
        await panel.edit_reply_markup(reply_markup=None)
    if draft.is_replacement:
        await finalize(panel, user_id, bot, state, db, drafts, draft, [draft.target.emoji or "🙂"])
        return
    await state.set_state(Flow.emoji)
    kb = ui.emoji_kb(draft.id, draft.emoji_hint, adding=bool(draft.adding_title))
    await panel.answer(ui.emoji_step_text(draft), reply_markup=kb)


async def pickable_packs(db: Database, user_id: int, draft: Draft) -> list[Pack]:
    """The packs a sticker can go into; the one used last comes first, the rest keep their order."""
    packs = [p for p in await db.list_packs(user_id, kind="regular") if p.id not in draft.excluded_packs]
    last = await db.last_used_pack_id(user_id)
    return sorted(packs, key=lambda p: p.id != last)


async def after_emoji(
    msg: Message,
    user_id: int,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
    draft: Draft,
    emojis: list[str],
) -> None:
    """Upload if the pack is known, otherwise ask for it (or for a new pack's title if there are none)."""
    draft.emojis = emojis
    data = await state.get_data()
    if (draft.target and not draft.is_replacement) or (data.get("pending_pack") or {}).get("name"):
        await finalize(msg, user_id, bot, state, db, drafts, draft, emojis)
        return
    await state.set_state(None)
    packs = await pickable_packs(db, user_id, draft)
    if not packs:
        await state.update_data(new_from_draft=True)
        await state.set_state(Flow.title)
        await msg.answer(
            "No packs yet, so this one starts the first\n\n" + ui.ASK_TITLE, reply_markup=ui.back_kb("studio")
        )
        return
    await msg.answer(ui.pack_step_text(draft), reply_markup=ui.pick_pack_kb(packs, draft.id))


@router.callback_query(ui.PickCB.filter())
async def on_pick(
    cb: CallbackQuery,
    callback_data: ui.PickCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    draft = drafts.get(cb.from_user.id)
    if not draft or draft.id != callback_data.draft or draft.emojis is None:
        await cb.answer(ui.EARLIER_STICKER, show_alert=True)
        return
    await cb.answer()
    if callback_data.pack_id == 0:
        await state.update_data(new_from_draft=True, pending_pack=None)
        await state.set_state(Flow.title)
        await cb.message.edit_text(ui.ASK_TITLE, reply_markup=ui.back_kb("studio"))
        return
    pack = await db.get_pack_by_id(callback_data.pack_id, cb.from_user.id)
    if not pack:  # the sticker is still here: offer the packs that are left
        packs = await pickable_packs(db, cb.from_user.id, draft)
        await cb.message.edit_text(ui.PACK_GONE_PICK, reply_markup=ui.pick_pack_kb(packs, draft.id))
        return
    draft.target = Target(pack_id=pack.id)
    await cb.message.edit_text(f"Into <b>{escape(pack.title)}</b> it goes")
    await finalize(cb.message, cb.from_user.id, bot, state, db, drafts, draft, draft.emojis or ["🙂"])


@router.callback_query(ui.PickPageCB.filter())
async def on_pick_page(
    cb: CallbackQuery, callback_data: ui.PickPageCB, db: Database, drafts: DraftStore
) -> None:
    draft = drafts.get(cb.from_user.id)
    if not draft or draft.id != callback_data.draft:
        await cb.answer(ui.EARLIER_STICKER, show_alert=True)
        return
    await cb.answer()
    packs = await pickable_packs(db, cb.from_user.id, draft)
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=ui.pick_pack_kb(packs, draft.id, callback_data.page))


@router.callback_query(ui.EmojiCB.filter(F.emoji.func(is_single_emoji)), Flow.emoji)
async def on_emoji_button(
    cb: CallbackQuery,
    callback_data: ui.EmojiCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    draft = drafts.get(cb.from_user.id)
    if not draft or draft.id != callback_data.draft:
        await cb.answer(ui.EARLIER_STICKER, show_alert=True)
        return
    await cb.answer(callback_data.emoji)
    await cb.message.edit_text(f"Emoji: {callback_data.emoji}")
    await after_emoji(cb.message, cb.from_user.id, bot, state, db, drafts, draft, [callback_data.emoji])


@router.message(Flow.emoji, F.text)
async def on_emoji_text(
    message: Message, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    emojis = parse_emojis(message.text)
    if not emojis:
        await message.answer(ui.NOT_EMOJI)
        return
    draft = drafts.get(message.from_user.id)
    if not draft:
        await state.set_state(None)
        await message.answer(ui.EXPIRED)
        return
    await after_emoji(message, message.from_user.id, bot, state, db, drafts, draft, emojis)


async def has_open_draft(message: Message, drafts: DraftStore) -> bool:
    return drafts.get(message.from_user.id) is not None


@router.message(StateFilter(None), F.text, has_open_draft)
async def on_text_with_open_draft(
    message: Message, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    """Text while a draft waits: an emoji is taken as its emoji, anything else gets a nudge."""
    draft = drafts.get(message.from_user.id)
    if draft.lock.locked():
        await message.answer(ui.STILL_WORKING)
        return
    emojis = parse_emojis(message.text)
    if not emojis or "".join(emojis) != "".join(message.text.split()) or draft.is_replacement:
        await message.answer(ui.LOOK_HINT_REPLACE if draft.is_replacement else ui.LOOK_HINT)
        return
    with contextlib.suppress(TelegramBadRequest):  # the look step is over: its buttons go
        await bot.edit_message_reply_markup(chat_id=message.chat.id, message_id=draft.editor_msg_id)
    await after_emoji(message, message.from_user.id, bot, state, db, drafts, draft, emojis)


async def leave_step(state: FSMContext, started_in: str | None) -> None:
    """Reset the dialogue state, unless the user has moved on to something else meanwhile."""
    if await state.get_state() == started_in:
        await state.set_state(None)


async def finalize(
    msg: Message,
    user_id: int,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
    draft: Draft,
    emojis: list[str],
) -> None:
    if draft.lock.locked():
        return  # a double tap: the first upload is already running
    async with draft.lock:
        started_in = await state.get_state()
        target = draft.target
        mode = None if not target else "replace" if target.is_replacement else "add"
        pending = (await state.get_data()).get("pending_pack") or {}
        pack = await db.get_pack_by_id(target.pack_id, user_id) if target else None
        if mode and not pack:
            await leave_step(state, started_in)
            if mode == "replace":  # nothing left to replace in
                drafts.drop(user_id)
                await msg.answer(ui.PACK_GONE, reply_markup=ui.my_packs_kb())
                return
            # the sticker is still here: forget the pack (and adding mode with it) and offer the others
            await state.update_data(adding_to=None)
            draft.target, draft.pack_known, draft.adding_title = None, False, None
            packs = await pickable_packs(db, user_id, draft)
            await msg.answer(ui.PACK_GONE_PICK, reply_markup=ui.pick_pack_kb(packs, draft.id))
            return
        if not mode and not pending.get("name"):
            await msg.answer("Pick a pack first: tap Next again")
            return

        status = await msg.answer("<i>Uploading…</i>")
        try:
            if mode == "add":
                await with_copy_fallback(
                    bot,
                    draft,
                    emojis,
                    lambda s: bot.add_sticker_to_set(user_id=user_id, name=pack.name, sticker=s),
                )
                verb = "Added to"
            elif mode == "replace":
                await with_copy_fallback(
                    bot,
                    draft,
                    emojis,
                    lambda s: bot.replace_sticker_in_set(
                        user_id=user_id, name=pack.name, old_sticker=target.replace, sticker=s
                    ),
                )
                verb = "Replaced in"
            else:
                await with_copy_fallback(
                    bot,
                    draft,
                    emojis,
                    lambda s: bot.create_new_sticker_set(
                        user_id=user_id,
                        name=pending["name"],
                        title=pending["title"],
                        stickers=[s],
                        sticker_type="regular",
                    ),
                )
                pack = await db.add_pack(pending["name"], user_id, pending["title"])
                verb = "Created"
        except TelegramBadRequest as exc:
            await leave_step(state, started_in)
            if mode != "add":
                # a replacement or a new pack failed: back to the studio to retry or cancel
                await status.edit_text(explain(exc))
                await show_draft(bot, msg.chat.id, draft)
                return
            # e.g. a full pack: the sticker and its emoji are still here, so offer the other packs
            if draft.adding_title:  # the next stickers would fail the same way
                await state.update_data(adding_to=None)
                draft.adding_title = None
            draft.excluded_packs.add(target.pack_id)
            draft.target, draft.pack_known = None, False
            others = await pickable_packs(db, user_id, draft)
            await status.edit_text(
                f"{explain(exc)}. Pick another pack", reply_markup=ui.pick_pack_kb(others, draft.id)
            )
            return

    if mode != "replace":
        await db.mark_used(pack.id)
    if drafts.get(user_id) is draft:  # the user may have started a new draft meanwhile
        drafts.drop(user_id)
    await leave_step(state, started_in)
    if not mode and ((await state.get_data()).get("pending_pack") or {}).get("name") == pending.get("name"):
        await state.update_data(pending_pack=None, new_from_draft=None)
    position = target.position if target else -1
    await show_result(bot, msg.chat.id, status, pack, verb, emojis, draft, position)
    await open_next_held(bot, msg.chat.id, user_id, state, db, drafts)


async def show_result(
    bot: Bot,
    chat_id: int,
    status: Message,
    pack: Pack,
    verb: str,
    emojis: list[str],
    draft: Draft,
    position: int = -1,
) -> None:
    await safe_delete(bot, chat_id, status.message_id)
    await safe_delete(bot, chat_id, draft.preview_msg_id)  # the real sticker below replaces the preview
    reply = (
        ReplyParameters(message_id=draft.source_msg_id, allow_sending_without_reply=True)
        if draft.source_msg_id
        else None
    )
    with contextlib.suppress(TelegramBadRequest):
        sticker_set = await bot.get_sticker_set(pack.name)
        position = position if -1 <= position < len(sticker_set.stickers) else -1
        # answers the user's photo, so a long chat shows what went where; tapping it opens the pack
        await bot.send_sticker(chat_id, sticker_set.stickers[position].file_id, reply_parameters=reply)
    text = f"✅ {verb} <b>{escape(pack.title)}</b>, as {''.join(emojis)}"
    if draft.adding_title:
        await bot.send_message(chat_id, text + ". Send the next one", reply_markup=ui.adding_kb(pack))
    else:
        await bot.send_message(chat_id, text, reply_markup=ui.added_kb(pack))
