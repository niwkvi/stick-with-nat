"""Pack creation, pack management and single-sticker editing."""

from __future__ import annotations

import asyncio
import contextlib
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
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
from ..media import ConversionError, EditOptions, render_cover
from ..service import (
    copy_pack,
    describe_formats,
    explain,
    find_sticker,
    flood_safe,
    is_single_emoji,
    new_set_name,
    parse_emojis,
    sticker_format,
)
from ..states import Flow
from .studio import finalize, open_in_studio

router = Router(name="packs")
# packs being squared right now: a second run would fail on already replaced file_ids
_squaring: set[int] = set()
# users whose pack is being recreated: copying twice would create two packs
_copying: set[int] = set()


async def bot_username(bot: Bot) -> str:
    return (await bot.me()).username or ""


async def start_new_pack(message: Message, state: FSMContext, edit: bool = False) -> None:
    await state.update_data(pending_pack=None, new_from_draft=False)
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
    not_square = sum(1 for s in sticker_set.stickers if s.width != s.height and not s.is_animated)
    text = ui.pack_text(pack, len(sticker_set.stickers), describe_formats(sticker_set), not_square)
    kb = ui.pack_kb(pack, not_square)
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
            await state.set_state(None)
            await state.update_data(next_target={"mode": "add", "pack_id": pack.id})
            await cb.answer()
            await cb.message.answer(
                ui.SEND_MEDIA.format(title=escape(pack.title)), reply_markup=ui.back_kb("pack", pack.id)
            )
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
    todo = [
        (pos, s) for pos, s in enumerate(sticker_set.stickers) if s.width != s.height and not s.is_animated
    ]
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
            await flood_safe(
                lambda old=st.file_id, new=new: bot.replace_sticker_in_set(
                    user_id=user_id, name=pack.name, old_sticker=old, sticker=new
                )
            )
            replaced.append(pos)
        except (TelegramBadRequest, ConversionError):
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
            await flood_safe(lambda file_id=stickers[pos].file_id: bot.send_sticker(chat_id, file_id))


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
    not_square = sum(1 for s in stickers if s.width != s.height and not s.is_animated)
    if not not_square:
        await recreate_here(message, bot, db, drafts, user_id, source_name, name, title, shape=None)
        return
    await state.update_data(recreate={"source": source_name, "name": name, "title": title})
    await message.answer(
        ui.square_question_text(not_square, len(stickers)), reply_markup=ui.square_choice_kb()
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
    if not pending:
        await cb.answer("that choice has expired", show_alert=True)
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

        async def squared_version(st: Sticker) -> bytes | None:
            nonlocal squared
            if not shape or st.width == st.height or st.is_animated:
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
        except TelegramBadRequest as exc:
            await status.edit_text(explain(exc))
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
    await state.set_state(None)
    if not pack:
        await message.answer("i can't find that pack anymore")
        return
    try:
        cover = await asyncio.to_thread(render_cover, (await bot.download(file_id)).read())
        await bot.set_sticker_set_thumbnail(
            name=pack.name,
            user_id=message.from_user.id,
            format="static",
            thumbnail=BufferedInputFile(cover, "cover.webp"),
        )
    except ConversionError as exc:
        await message.answer(str(exc))
        return
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer("new cover is on")
    await render_pack(message, bot, db, pack, edit=False)


@router.message(Flow.cover)
async def on_cover_not_picture(message: Message, state: FSMContext, db: Database) -> None:
    pack = await db.get_pack_by_id((await state.get_data()).get("cover_pack_id") or 0, message.from_user.id)
    kb = ui.cover_kb(pack) if pack else ui.back_kb("packs")
    await message.answer("send a picture, please", reply_markup=kb)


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
    text = ui.sticker_text(pack, pos, len(sticker_set.stickers), st.emoji, st.width, st.height)
    kb = ui.sticker_kb(pack, uid, square=st.width == st.height, editable=not st.is_animated)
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
            await cb.message.answer(ui.ASK_EMOJI, reply_markup=ui.emoji_kb(st.emoji, "pack", pack.id))
        elif action == "keywords":
            await state.set_state(Flow.sticker_keywords)
            await state.update_data(sticker_edit={"pack_id": pack.id, "uid": callback_data.uid})
            await cb.answer()
            await cb.message.answer(ui.ASK_KEYWORDS, reply_markup=ui.back_kb("pack", pack.id))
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
    message: Message, bot: Bot, state: FSMContext, db: Database, user_id: int, emojis: list[str]
) -> None:
    await state.set_state(None)
    try:
        located = await _sticker_from_state(bot, state, db, user_id)
        if not located:
            await message.answer("i lost track of that sticker. send it to me again")
            return
        pack, st = located
        await bot.set_sticker_emoji_list(sticker=st.file_id, emoji_list=emojis)
    except TelegramBadRequest as exc:
        await message.answer(explain(exc))
        return
    await message.answer(f"it answers to {''.join(emojis)} now")
    await show_sticker_menu(message, bot, db, pack, st.file_unique_id, edit=False)


@router.callback_query(ui.EmojiCB.filter(F.emoji.func(is_single_emoji)), Flow.sticker_emoji)
async def on_sticker_emoji_button(
    cb: CallbackQuery, callback_data: ui.EmojiCB, bot: Bot, state: FSMContext, db: Database
) -> None:
    await cb.answer(callback_data.emoji)
    with contextlib.suppress(TelegramBadRequest):
        await cb.message.edit_reply_markup(reply_markup=None)
    await _apply_sticker_emoji(cb.message, bot, state, db, cb.from_user.id, [callback_data.emoji])


@router.message(Flow.sticker_emoji, F.text)
async def on_sticker_emoji_text(message: Message, bot: Bot, state: FSMContext, db: Database) -> None:
    emojis = parse_emojis(message.text)
    if not emojis:
        await message.answer(ui.NOT_EMOJI)
        return
    await _apply_sticker_emoji(message, bot, state, db, message.from_user.id, emojis)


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
