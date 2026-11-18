"""Sticker-set operations shared by the handlers."""

from __future__ import annotations

import asyncio
import random
import re
import string
from collections.abc import Awaitable, Callable
from html import escape

import emoji as emoji_lib
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InputSticker, Sticker, StickerSet

from .drafts import Draft

MAX_STICKERS = 120  # per regular set
COPY_EXT = {"static": "webp", "video": "webm", "animated": "tgs"}

ERRORS = {
    "STICKERS_TOO_MUCH": "this pack is full. telegram stops at 120",
    "STICKERSET_INVALID": "i can't find this pack. it may have been deleted",
    "SHORT_NAME_OCCUPIED": "that link just got taken. try once more",
    "already occupied": "that link just got taken. try once more",
    "STICKER_VIDEO_LONG": "the video is longer than 3 seconds",
    "STICKER_FILE_INVALID": "telegram didn't accept the sticker file",
    "STICKER_EMOJI_INVALID": "telegram doesn't accept that emoji. try another",
    "STICKER_ID_INVALID": "telegram no longer recognises this sticker. send it again",
    "file is too big": "that file is over 20 mb, and bots can't download those",
    "PEER_ID_INVALID": "telegram won't let me make packs for you yet. press /start and try again",
    "STICKERSET_NOT_MODIFIED": "nothing changed",
    "not enough rights": "only the pack's owner can do that",
}


def explain(exc: Exception) -> str:
    """Translate a Telegram error into a friendly, HTML-safe message."""
    text = str(exc)
    for key, human in ERRORS.items():
        if key.lower() in text.lower():
            return human
    return f"telegram said: {escape(text[:200])}"


def parse_emojis(text: str) -> list[str]:
    return [e["emoji"] for e in emoji_lib.emoji_list(text or "")][:20]


def is_single_emoji(text: str) -> bool:
    return parse_emojis(text) == [text]


def full_name(short: str, bot_username: str) -> str:
    return f"{short}_by_{bot_username}"


def slugify(title: str) -> str:
    """Turn a pack title into a link name: "My Cats!" -> "my_cats".

    Returns "" when the title has no latin letters or digits.
    """
    slug = re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", title.lower())).strip("_")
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


def sticker_format(st: Sticker) -> str:
    return "video" if st.is_video else "animated" if st.is_animated else "static"


async def flood_safe(call: Callable[[], Awaitable[object]]) -> None:
    """Run a Telegram call, waiting once if flood control asks to slow down."""
    try:
        await call()
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        await call()


async def add_existing(bot: Bot, file_id: str, fmt: str, emojis: list[str], call: StickerCall) -> None:
    """Run `call` with an existing sticker, re-uploading it if Telegram won't reuse its file_id."""
    try:
        await flood_safe(lambda: call(InputSticker(sticker=file_id, format=fmt, emoji_list=emojis)))
    except TelegramBadRequest:
        data = (await bot.download(file_id)).read()
        upload = BufferedInputFile(data, f"sticker.{COPY_EXT[fmt]}")
        await flood_safe(lambda: call(InputSticker(sticker=upload, format=fmt, emoji_list=emojis)))


async def with_copy_fallback(bot: Bot, draft: Draft, emojis: list[str], call: StickerCall) -> None:
    """Run `call` with the draft's sticker: a fresh render or a copy of an existing one."""
    if draft.copy_file_id:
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
        await flood_safe(lambda: call(InputSticker(sticker=upload, format=fmt, emoji_list=emojis)))

    first, *rest = stickers
    await add(
        first,
        lambda s: bot.create_new_sticker_set(
            user_id=user_id, name=name, title=title, stickers=[s], sticker_type="regular"
        ),
    )
    refused = 0
    for i, st in enumerate(rest, 2):
        try:
            await add(st, lambda s: bot.add_sticker_to_set(user_id=user_id, name=name, sticker=s))
        except TelegramBadRequest:
            refused += 1
        if i % 10 == 0:
            await progress(i, len(stickers))
    return len(stickers) - refused, refused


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
