"""Sticker-set operations shared by the handlers."""

from __future__ import annotations

import asyncio
import contextlib
import random
import re
import string
from collections.abc import Awaitable, Callable
from html import escape

import emoji as emoji_lib
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, InputSticker, Message, Sticker, StickerSet

from .drafts import Draft
from .media import (
    ConversionError,
    EditOptions,
    looks_square,
    render_static,
    single_frame,
    sticker_as_png,
    visible_size,
)

MAX_STICKERS = 120  # per regular set
RETRY_DELAYS = (1.0, 3.0)  # seconds to wait before retrying after a dropped connection
COPY_EXT = {"static": "webp", "video": "webm", "animated": "tgs"}

ERRORS = {
    "STICKERS_TOO_MUCH": f"This pack is full. Telegram stops at {MAX_STICKERS}",
    "STICKERSET_INVALID": "I can't find this pack. It may have been deleted",
    "SHORT_NAME_OCCUPIED": "That link just got taken. Try once more",
    "Already occupied": "That link just got taken. Try once more",
    "STICKER_VIDEO_LONG": "The video is longer than 3 seconds",
    "STICKER_FILE_INVALID": "Telegram didn't accept the sticker file",
    "STICKER_EMOJI_INVALID": "Telegram doesn't accept that emoji. Try another",
    "STICKER_ID_INVALID": "Telegram no longer recognises this sticker. Send it again",
    "File is too big": "That file is over 20 MB, and bots can't download those",
    "PEER_ID_INVALID": "Telegram won't let me make packs for you yet. Press /start and try again",
    "STICKERSET_NOT_MODIFIED": "Nothing changed",
    "Not enough rights": "Only the pack's owner can do that",
}


def explain(exc: Exception) -> str:
    """Translate a Telegram error into a friendly, HTML-safe message."""
    text = str(exc)
    for key, human in ERRORS.items():
        if key.lower() in text.lower():
            return human
    if isinstance(exc, (TelegramNetworkError, TelegramServerError)):
        return "The connection to Telegram dropped"
    return f"Telegram said: {escape(text[:200])}"


def parse_emojis(text: str) -> list[str]:
    return [e["emoji"] for e in emoji_lib.emoji_list(text or "")][:20]


def is_single_emoji(text: str) -> bool:
    return parse_emojis(text) == [text]


def full_name(short: str, bot_username: str) -> str:
    return f"{short}_by_{bot_username}"


# links allow latin letters only, so cyrillic titles are transliterated instead of dropped
_CYRILLIC = str.maketrans("абвгдеёзийклмнопрстуфыэіґ", "abvgdeeziiklmnoprstufyeig", "ъь") | str.maketrans(
    {
        "ж": "zh",
        "х": "kh",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "shch",
        "ю": "yu",
        "я": "ya",
        "ї": "yi",
        "є": "ye",
    }
)


def slugify(title: str) -> str:
    """Turn a pack title into a link name: "My Cats!" -> "my_cats", "котокот" -> "kotokot".

    Returns "" when nothing usable is left (e.g. a title made only of emoji).
    """
    latin = title.lower().translate(_CYRILLIC)
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", latin)).strip("_")
    if slug and not slug[0].isalpha():
        slug = f"pack_{slug}"  # link names must start with a letter
    # 20 + "_" + 5 random chars leaves room for "_by_" and the longest bot username
    return slug[:20].rstrip("_")


def auto_short_name(title: str) -> str:
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=5))
    return f"{slugify(title) or 'pack'}_{tail}"


async def new_set_name(bot: Bot, title: str) -> str:
    """A free link for a new pack, made from its title: "tay" -> "tay_k3x9q_by_<bot>"."""
    username = (await bot.me()).username or ""
    name = full_name(auto_short_name(title), username)
    if not await name_is_free(bot, name):  # five random characters rarely collide, but they can
        name = full_name(auto_short_name(title), username)
    return name


async def name_is_free(bot: Bot, name: str) -> bool:
    try:
        await bot.get_sticker_set(name)
        return False
    except TelegramBadRequest:
        return True


StickerCall = Callable[[InputSticker], Awaitable[object]]


_visible: dict[str, tuple[int, int]] = {}  # file_unique_id -> visible size; a file never changes
MAX_REMEMBERED_SIZES = 50_000
PARALLEL_DOWNLOADS = 8


async def visible_sizes(bot: Bot, stickers: list[Sticker]) -> list[tuple[int, int]]:
    """What each sticker shows, without transparent margins. Still stickers are downloaded once.

    Video and animated stickers report their frame size.
    """
    gate = asyncio.Semaphore(PARALLEL_DOWNLOADS)

    async def one(st: Sticker) -> tuple[int, int]:
        if st.is_video or st.is_animated:
            return st.width, st.height
        if (known := _visible.get(st.file_unique_id)) is not None:
            return known
        async with gate:
            try:
                data = (await bot.download(st.file_id)).read()
                size = await asyncio.to_thread(visible_size, data)
            except (TelegramAPIError, ConversionError):
                return st.width, st.height  # not remembered, so the next look tries again
        if len(_visible) >= MAX_REMEMBERED_SIZES:
            _visible.clear()
        _visible[st.file_unique_id] = size
        return size

    return list(await asyncio.gather(*(one(st) for st in stickers)))


async def not_square(bot: Bot, stickers: list[Sticker]) -> list[bool]:
    """For each sticker: does it look non-square? Animated ones are vector and never count."""
    sizes = await visible_sizes(bot, stickers)
    return [not st.is_animated and not looks_square(*size) for st, size in zip(stickers, sizes, strict=True)]


def sticker_format(st: Sticker) -> str:
    return "video" if st.is_video else "animated" if st.is_animated else "static"


async def resilient(call: Callable[[], Awaitable[object]]) -> None:
    """Run a Telegram call, riding out flood control and brief network or server failures.

    Retrying is safe for adding stickers: Telegram ignores a sticker that is already in the set.
    """
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            await call()
            return
        except (TelegramRetryAfter, TelegramNetworkError, TelegramServerError) as exc:
            if attempt == len(RETRY_DELAYS):
                raise
            # flood control says how long to wait; a dropped connection waits a little longer each time
            wait = exc.retry_after if isinstance(exc, TelegramRetryAfter) else RETRY_DELAYS[attempt]
            await asyncio.sleep(wait)


async def add_existing(bot: Bot, file_id: str, fmt: str, emojis: list[str], call: StickerCall) -> None:
    """Run `call` with an existing sticker, re-uploading it if Telegram won't reuse its file_id."""
    try:
        await resilient(lambda: call(InputSticker(sticker=file_id, format=fmt, emoji_list=emojis)))
    except TelegramBadRequest:
        data = (await bot.download(file_id)).read()
        upload = BufferedInputFile(data, f"sticker.{COPY_EXT[fmt]}")
        await resilient(lambda: call(InputSticker(sticker=upload, format=fmt, emoji_list=emojis)))


async def with_copy_fallback(bot: Bot, draft: Draft, emojis: list[str], call: StickerCall) -> None:
    """Run `call` with the draft's sticker: a fresh render or a copy of an existing one."""
    if draft.copy_file_id:
        if draft.copy_format == "video":
            # a one-frame video sticker is really a picture: copy it as one
            data = (await bot.download(draft.copy_file_id)).read()
            try:
                still = await single_frame(data)
            except ConversionError:
                still = None  # unreadable here: let Telegram copy it as it is
            if still:
                webp = (await asyncio.to_thread(render_static, still, EditOptions(shape="original"))).data
                upload = BufferedInputFile(webp, "sticker.webp")
                await resilient(
                    lambda: call(InputSticker(sticker=upload, format="static", emoji_list=emojis))
                )
                return
        await add_existing(bot, draft.copy_file_id, draft.copy_format, emojis, call)
        return
    assert draft.result is not None
    upload = BufferedInputFile(draft.result.data, draft.filename)
    await call(InputSticker(sticker=upload, format=draft.sticker_format, emoji_list=emojis))


async def copy_pack(
    bot: Bot,
    user_id: int,
    source: StickerSet,
    name: str,
    title: str,
    progress: Callable[[int, int], Awaitable[None]],
    replacement: Callable[[Sticker], Awaitable[bytes | None]],
) -> tuple[int, int]:
    """Recreate `source` as a set owned by `user_id` and editable by this bot.

    `replacement` may return new file data for a sticker (e.g. a squared version);
    otherwise the sticker is copied as is. Returns how many stickers were copied and how
    many Telegram refused. Raises TelegramBadRequest if the set itself can't be created.
    """
    stickers = source.stickers[:MAX_STICKERS]

    async def add(st: Sticker, call: StickerCall) -> None:
        fmt = sticker_format(st)
        # the Sticker object exposes only the first emoji, so extra ones can't be carried over
        emojis = [st.emoji or "🙂"]
        data = await replacement(st)
        if data is None:
            await add_existing(bot, st.file_id, fmt, emojis, call)
            return
        upload = BufferedInputFile(data, f"sticker.{COPY_EXT[fmt]}")
        await resilient(lambda: call(InputSticker(sticker=upload, format=fmt, emoji_list=emojis)))

    first, *rest = stickers
    await add(
        first,
        lambda s: bot.create_new_sticker_set(
            user_id=user_id, name=name, title=title, stickers=[s], sticker_type="regular"
        ),
    )
    refused = 0
    try:
        for i, st in enumerate(rest, 2):
            try:
                await add(st, lambda s: bot.add_sticker_to_set(user_id=user_id, name=name, sticker=s))
            except TelegramBadRequest:
                refused += 1
            if i % 10 == 0:
                await progress(i, len(stickers))
    except BaseException:
        # all or nothing: a half-filled copy would be left in telegram, invisible to the bot
        with contextlib.suppress(TelegramAPIError):
            await bot.delete_sticker_set(name)
        raise
    return len(stickers) - refused, refused


async def send_sticker_file(bot: Bot, chat_id: int, file_id: str, fmt: str) -> None:
    """Send a sticker back as a file: PNG for a still one, WEBM or TGS for the others."""
    data = (await bot.download(file_id)).read()
    if fmt == "static":
        data, name = await asyncio.to_thread(sticker_as_png, data), "sticker.png"
    else:
        name = f"sticker.{COPY_EXT[fmt]}"
    await bot.send_document(chat_id, BufferedInputFile(data, name))


def find_sticker(sticker_set: StickerSet, uid: str) -> tuple[int, Sticker] | None:
    """Return the sticker's position and object, or None if it's no longer in the set."""
    for i, st in enumerate(sticker_set.stickers):
        if st.file_unique_id == uid:
            return i, st
    return None


def describe_formats(sticker_set: StickerSet) -> str:
    video = sum(1 for s in sticker_set.stickers if s.is_video)
    animated = sum(1 for s in sticker_set.stickers if s.is_animated)
    still = len(sticker_set.stickers) - video - animated
    parts = [f"{n} {label}" for n, label in ((still, "still"), (video, "video"), (animated, "animated")) if n]
    return f" ({', '.join(parts)})" if parts else ""


async def edit_or_send(message: Message, text: str, kb: InlineKeyboardMarkup, edit: bool) -> None:
    """Show a screen in place of `message` if asked, or as a new message when that one can't be edited."""
    if edit:
        try:
            await message.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return  # it already shows exactly this, e.g. the open tab tapped again
    await message.answer(text, reply_markup=kb)
