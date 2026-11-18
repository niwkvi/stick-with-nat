"""Texts, callback data and keyboards.

Copy rules: lowercase everywhere; no trailing period on short lines, paragraphs, captions
and notifications (periods may still separate sentences inside a paragraph); no punctuation
in buttons and headings; ♡ is the bot's mark; emoji only when functional; natural humour,
never forced. Long instructions, if any, keep normal punctuation.
"""

from __future__ import annotations

from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .db import OutsidePack, Pack
from .drafts import Draft
from .media import aspect_label

PAGE_SIZE = 8  # packs per page in /packs

QUICK_EMOJI = ["😀", "😂", "🥰", "😎", "😭", "😡", "👍", "❤️", "🔥", "✨", "🤔", "🙏"]

SHAPE_LABELS = {
    "crop": "square",
    "fit": "fit",
    "original": "original",
    "circle": "circle",
    "rounded": "rounded",
}


class MenuCB(CallbackData, prefix="m"):
    action: str  # home | new | packs | help | add_pack


class EditCB(CallbackData, prefix="e"):
    action: str  # shape | timing | done | cancel
    value: str = ""


class PacksCB(CallbackData, prefix="pl"):
    tab: str  # here | else
    page: int = 0


class PickCB(CallbackData, prefix="p"):
    pack_id: int  # 0 = new pack


class EmojiCB(CallbackData, prefix="em"):
    emoji: str


class PackCB(CallbackData, prefix="pk"):
    # open | add | rename | edit | cover | cover_reset | delete | delete_yes
    # | square | square_crop | square_fit
    action: str
    pack_id: int


class StickerCB(CallbackData, prefix="s"):
    # studio | emoji | keywords | first | prev | next | last | replace | delete | delete_yes
    action: str
    pack_id: int
    uid: str


class ForeignCB(CallbackData, prefix="f"):
    action: str  # copy | studio | save
    uid: str


class OutsideCB(CallbackData, prefix="o"):
    action: str  # open | recreate | keep | rename | forget
    oid: int


class SquareCB(CallbackData, prefix="q"):
    shape: str  # crop | fit | keep: what to do with non-square stickers while recreating a pack


class BackCB(CallbackData, prefix="b"):
    to: str  # menu | packs | studio | pack | outside
    ref: int = 0  # pack or outside pack id


def size_badge(w: int, h: int) -> str:
    if w == h:
        return f"<b>{w}×{h}</b> · square"
    return f"<b>{w}×{h}</b> · not square ({aspect_label(w, h)})"


WELCOME = (
    "♡ <b>stick with nat</b>\n\n"
    "send a photo, gif or video and turn it into a sticker\n\n"
    "make something worth sticking around for"
)

HELP = (
    "<b>how it works</b>\n\n"
    "<b>make a sticker</b>\n"
    "send a photo, gif or video. pick a look, tap <i>next</i>, then choose an emoji and a pack\n\n"
    "<b>edit a sticker</b>\n"
    "send it to me and pick what to change\n\n"
    "<b>packs from elsewhere</b>\n"
    "in <i>my packs</i>, tap <i>add existing pack</i> and send any sticker from it. "
    "then <i>recreate here</i> to edit it\n\n"
    "<b>limits</b>\n"
    "512 px · videos up to 3 s · 120 stickers per pack"
)

ASK_TITLE = "<b>new pack</b>\n\nwhat should it be called? up to 64 characters"
ASK_EMOJI = "which emoji should it answer to? tap one or send your own, up to 20"
ASK_PACK_STICKER = (
    "<b>add existing pack</b>\n\n"
    "send me any sticker from the pack you want to add\n\n"
    "<i>i can't see your packs on my own, telegram keeps that private</i>"
)
ASK_KEYWORDS = (
    "<b>keywords</b>\n\n"
    "they help people find the sticker in search. up to 20 words, separated by commas, "
    "64 characters in total. for example <i>cat, monday, no</i>\n"
    "send <code>-</code> to clear them"
)
ASK_COVER = "<b>cover</b>\n\nsend a picture for the pack cover. it doesn't have to be one of its stickers"


SEND_FIRST = "<b>{title}</b> is almost real\n\nsend the first photo, gif or video"
SEND_MEDIA = "send a photo, gif or video for <b>{title}</b>"
SEND_REPLACEMENT = "send the replacement. it will take this sticker's place, emoji included"
CANCELLED = "never mind, then. send something whenever"
PROCESSING = "<i>working on it…</i>"
EXPIRED = "this draft has expired. send the media again"
NOT_EMOJI = "that doesn't look like an emoji. send one, or a few"
FALLBACK = "send me a photo, gif or video to make a sticker, or a sticker to edit or copy it"


def editor_text(draft: Draft) -> str:
    header = "<b>studio</b>" if draft.is_replacement else f"<b>studio</b> · step 1 of {draft.steps}"
    lines = [header, ""]
    r, o = draft.result, draft.opts
    if r:
        meta = f"{size_badge(r.width, r.height)} · {r.kb} kb"
        if draft.is_video and r.duration:
            meta += f" · {r.duration:.1f} s"
            if r.too_long:
                meta += ", sped up" if o.speed_up and r.can_speed_up else ", first 3 s"
        lines.append(meta)
        sw, sh = r.source_size
        if sw != sh:  # worth knowing only when the original wasn't square
            lines.append(f"from {sw}×{sh} ({aspect_label(sw, sh)})")
    if draft.is_replacement:
        lines += ["", "<i>this will replace the selected sticker</i>"]
    return "\n".join(lines)


def emoji_step_text(draft: Draft) -> str:
    return (
        f"<b>step {draft.emoji_step} of {draft.steps} · emoji</b>\n\n"
        "which emoji should it answer to? tap one or send your own, up to 20"
    )


def pack_step_text(draft: Draft) -> str:
    return f"<b>step {draft.steps} of {draft.steps} · pack</b>\n\nwhere should it go?"


def pack_text(pack: Pack, count: int, kinds: str, not_square: int) -> str:
    shape = "all square" if not not_square else f"{count - not_square} square, {not_square} not"
    return (
        f"<b>{escape(pack.title)}</b>\n\n"
        f'<a href="{pack.link}">{pack.link.removeprefix("https://")}</a>\n'
        f"{count} of 120 stickers{kinds}\n"
        f"{shape}\n\n"
        "<i>send me any sticker from it to edit that one</i>"
    )


def packs_text(tab: str, made_here: int, elsewhere: int) -> str:
    if not made_here and not elsewhere:
        return "<b>no packs yet</b>\n\nstart a new one, or add a pack you already have"
    if tab == "else":
        return "<b>your packs</b>\n\n<i>made outside this bot. open one to recreate it here</i>"
    if not made_here:
        return "<b>your packs</b>\n\nnothing made here yet"
    return "<b>your packs</b>\n\n<i>made a pack somewhere else? tap add existing pack</i>"


def outside_text(pack: OutsidePack, count: int, kinds: str, not_square: int) -> str:
    shape = "all square" if not not_square else f"{count - not_square} square, {not_square} not"
    return (
        f"<b>{escape(pack.title)}</b> · elsewhere\n\n"
        f'<a href="{pack.link}">{pack.link.removeprefix("https://")}</a>\n'
        f"{count} stickers{kinds}\n"
        f"{shape}\n\n"
        "<i>made outside this bot, so i can only look. recreate it here to edit it"
        + (" or make it square" if not_square else "")
        + "</i>"
    )


def recreate_text(pack: OutsidePack) -> str:
    return (
        f"<b>recreate {escape(pack.title)}</b>\n\n"
        "every sticker comes over as it is. the original stays untouched\n\n"
        "keep the name or pick a new one?"
    )


def square_question_text(not_square: int, total: int) -> str:
    return f"<b>{not_square} of {total} aren't square</b>\n\nmake them square while copying?"


def sticker_text(pack: Pack, position: int, count: int, emoji: str | None, w: int, h: int) -> str:
    return (
        f"<b>sticker {position + 1} of {count}</b> in <b>{escape(pack.title)}</b>\n"
        f"{size_badge(w, h)}\n"
        f"emoji: {emoji or '—'}"
    )


def home_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="new pack", callback_data=MenuCB(action="new"))
    b.button(text="my packs", callback_data=MenuCB(action="packs"))
    b.button(text="how it works", callback_data=MenuCB(action="help"))
    b.adjust(2, 1)
    return b.as_markup()


def back_kb(to: str = "menu", ref: int = 0) -> InlineKeyboardMarkup:
    """A single "back" button for prompts that wait for text, so no step is a dead end."""
    return InlineKeyboardMarkup(inline_keyboard=[[back_button(to, ref)]])


def back_button(to: str = "menu", ref: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="back", callback_data=BackCB(to=to, ref=ref).pack())


def square_choice_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="crop to fill", callback_data=SquareCB(shape="crop"))
    b.button(text="pad and keep everything", callback_data=SquareCB(shape="fit"))
    b.button(text="keep as they are", callback_data=SquareCB(shape="keep"))
    b.adjust(1)
    b.row(back_button("packs"))
    return b.as_markup()


def back_home_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="menu", callback_data=MenuCB(action="home"))
    return b.as_markup()


def editor_kb(draft: Draft) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    o = draft.opts

    def button(label: str, on: bool, action: str, value: str = "") -> InlineKeyboardButton:
        text = f"✓ {label}" if on else label
        return InlineKeyboardButton(text=text, callback_data=EditCB(action=action, value=value).pack())

    source_square = bool(draft.result) and draft.result.source_size[0] == draft.result.source_size[1]
    if source_square:
        # fit and original look exactly like square here, so they would only be noise
        active = "crop" if o.shape in ("fit", "original") else o.shape
        b.row(*[button(SHAPE_LABELS[s], active == s, "shape", s) for s in ("crop", "circle", "rounded")])
    else:
        shapes = [button(label, o.shape == s, "shape", s) for s, label in SHAPE_LABELS.items()]
        b.row(*shapes[:3])
        b.row(*shapes[3:])
    if draft.is_video and draft.result and draft.result.can_speed_up:
        b.row(
            button("first 3 s", not o.speed_up, "timing", "trim"),
            button("speed up", o.speed_up, "timing", "speed"),
        )
    b.row(
        InlineKeyboardButton(text="cancel", callback_data=EditCB(action="cancel").pack()),
        InlineKeyboardButton(
            text="replace sticker" if draft.is_replacement else "next",
            callback_data=EditCB(action="done").pack(),
        ),
    )
    return b.as_markup()


def cover_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="use the first sticker", callback_data=PackCB(action="cover_reset", pack_id=pack.id))
    b.row(back_button("pack", pack.id))
    return b.as_markup()


def pick_pack_kb(packs: list[Pack]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="a new pack", callback_data=PickCB(pack_id=0))
    for p in packs[:40]:
        b.button(text=p.title, callback_data=PickCB(pack_id=p.id))
    b.adjust(1)
    b.row(back_button("studio"))
    return b.as_markup()


def emoji_kb(preferred: str | None = None, back_to: str = "studio", ref: int = 0) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    picks = ([preferred] if preferred else []) + [e for e in QUICK_EMOJI if e != preferred]
    for e in picks[:12]:
        b.button(text=e, callback_data=EmojiCB(emoji=e))
    b.adjust(6)
    b.row(back_button(back_to, ref))
    return b.as_markup()


def packs_kb(
    tab: str, page: int, items: list[Pack] | list[OutsidePack], made_here: int, elsewhere: int
) -> InlineKeyboardMarkup:
    """One tab, one page: the message keeps its size however many packs there are."""
    b = InlineKeyboardBuilder()
    if elsewhere:  # tabs only matter once there is something elsewhere
        b.row(
            InlineKeyboardButton(
                text=("✓ " if tab == "here" else "") + f"made here · {made_here}",
                callback_data=PacksCB(tab="here").pack(),
            ),
            InlineKeyboardButton(
                text=("✓ " if tab == "else" else "") + f"elsewhere · {elsewhere}",
                callback_data=PacksCB(tab="else").pack(),
            ),
        )
    pages = max(1, -(-len(items) // PAGE_SIZE))
    page = page % pages
    for item in items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        if isinstance(item, Pack):
            cb = PackCB(action="open", pack_id=item.id).pack()
        else:
            cb = OutsideCB(action="open", oid=item.id).pack()
        b.row(InlineKeyboardButton(text=item.title, callback_data=cb))
    if pages > 1:
        # arrows wrap around, so neither end is a dead button
        b.row(
            InlineKeyboardButton(text="‹", callback_data=PacksCB(tab=tab, page=(page - 1) % pages).pack()),
            InlineKeyboardButton(
                text=f"{page + 1} of {pages}", callback_data=PacksCB(tab=tab, page=page).pack()
            ),
            InlineKeyboardButton(text="›", callback_data=PacksCB(tab=tab, page=(page + 1) % pages).pack()),
        )
    b.row(
        InlineKeyboardButton(text="new pack", callback_data=MenuCB(action="new").pack()),
        InlineKeyboardButton(text="add existing pack", callback_data=MenuCB(action="add_pack").pack()),
    )
    b.row(InlineKeyboardButton(text="menu", callback_data=MenuCB(action="home").pack()))
    return b.as_markup()


def outside_kb(pack: OutsidePack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(
            text="recreate here", callback_data=OutsideCB(action="recreate", oid=pack.id).pack()
        )
    )
    b.row(
        InlineKeyboardButton(text="open in telegram", url=pack.link),
        InlineKeyboardButton(text="forget", callback_data=OutsideCB(action="forget", oid=pack.id).pack()),
    )
    b.row(InlineKeyboardButton(text="my packs", callback_data=MenuCB(action="packs").pack()))
    return b.as_markup()


def recreate_kb(pack: OutsidePack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="keep the name", callback_data=OutsideCB(action="keep", oid=pack.id))
    b.button(text="new name", callback_data=OutsideCB(action="rename", oid=pack.id))
    b.button(text="cancel", callback_data=OutsideCB(action="open", oid=pack.id))
    b.adjust(2, 1)
    return b.as_markup()


def pack_kb(pack: Pack, not_square: int = 0) -> InlineKeyboardMarkup:
    def cb(action: str) -> str:
        return PackCB(action=action, pack_id=pack.id).pack()

    b = InlineKeyboardBuilder()
    if not_square:
        b.row(InlineKeyboardButton(text=f"make all square · {not_square}", callback_data=cb("square")))
    b.row(
        InlineKeyboardButton(text="add sticker", callback_data=cb("add")),
        InlineKeyboardButton(text="rename", callback_data=cb("rename")),
    )
    b.row(
        InlineKeyboardButton(text="edit stickers", callback_data=cb("edit")),
        InlineKeyboardButton(text="cover", callback_data=cb("cover")),
    )
    b.row(InlineKeyboardButton(text="delete pack", callback_data=cb("delete")))
    b.row(
        InlineKeyboardButton(text="open in telegram", url=pack.link),
        InlineKeyboardButton(text="my packs", callback_data=MenuCB(action="packs").pack()),
    )
    return b.as_markup()


def confirm_square_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="crop to fill", callback_data=PackCB(action="square_crop", pack_id=pack.id))
    b.button(text="pad and keep everything", callback_data=PackCB(action="square_fit", pack_id=pack.id))
    b.button(text="cancel", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(1)
    return b.as_markup()


def confirm_delete_pack_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="delete it", callback_data=PackCB(action="delete_yes", pack_id=pack.id))
    b.button(text="keep it", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(1)
    return b.as_markup()


def added_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="add another", callback_data=PackCB(action="add", pack_id=pack.id))
    b.button(text="manage pack", callback_data=PackCB(action="open", pack_id=pack.id))
    b.button(text="open in telegram", url=pack.link)
    b.adjust(2, 1)
    return b.as_markup()


def sticker_kb(pack: Pack, uid: str, square: bool, editable: bool) -> InlineKeyboardMarkup:
    def cb(action: str) -> str:
        return StickerCB(action=action, pack_id=pack.id, uid=uid).pack()

    moves = zip("«‹›»", ("first", "prev", "next", "last"), strict=True)
    b = InlineKeyboardBuilder()
    b.row(*[InlineKeyboardButton(text=t, callback_data=cb(a)) for t, a in moves])
    b.row(
        InlineKeyboardButton(text="emoji", callback_data=cb("emoji")),
        InlineKeyboardButton(text="keywords", callback_data=cb("keywords")),
    )
    if editable:
        label = "edit in studio" if square else "make square"
        b.row(InlineKeyboardButton(text=label, callback_data=cb("studio")))
    b.row(
        InlineKeyboardButton(text="replace", callback_data=cb("replace")),
        InlineKeyboardButton(text="delete", callback_data=cb("delete")),
    )
    back = PackCB(action="open", pack_id=pack.id).pack()
    b.row(InlineKeyboardButton(text="back to pack", callback_data=back))
    return b.as_markup()


def confirm_delete_sticker_kb(pack: Pack, uid: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="delete", callback_data=StickerCB(action="delete_yes", pack_id=pack.id, uid=uid))
    b.button(text="cancel", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(2)
    return b.as_markup()


def foreign_kb(uid: str, square: bool, editable: bool, has_pack: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="copy as is", callback_data=ForeignCB(action="copy", uid=uid))
    if editable:
        label = "edit and copy" if square else "make square and copy"
        b.button(text=label, callback_data=ForeignCB(action="studio", uid=uid))
    if has_pack:
        b.button(text="add the whole pack", callback_data=ForeignCB(action="save", uid=uid))
    b.adjust(1)
    return b.as_markup()
