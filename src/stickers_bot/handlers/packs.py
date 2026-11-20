"""Pack creation, pack management and single-sticker editing."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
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
)

from .. import ui
from ..db import Database, Pack
from ..drafts import DraftStore
from ..media import ConversionError, EditOptions, looks_square, render_cover, render_cover_video
from ..service import (
    copy_pack,
    describe_formats,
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
_recreate_requests = itertools.count(1)


async def bot_username(bot: Bot) -> str:
    return (await bot.me()).username or ""


async def start_new_pack(message: Message, state: FSMContext, drafts: DraftStore, edit: bool = False) -> None:
    # a new pack starts clean: a pending "replace" or "add", or a draft made for one, must not leak in
    await state.clear()
    drafts.drop(message.chat.id)  # private chats only, so the chat id is the user id
    await state.set_state(Flow.title)
    if edit:
        await message.edit_text(ui.ASK_TITLE, reply_markup=ui.back_kb())
    else:
        await message.answer(ui.ASK_TITLE, reply_markup=ui.back_kb())


@router.message(Flow.title, F.text)
async def on_title(message: Message, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore) -> None:
    """The title is the only thing asked: "tay" -> link "tay_k3x9q_by_<bot>"."""
    title = message.text.strip()
    if not 1 <= len(title) <= 64:
        await message.answer("a title needs 1 to 64 characters. try again")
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
    if edit:
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_text(text, reply_markup=kb)
            return
    await message.answer(text, reply_markup=kb)


async def render_pack(message: Message, bot: Bot, db: Database, pack: Pack, edit: bool) -> None:
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest:
        await db.delete_pack(pack.name)
        await message.answer(f"<b>{escape(pack.title)}</b> no longer exists, so i took it off your list")
        return
    if sticker_set.title != pack.title:
        await db.rename_pack(pack.name, sticker_set.title)
        pack.title = sticker_set.title
    odd = sum(await not_square(bot, sticker_set.stickers))
    text = ui.pack_text(pack, len(sticker_set.stickers), describe_formats(sticker_set), odd)
    kb = ui.pack_kb(pack, odd)
    if edit:
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_text(text, reply_markup=kb)
            return
    await message.answer(text, reply_markup=kb)


@router.callback_query(ui.PackCB.filter())
async def on_pack(
    cb: CallbackQuery, callback_data: ui.PackCB, bot: Bot, state: FSMContext, db: Database, drafts: DraftStore
) -> None:
    pack = await db.get_pack_by_id(callback_data.pack_id, cb.from_user.id)
    if not pack:
        await cb.answer("this pack isn't in your list anymore", show_alert=True)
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
            await cb.answer("done")
            with contextlib.suppress(TelegramBadRequest):
                await cb.message.edit_reply_markup(reply_markup=None)
            await render_pack(cb.message, bot, db, pack, edit=False)
        case "pshape":
            await cb.answer()
            text = (
                f"<b>shape for new stickers in {escape(pack.title)}</b>\n\nused when you add stickers to it"
            )
            await cb.message.edit_text(text, reply_markup=ui.shape_kb(pack))
        case "rename":
            await state.set_state(Flow.rename)
            await state.update_data(rename_pack_id=pack.id)
            await cb.answer()
            await cb.message.answer(
                f"send a new title for <b>{escape(pack.title)}</b>, up to 64 characters",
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
            await cb.answer("the first sticker is the cover again")
            await render_pack(cb.message, bot, db, pack, edit=True)
        case "edit":
            await cb.answer()
            await cb.message.answer(
                f"send me the sticker from <b>{escape(pack.title)}</b> you want to change",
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
                f"delete <b>{escape(pack.title)}</b> for everyone? there's no undo",
                reply_markup=ui.confirm_delete_pack_kb(pack),
            )
        case "square":
            await cb.answer()
            await cb.message.edit_text(
                f"make every sticker in <b>{escape(pack.title)}</b> square?\n\n"
                "<b>crop</b> fills the square, edges may go\n"
                "<b>pad</b> keeps everything and adds transparent margins\n\n"
                "each sticker stays in its place, with its emoji",
                reply_markup=ui.confirm_square_kb(pack),
            )
        case "square_crop" | "square_fit":
            if pack.id in _squaring:
                await cb.answer("already on it")
                return
            await cb.answer("working on it")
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
            await cb.answer("deleted")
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
            await panel.edit_text(f"squaring… {i} of {len(todo)}")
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
    summary = f"squared {len(replaced)} sticker{'s' if len(replaced) != 1 else ''}"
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
    stickers = source.stickers[:120]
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
        await cb.answer("this question is out of date", show_alert=True)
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


async def move_to_new_link(message: Message, bot: Bot, db: Database, user_id: int, pack: Pack) -> None:
    """Telegram can't rename a link: copy the pack to a link made from its title, then drop the old one."""
    if user_id in _copying:
        await message.answer("already copying a pack. give it a moment")
        return
    _copying.add(user_id)
    try:
        try:
            source = await bot.get_sticker_set(pack.name)
        except TelegramBadRequest as exc:
            await message.answer(explain(exc))
            return
        total = min(len(source.stickers), 120)
        status = await message.answer(f"moving… 1 of {total}")

        async def progress(done: int, total: int) -> None:
            with contextlib.suppress(TelegramBadRequest):
                await status.edit_text(f"moving… {done} of {total}")

        async def as_is(_: Sticker) -> None:
            return None

        new_name = await new_set_name(bot, pack.title)
        try:
            copied, refused = await copy_pack(bot, user_id, source, new_name, pack.title, progress, as_is)
        except TelegramAPIError as exc:
            await status.edit_text(f"{explain(exc)}. nothing was changed, try again")
            return
    finally:
        _copying.discard(user_id)

    if refused:
        # deleting now would lose those stickers: keep both and let the user decide
        await db.add_pack(new_name, user_id, pack.title)
        await status.edit_text(
            f"copied {copied} of {total}, telegram refused {refused}. "
            "the old pack stays, so nothing is lost. both are in my packs now"
        )
        return
    await db.move_pack(pack.id, new_name)
    old_name, pack.name = pack.name, new_name
    try:
        await bot.delete_sticker_set(old_name)
        await status.edit_text(f"moved to {pack.link.removeprefix('https://')}. the old link no longer works")
    except TelegramBadRequest as exc:
        await status.edit_text(
            f"moved to {pack.link.removeprefix('https://')}, but the old pack stays. {explain(exc)}"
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
    if user_id in _copying:
        await message.answer("already copying a pack. give it a moment")
        return
    _copying.add(user_id)
    try:
        try:
            source = await bot.get_sticker_set(source_name)
        except TelegramBadRequest as exc:
            await message.answer(explain(exc))
            return
        status = await message.answer(f"copying… 1 of {min(len(source.stickers), 120)}")

        async def progress(done: int, total: int) -> None:
            with contextlib.suppress(TelegramBadRequest):
                await status.edit_text(f"copying… {done} of {total}")

        squared = 0
        stickers = source.stickers[:120]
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

        try:
            copied, refused = await copy_pack(
                bot, user_id, source, name, title or source.title, progress, squared_version
            )
        except TelegramAPIError as exc:
            await status.edit_text(f"{explain(exc)}. nothing was changed, try again")
            return
        pack = await db.add_pack(name, user_id, title or source.title)
        await db.forget_outside_named(user_id, source_name)
    finally:
        _copying.discard(user_id)

    summary = f"<b>{escape(pack.title)}</b> is yours now · {copied} sticker{'s' if copied != 1 else ''}"
    if squared:
        summary += f", {squared} made square"
    if refused:
        summary += f", {refused} telegram wouldn't copy"
    if len(source.stickers) > 120:
        summary += "\nthe original has more than 120, so only the first 120 came over"
    summary += "\n\n<i>each sticker kept its first emoji. keywords don't travel between packs</i>"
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
        await message.answer("a still picture, please. animated covers aren't supported here")
        return
    file_id = message.photo[-1].file_id if message.photo else st.file_id if st else message.document.file_id
    if not pack:
        await state.set_state(None)
        await message.answer("i can't find that pack anymore")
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
    except ConversionError as exc:
        await message.answer(f"{exc}. try another picture", reply_markup=ui.cover_kb(pack))
        return
    except TelegramBadRequest as exc:
        await message.answer(f"{explain(exc)}. try another picture", reply_markup=ui.cover_kb(pack))
        return
    await state.set_state(None)
    await message.answer("new cover is on")
    await render_pack(message, bot, db, pack, edit=False)


@router.message(Flow.cover)
async def on_cover_not_picture(message: Message, state: FSMContext, db: Database) -> None:
    pack = await db.get_pack_by_id((await state.get_data()).get("cover_pack_id") or 0, message.from_user.id)
    kb = ui.cover_kb(pack) if pack else ui.back_kb("packs")
    await message.answer("send a picture, please", reply_markup=kb)


@router.callback_query(ui.ShapeCB.filter(F.shape.in_(ui.SHAPE_LABELS)))
async def on_pack_shape(cb: CallbackQuery, callback_data: ui.ShapeCB, bot: Bot, db: Database) -> None:
    pack = await db.get_pack_by_id(callback_data.pack_id, cb.from_user.id)
    if not pack:
        await cb.answer("this pack isn't in your list anymore", show_alert=True)
        return
    await db.set_shape(pack.id, callback_data.shape)
    pack.shape = callback_data.shape
    await cb.answer(f"new stickers: {ui.SHAPE_LABELS[pack.shape].lower()}")
    await render_pack(cb.message, bot, db, pack, edit=True)


@router.message(Flow.rename, F.text)
async def on_rename(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    title = message.text.strip()
    if not 1 <= len(title) <= 64:
        await message.answer("a title needs 1 to 64 characters. try again")
        return
    data = await state.get_data()
    pack = await db.get_pack_by_id(data.get("rename_pack_id") or 0, message.from_user.id)
    await state.set_state(None)
    if not pack:
        await message.answer("i can't find that pack anymore")
        return
    try:
        await bot.set_sticker_set_title(name=pack.name, title=title)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await db.rename_pack(pack.name, title)
    pack.title = title
    await message.answer("renamed")
    await render_pack(message, bot, db, pack, edit=False)


async def show_sticker_menu(
    message: Message, bot: Bot, db: Database, pack: Pack, uid: str, edit: bool
) -> None:
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    found = find_sticker(sticker_set, uid)
    if not found:
        await message.answer("this sticker isn't in the pack anymore")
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
    pack = await db.get_pack_by_id(callback_data.pack_id, cb.from_user.id)
    if not pack:
        await cb.answer("this pack isn't in your list anymore", show_alert=True)
        return
    try:
        sticker_set = await bot.get_sticker_set(pack.name)
    except TelegramBadRequest as exc:
        await cb.answer(explain(exc)[:200], show_alert=True)
        return
    found = find_sticker(sticker_set, callback_data.uid)
    if not found:
        await cb.answer("this sticker isn't in the pack anymore", show_alert=True)
        return
    pos, st = found
    last = len(sticker_set.stickers) - 1
    action = callback_data.action

    try:
        if action in ("first", "prev", "next", "last"):
            new = {"first": 0, "prev": max(0, pos - 1), "next": min(last, pos + 1), "last": last}[action]
            if new == pos:
                await cb.answer("it's already there")
                return
            await bot.set_sticker_position_in_set(sticker=st.file_id, position=new)
            await cb.answer(f"moved to {new + 1}")
            await show_sticker_menu(cb.message, bot, db, pack, callback_data.uid, edit=True)
        elif action == "studio":
            if st.is_animated:
                await cb.answer(
                    "animated stickers are vector, so they're always square already", show_alert=True
                )
                return
            await state.set_state(None)
            await cb.answer()
            target = {
                "mode": "replace",
                "pack_id": pack.id,
                "old": st.file_id,
                "emoji": st.emoji,
                "position": pos,
            }
            await open_in_studio(
                bot, cb.message.chat.id, cb.from_user.id, st.file_id, st.is_video, "crop", target, drafts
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
            await state.update_data(
                next_target={
                    "mode": "replace",
                    "pack_id": pack.id,
                    "old": st.file_id,
                    "emoji": st.emoji,
                    "position": pos,
                }
            )
            await cb.answer()
            await cb.message.answer(ui.SEND_REPLACEMENT, reply_markup=ui.back_kb("pack", pack.id))
        elif action == "delete":
            await cb.answer()
            await cb.message.edit_text(
                f"delete sticker {pos + 1} from <b>{escape(pack.title)}</b>?",
                reply_markup=ui.confirm_delete_sticker_kb(pack, callback_data.uid),
            )
        elif action == "delete_yes":
            await bot.delete_sticker_from_set(sticker=st.file_id)
            await cb.answer("deleted")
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
        await message.answer("i lost track of that sticker. send it to me again")
        return
    pack, st = located
    try:
        await bot.set_sticker_emoji_list(sticker=st.file_id, emoji_list=emojis)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer(f"it answers to {''.join(emojis)} now")
    await show_sticker_menu(message, bot, db, pack, st.file_unique_id, edit=False)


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
        await message.answer("up to 20 keywords and 64 characters in total. try a shorter list")
        return
    await state.set_state(None)
    try:
        located = await _sticker_from_state(bot, state, db, message.from_user.id)
        if not located:
            await message.answer("i lost track of that sticker. send it to me again")
            return
        pack, st = located
        await bot.set_sticker_keywords(sticker=st.file_id, keywords=keywords)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer(
        "keywords cleared" if not keywords else f"keywords: <i>{escape(', '.join(keywords))}</i>"
    )
    await show_sticker_menu(message, bot, db, pack, st.file_unique_id, edit=False)
