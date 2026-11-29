"""Pack creation, pack management and single-sticker editing."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InputSticker,
    Message,
    Sticker,
    StickerSet,
)

from .. import ui
from ..db import Database, Pack
from ..drafts import DraftStore, Target
from ..media import ConversionError, EditOptions, looks_square, render_cover, render_cover_video
from ..service import (
    MAX_STICKERS,
    copy_pack,
    describe_formats,
    edit_or_send,
    explain,
    find_sticker,
    is_single_emoji,
    new_set_name,
    not_square,
    parse_emojis,
    resilient,
    send_sticker_file,
    slugify,
    sticker_format,
    visible_sizes,
)
from ..states import Flow
from .studio import finalize, open_in_studio

router = Router(name="packs")
# packs being squared right now: a second run would fail on already replaced file_ids
_squaring: set[int] = set()
# users whose pack is being recreated: copying twice would create two packs
_copying: set[int] = set()


async def pack_for(cb: CallbackQuery, db: Database, pack_id: int) -> Pack | None:
    """The user's pack, or None after telling them it's gone."""
    pack = await db.get_pack_by_id(pack_id, cb.from_user.id)
    if not pack:
        await cb.answer(ui.PACK_GONE, show_alert=True)
    return pack


_recreate_requests = itertools.count(1)


async def bot_username(bot: Bot) -> str:
    return (await bot.me()).username or ""


async def start_new_pack(message: Message, state: FSMContext, drafts: DraftStore, edit: bool = False) -> None:
    # a new pack starts clean: a pending "replace" or "add", or a draft made for one, must not leak in
    await state.clear()
    drafts.drop(message.chat.id)  # private chats only, so the chat id is the user id
    await state.set_state(Flow.title)
    await edit_or_send(message, ui.ASK_TITLE, ui.back_kb(), edit)


@router.message(Flow.title, F.text)
async def on_title(message: Message, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore) -> None:
    """The title is the only thing asked: "tay" -> link "tay_k3x9q_by_<bot>"."""
    title = message.text.strip()
    if not 1 <= len(title) <= 64:
        await message.answer(ui.TITLE_LIMIT)
        return
    user_id = message.from_user.id
    name = await new_set_name(bot, title)
    data = await state.get_data()
    if data.get("recreate_from"):
        await state.clear()
        await start_recreate(message, bot, state, db, drafts, user_id, data["recreate_from"], name, title)
        return
    await state.update_data(pending_pack={"title": title, "name": name})
    await state.set_state(None)
    draft = drafts.get(user_id)
    if draft and data.get("new_from_draft"):
        draft.target = None
        await finalize(message, user_id, bot, state, db, drafts, draft, draft.emojis or ["🙂"])
        return
    await message.answer(ui.SEND_FIRST.format(title=escape(title)), reply_markup=ui.back_kb())


async def render_packs(
    message: Message, db: Database, user_id: int, edit: bool, tab: str | None = None, page: int = 0
) -> None:
    packs, outside = await db.list_packs(user_id), await db.list_outside(user_id)
    tab = tab or ("here" if packs or not outside else "else")
    items = packs if tab == "here" else outside
    text = ui.packs_text(tab, len(packs), len(outside))
    kb = ui.packs_kb(tab, page, items, len(packs), len(outside))
    await edit_or_send(message, text, kb, edit)


async def render_pack(message: Message, bot: Bot, db: Database, pack: Pack, edit: bool) -> None:
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest:
        await db.delete_pack(pack.name)
        await message.answer(ui.gone_text(pack.title), reply_markup=ui.my_packs_kb())
        return
    if sticker_set.title != pack.title:
        await db.rename_pack(pack.name, sticker_set.title)
        pack.title = sticker_set.title
    odd = sum(await not_square(bot, sticker_set.stickers))
    text = ui.pack_text(pack, len(sticker_set.stickers), describe_formats(sticker_set), odd)
    kb = ui.pack_kb(pack, odd)
    await edit_or_send(message, text, kb, edit)


@router.callback_query(ui.PackCB.filter())
async def on_pack(
    cb: CallbackQuery, callback_data: ui.PackCB, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    if not (pack := await pack_for(cb, db, callback_data.pack_id)):
        return
    match callback_data.action:
        case "open":
            await state.set_state(None)
            await cb.answer()
            await render_pack(cb.message, bot, db, pack, edit=True)
        case "add":
            # adding mode: every photo goes to this pack in its shape until Done
            await state.set_state(None)
            await state.update_data(adding_to=pack.id, next_target=None)
            await cb.answer()
            await cb.message.answer(ui.adding_text(pack), reply_markup=ui.adding_kb(pack))
        case "done_adding":
            await state.update_data(adding_to=None)
            await cb.answer("Done")
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_reply_markup(reply_markup=None)
            await render_pack(cb.message, bot, db, pack, edit=False)
        case "pshape":
            await cb.answer()
            text = (
                f"<b>Shape for new stickers in {escape(pack.title)}</b>\n\nUsed when you add stickers to it"
            )
            await cb.message.edit_text(text, reply_markup=ui.shape_kb(pack))
        case "rename":
            await state.set_state(Flow.rename)
            await state.update_data(rename_pack_id=pack.id)
            await cb.answer()
            await cb.message.answer(
                f"Send a new title for <b>{escape(pack.title)}</b>, up to 64 characters",
                reply_markup=ui.back_kb("pack", pack.id),
            )
        case "cover":
            await state.set_state(Flow.cover)
            await state.update_data(cover_pack_id=pack.id)
            await cb.answer()
            await cb.message.answer(ui.ASK_COVER, reply_markup=ui.cover_kb(pack))
        case "cover_reset":
            await state.set_state(None)
            # omitting the thumbnail makes Telegram show the first sticker again
            fmt = sticker_format((await bot.get_sticker_set(pack.name)).stickers[0])
            with contextlib.suppress(TelegramBadRequest):  # nothing to reset if no cover was set
                await bot.set_sticker_set_thumbnail(name=pack.name, user_id=cb.from_user.id, format=fmt)
            await cb.answer("The first sticker is the cover again")
            await render_pack(cb.message, bot, db, pack, edit=True)
        case "edit":
            await cb.answer()
            await cb.message.answer(
                f"Send me the sticker from <b>{escape(pack.title)}</b> you want to change",
                reply_markup=ui.back_kb("pack", pack.id),
            )
        case "relink":
            await cb.answer()
            text = ui.relink_text(pack, slugify(pack.title) or "pack", await bot_username(bot))
            await cb.message.edit_text(text, reply_markup=ui.confirm_relink_kb(pack))
        case "relink_yes":
            await cb.answer()
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_reply_markup(reply_markup=None)
            await move_to_new_link(cb.message, bot, db, cb.from_user.id, pack)
        case "delete":
            await cb.answer()
            await cb.message.edit_text(
                f"Delete <b>{escape(pack.title)}</b> for everyone? There's no undo",
                reply_markup=ui.confirm_delete_pack_kb(pack),
            )
        case "square":
            await cb.answer()
            await cb.message.edit_text(
                f"Make every sticker in <b>{escape(pack.title)}</b> square?\n\n"
                "<b>Crop</b> fills the square, edges may go\n"
                "<b>Pad</b> keeps everything and adds transparent margins\n\n"
                "Each sticker stays in its place, with its emoji",
                reply_markup=ui.confirm_square_kb(pack),
            )
        case "square_crop" | "square_fit":
            if pack.id in _squaring:
                await cb.answer("Already on it")
                return
            await cb.answer("Working on it")
            shape = "crop" if callback_data.action == "square_crop" else "fit"
            await square_whole_pack(cb.message, bot, db, pack, cb.from_user.id, shape, drafts)
        case "delete_yes":
            try:
                await bot.delete_sticker_set(pack.name)
            except TelegramBadRequest as exc:
                if "STICKERSET_INVALID" not in str(exc):
                    await cb.answer(explain(exc)[:200], show_alert=True)
                    return
            await db.delete_pack(pack.name)
            await cb.answer("Deleted")
            await render_packs(cb.message, db, cb.from_user.id, edit=True)


async def square_whole_pack(
    panel: Message, bot: Bot, db: Database, pack: Pack, user_id: int, shape: str, drafts: DraftStore
) -> None:
    _squaring.add(pack.id)
    try:
        await _square_stickers(panel, bot, db, pack, user_id, shape, drafts)
    finally:
        _squaring.discard(pack.id)


async def _square_stickers(
    panel: Message, bot: Bot, db: Database, pack: Pack, user_id: int, shape: str, drafts: DraftStore
) -> None:
    sticker_set = await bot.get_sticker_set(pack.name)
    flags = await not_square(bot, sticker_set.stickers)
    todo = [(pos, s) for (pos, s), odd in zip(enumerate(sticker_set.stickers), flags, strict=True) if odd]
    replaced: list[int] = []  # positions; replaceStickerInSet keeps them, while file_ids change
    failed = 0
    for i, (pos, st) in enumerate(todo, 1):
        with contextlib.suppress(TelegramBadRequest):
            await panel.edit_text(f"Squaring… {i} of {len(todo)}")
        try:
            data = (await bot.download(st.file_id)).read()
            result = await drafts.convert(data, st.is_video, EditOptions(shape=shape))
            new = InputSticker(
                sticker=BufferedInputFile(result.data, "sticker.webm" if st.is_video else "sticker.webp"),
                format="video" if st.is_video else "static",
                # the Sticker object exposes only the first emoji, so extra ones are lost
                emoji_list=[st.emoji or "🙂"],
            )
            await resilient(
                lambda old=st.file_id, new=new: bot.replace_sticker_in_set(
                    user_id=user_id, name=pack.name, old_sticker=old, sticker=new
                )
            )
            replaced.append(pos)
        except (TelegramAPIError, ConversionError):
            failed += 1
    summary = f"Squared {len(replaced)} sticker{'s' if len(replaced) != 1 else ''}"
    if failed:
        summary += f", {failed} refused"
    await panel.answer(summary)
    await send_stickers_at(bot, panel.chat.id, pack.name, replaced)
    await render_pack(panel, bot, db, pack, edit=False)


async def send_stickers_at(bot: Bot, chat_id: int, set_name: str, positions: list[int]) -> None:
    """Show the stickers that just changed, so the result can be checked without opening the pack."""
    if not positions:
        return
    stickers = (await bot.get_sticker_set(set_name)).stickers
    for pos in positions:
        if pos < len(stickers):
            await resilient(lambda file_id=stickers[pos].file_id: bot.send_sticker(chat_id, file_id))


async def start_recreate(
    message: Message,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
    user_id: int,
    source_name: str,
    name: str,
    title: str,
) -> None:
    """Ask whether to square non-square stickers, then copy; skip the question if all are square."""
    try:
        source = await bot.get_sticker_set(source_name)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    stickers = source.stickers[:MAX_STICKERS]
    odd = sum(await not_square(bot, stickers))
    if not odd:
        await recreate_here(message, bot, db, drafts, user_id, source_name, name, title, shape=None)
        return
    request = next(_recreate_requests)
    await state.update_data(
        recreate={"request": request, "source": source_name, "name": name, "title": title}
    )
    await message.answer(
        ui.square_question_text(odd, len(stickers)), reply_markup=ui.square_choice_kb(request)
    )


@router.callback_query(ui.SquareCB.filter())
async def on_square_choice(
    cb: CallbackQuery,
    callback_data: ui.SquareCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    pending = (await state.get_data()).get("recreate")
    if not pending or pending.get("request") != callback_data.request:
        await cb.answer("This question is out of date", show_alert=True)
        return
    await cb.answer()
    await state.update_data(recreate=None)
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=None)
    shape = None if callback_data.shape == "keep" else callback_data.shape
    await recreate_here(
        cb.message,
        bot,
        db,
        drafts,
        cb.from_user.id,
        pending["source"],
        pending["name"],
        pending["title"],
        shape,
    )


async def copy_with_progress(
    message: Message,
    bot: Bot,
    user_id: int,
    source_name: str,
    name: str,
    title: str,
    verb: str,
    prepare: Callable[[StickerSet], Awaitable[Callable[[Sticker], Awaitable[bytes | None]]]],
) -> tuple[StickerSet, Message, int, int] | None:
    """Copy a pack into `name`, showing progress as "<verb>… n of total".

    `prepare` sees the source pack and returns what copy_pack needs to replace a sticker.
    Returns the source, the progress message and the copied and refused counts, or None if the
    copy didn't happen, which the user has already been told.
    """
    if user_id in _copying:
        await message.answer("Already copying a pack. Give it a moment")
        return None
    _copying.add(user_id)
    try:
        try:
            source = await bot.get_sticker_set(source_name)
        except TelegramBadRequest as exc:
            await message.answer(explain(exc))
            return None
        status = await message.answer(f"{verb}… 1 of {min(len(source.stickers), MAX_STICKERS)}")

        async def progress(done: int, total: int) -> None:
            with contextlib.suppress(TelegramBadRequest):
                await status.edit_text(f"{verb}… {done} of {total}")

        replacement = await prepare(source)
        try:
            copied, refused = await copy_pack(
                bot, user_id, source, name, title or source.title, progress, replacement
            )
        except TelegramAPIError as exc:
            await status.edit_text(f"{explain(exc)}. Nothing was changed, try again")
            return None
        return source, status, copied, refused
    finally:
        _copying.discard(user_id)


async def move_to_new_link(message: Message, bot: Bot, db: Database, user_id: int, pack: Pack) -> None:
    """Telegram can't rename a link: copy the pack to a link made from its title, then drop the old one."""

    async def as_is(_: StickerSet) -> Callable[[Sticker], Awaitable[bytes | None]]:
        async def keep(_: Sticker) -> None:
            return None

        return keep

    new_name = await new_set_name(bot, pack.title)
    done = await copy_with_progress(message, bot, user_id, pack.name, new_name, pack.title, "Moving", as_is)
    if not done:
        return
    _, status, copied, refused = done
    total = copied + refused
    if refused:
        # deleting now would lose those stickers: keep both and let the user decide
        await db.add_pack(new_name, user_id, pack.title)
        await status.edit_text(
            f"Copied {copied} of {total}, Telegram refused {refused}. "
            "The old pack stays, so nothing is lost. Both are in My packs now"
        )
        return
    await db.move_pack(pack.id, new_name)
    old_name, pack.name = pack.name, new_name
    try:
        await bot.delete_sticker_set(old_name)
        await status.edit_text(f"Moved to {pack.link.removeprefix('https://')}. The old link no longer works")
    except TelegramBadRequest as exc:
        await status.edit_text(
            f"Moved to {pack.link.removeprefix('https://')}, but the old pack stays. {explain(exc)}"
        )
    await render_pack(message, bot, db, pack, edit=False)


async def recreate_here(
    message: Message,
    bot: Bot,
    db: Database,
    drafts: DraftStore,
    user_id: int,
    source_name: str,
    name: str,
    title: str,
    shape: str | None,
) -> None:
    """Copy a pack made elsewhere into a new pack this bot can edit, squaring stickers if asked."""
    squared = 0

    async def squarer(source: StickerSet) -> Callable[[Sticker], Awaitable[bytes | None]]:
        stickers = source.stickers[:MAX_STICKERS]
        flags = await not_square(bot, stickers) if shape else [False] * len(stickers)
        odd = {st.file_unique_id for st, flag in zip(stickers, flags, strict=True) if flag}

        async def squared_version(st: Sticker) -> bytes | None:
            nonlocal squared
            if st.file_unique_id not in odd:
                return None
            try:
                data = (await bot.download(st.file_id)).read()
                result = await drafts.convert(data, st.is_video, EditOptions(shape=shape))
            except (TelegramBadRequest, ConversionError):
                return None  # copied as is rather than lost
            squared += 1
            return result.data

        return squared_version

    done = await copy_with_progress(message, bot, user_id, source_name, name, title, "Copying", squarer)
    if not done:
        return
    source, status, copied, refused = done
    pack = await db.add_pack(name, user_id, title or source.title)
    await db.forget_outside_named(user_id, source_name)

    summary = f"<b>{escape(pack.title)}</b> is yours now · {copied} sticker{'s' if copied != 1 else ''}"
    if squared:
        summary += f", {squared} made square"
    if refused:
        summary += f", {refused} Telegram wouldn't copy"
    if len(source.stickers) > MAX_STICKERS:
        summary += f"\nThe original has more than {MAX_STICKERS}, so only the first {MAX_STICKERS} came over"
    summary += "\n\n<i>Each sticker kept its first emoji. Keywords don't travel between packs</i>"
    await status.edit_text(summary)
    await render_pack(message, bot, db, pack, edit=False)


@router.callback_query(ui.PacksCB.filter())
async def on_packs_page(
    cb: CallbackQuery, callback_data: ui.PacksCB, state: FSMContext, db: Database
) -> None:
    await cb.answer()
    await state.clear()
    await render_packs(
        cb.message, db, cb.from_user.id, edit=True, tab=callback_data.tab, page=callback_data.page
    )


@router.message(Flow.cover, F.photo | F.document | F.sticker)
async def on_cover(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    pack = await db.get_pack_by_id((await state.get_data()).get("cover_pack_id") or 0, message.from_user.id)
    st = message.sticker
    if st and (st.is_video or st.is_animated):
        await message.answer("A still picture, please. Animated covers aren't supported here")
        return
    file_id = message.photo[-1].file_id if message.photo else st.file_id if st else message.document.file_id
    if not pack:
        await state.set_state(None)
        await message.answer(ui.PACK_GONE, reply_markup=ui.my_packs_kb())
        return
    try:
        picture = (await bot.download(file_id)).read()
        cover = await asyncio.to_thread(render_cover, picture)
        try:
            await bot.set_sticker_set_thumbnail(
                name=pack.name,
                user_id=message.from_user.id,
                format="static",
                thumbnail=BufferedInputFile(cover, "cover.webp"),
            )
        except TelegramBadRequest:
            # the cover's format must match the pack's: video packs need a WEBM cover
            video = await render_cover_video(picture)
            await bot.set_sticker_set_thumbnail(
                name=pack.name,
                user_id=message.from_user.id,
                format="video",
                thumbnail=BufferedInputFile(video, "cover.webm"),
            )
    except (ConversionError, TelegramBadRequest) as exc:
        reason = explain(exc) if isinstance(exc, TelegramBadRequest) else exc
        await message.answer(f"{reason}. Try another picture", reply_markup=ui.cover_kb(pack))
        return
    await state.set_state(None)
    await message.answer("New cover is on")
    await render_pack(message, bot, db, pack, edit=False)


@router.message(Flow.cover)
async def on_cover_not_picture(message: Message, state: FSMContext, db: Database) -> None:
    pack = await db.get_pack_by_id((await state.get_data()).get("cover_pack_id") or 0, message.from_user.id)
    kb = ui.cover_kb(pack) if pack else ui.back_kb("packs")
    await message.answer("Send a picture, please", reply_markup=kb)


@router.callback_query(ui.ShapeCB.filter(F.shape.in_(ui.SHAPE_LABELS)))
async def on_pack_shape(cb: CallbackQuery, callback_data: ui.ShapeCB, bot: Bot, db: Database) -> None:
    if not (pack := await pack_for(cb, db, callback_data.pack_id)):
        return
    await db.set_shape(pack.id, callback_data.shape)
    pack.shape = callback_data.shape
    await cb.answer(f"New stickers: {ui.SHAPE_LABELS[pack.shape].lower()}")
    await render_pack(cb.message, bot, db, pack, edit=True)


@router.message(Flow.rename, F.text)
async def on_rename(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    title = message.text.strip()
    if not 1 <= len(title) <= 64:
        await message.answer(ui.TITLE_LIMIT)
        return
    data = await state.get_data()
    pack = await db.get_pack_by_id(data.get("rename_pack_id") or 0, message.from_user.id)
    await state.set_state(None)
    if not pack:
        await message.answer(ui.PACK_GONE, reply_markup=ui.my_packs_kb())
        return
    try:
        await bot.set_sticker_set_title(name=pack.name, title=title)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await db.rename_pack(pack.name, title)
    pack.title = title
    await message.answer("Renamed")
    await render_pack(message, bot, db, pack, edit=False)


async def show_sticker_menu(message: Message, bot: Bot, pack: Pack, uid: str, edit: bool) -> None:
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    found = find_sticker(sticker_set, uid)
    if not found:
        await message.answer(ui.STICKER_GONE)
        return
    pos, st = found
    ((w, h),) = await visible_sizes(bot, [st])
    text = ui.sticker_text(pack, pos, len(sticker_set.stickers), st.emoji, w, h)
    kb = ui.sticker_kb(pack, uid, square=looks_square(w, h), editable=not st.is_animated)
    if edit:
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_text(text, reply_markup=kb)
        return
    await message.reply(text, reply_markup=kb)


@router.callback_query(ui.StickerCB.filter())
async def on_sticker_action(
    cb: CallbackQuery,
    callback_data: ui.StickerCB,
    bot: Bot,
    state: FSMContext,
    db: Database,
    drafts: DraftStore,
) -> None:
    if not (pack := await pack_for(cb, db, callback_data.pack_id)):
        return
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest as exc:
        await cb.answer(explain(exc)[:200], show_alert=True)
        return
    found = find_sticker(sticker_set, callback_data.uid)
    if not found:
        await cb.answer(ui.STICKER_GONE, show_alert=True)
        return
    pos, st = found
    last = len(sticker_set.stickers) - 1
    # the sticker as a target, for both "edit look" and "replace"
    replacing = Target(pack_id=pack.id, replace=st.file_id, emoji=st.emoji, position=pos)
    action = callback_data.action

    try:
        if action in ("first", "prev", "next", "last"):
            new = {"first": 0, "prev": max(0, pos - 1), "next": min(last, pos + 1), "last": last}[action]
            if new == pos:
                await cb.answer("It's already there")
                return
            await bot.set_sticker_position_in_set(sticker=st.file_id, position=new)
            await cb.answer(f"Moved to {new + 1}")
            await show_sticker_menu(cb.message, bot, pack, callback_data.uid, edit=True)
        elif action == "studio":
            if st.is_animated:
                await cb.answer(
                    "Animated stickers are vector, so they're always square already", show_alert=True
                )
                return
            await state.set_state(None)
            await cb.answer()
            await open_in_studio(
                bot, cb.message.chat.id, cb.from_user.id, st.file_id, st.is_video, "crop", replacing, drafts
            )
        elif action == "emoji":
            await state.set_state(Flow.sticker_emoji)
            await state.update_data(sticker_edit={"pack_id": pack.id, "uid": callback_data.uid})
            await cb.answer()
            kb = ui.sticker_emoji_kb(pack, callback_data.uid, st.emoji)
            await cb.message.answer(ui.ASK_EMOJI, reply_markup=kb)
        elif action == "keywords":
            await state.set_state(Flow.sticker_keywords)
            await state.update_data(sticker_edit={"pack_id": pack.id, "uid": callback_data.uid})
            await cb.answer()
            await cb.message.answer(ui.ASK_KEYWORDS, reply_markup=ui.back_kb("pack", pack.id))
        elif action == "download":
            await cb.answer()
            await send_sticker_file(bot, cb.message.chat.id, st.file_id, sticker_format(st))
        elif action == "replace":
            await state.set_state(None)
            await state.update_data(next_target=asdict(replacing))
            await cb.answer()
            await cb.message.answer(ui.SEND_REPLACEMENT, reply_markup=ui.back_kb("pack", pack.id))
        elif action == "delete":
            await cb.answer()
            await cb.message.edit_text(
                f"Delete sticker {pos + 1} from <b>{escape(pack.title)}</b>?",
                reply_markup=ui.confirm_delete_sticker_kb(pack, callback_data.uid),
            )
        elif action == "delete_yes":
            await bot.delete_sticker_from_set(sticker=st.file_id)
            await cb.answer("Deleted")
            await render_pack(cb.message, bot, db, pack, edit=True)
    except TelegramBadRequest as exc:
        await cb.answer(explain(exc)[:200], show_alert=True)


async def _sticker_from_state(
    bot: Bot, state: FSMContext, db: Database, user_id: int
) -> tuple[Pack, Sticker] | None:
    info = (await state.get_data()).get("sticker_edit") or {}
    pack = await db.get_pack_by_id(info.get("pack_id") or 0, user_id)
    if not pack:
        return None
    found = find_sticker(await bot.get_sticker_set(pack.name), info.get("uid", ""))
    return (pack, found[1]) if found else None


async def _apply_sticker_emoji(
    message: Message, bot: Bot, db: Database, located: tuple[Pack, Sticker] | None, emojis: list[str]
) -> None:
    if not located:
        await message.answer(ui.STICKER_LOST)
        return
    pack, st = located
    try:
        await bot.set_sticker_emoji_list(sticker=st.file_id, emoji_list=emojis)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer(f"It answers to {''.join(emojis)} now")
    await show_sticker_menu(message, bot, pack, st.file_unique_id, edit=False)


@router.callback_query(ui.StickerEmojiCB.filter(F.emoji.func(is_single_emoji)))
async def on_sticker_emoji_button(
    cb: CallbackQuery, callback_data: ui.StickerEmojiCB, bot: Bot, state: FSMContext, db: Database
) -> None:
    await cb.answer(callback_data.emoji)
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=None)
    if ((await state.get_data()).get("sticker_edit") or {}).get("uid") == callback_data.uid:
        await state.set_state(None)  # this answers the open prompt, so stop waiting for typed emoji
    located = None
    pack = await db.get_pack_by_id(callback_data.pack_id, cb.from_user.id)
    if pack:
        try:
            found = find_sticker(await bot.get_sticker_set(pack.name), callback_data.uid)
        except TelegramBadRequest as exc:
            await cb.message.answer(explain(exc))
            return
        located = (pack, found[1]) if found else None
    await _apply_sticker_emoji(cb.message, bot, db, located, [callback_data.emoji])


@router.message(Flow.sticker_emoji, F.text)
async def on_sticker_emoji_text(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    emojis = parse_emojis(message.text)
    if not emojis:
        await message.answer(ui.NOT_EMOJI)
        return
    await state.set_state(None)
    try:
        located = await _sticker_from_state(bot, state, db, message.from_user.id)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await _apply_sticker_emoji(message, bot, db, located, emojis)


@router.message(Flow.sticker_keywords, F.text)
async def on_sticker_keywords(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    raw = message.text.strip()
    keywords = [] if raw == "-" else [k.strip() for k in raw.split(",") if k.strip()]
    if len(keywords) > 20 or sum(len(k) for k in keywords) > 64:
        await message.answer("Up to 20 keywords and 64 characters in total. Try a shorter list")
        return
    await state.set_state(None)
    try:
        located = await _sticker_from_state(bot, state, db, message.from_user.id)
        if not located:
            await message.answer(ui.STICKER_LOST)
            return
        pack, st = located
        await bot.set_sticker_keywords(sticker=st.file_id, keywords=keywords)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer(
        "Keywords cleared" if not keywords else f"Keywords: <i>{escape(', '.join(keywords))}</i>"
    )
    await show_sticker_menu(message, bot, pack, st.file_unique_id, edit=False)
