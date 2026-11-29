"""Texts, callback data and keyboards.

Copy rules: every message, heading, button and sentence starts with a capital letter, and names
keep theirs (Telegram, GIF, I); button names quoted in a text are written as on the button; no
trailing period on short lines, paragraphs, captions and notifications (periods may still separate
sentences inside a paragraph); no punctuation in buttons and headings; every button starts with an
emoji icon, and a selected option shows ✅ instead of its icon; ♡ is the bot's mark; in prose, emoji
only when functional; natural humour, never forced. Long instructions, if any, keep normal punctuation.
"""

from __future__ import annotations

from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .db import OutsidePack, Pack
from .drafts import Draft
from .media import aspect_label, looks_square
from .service import MAX_STICKERS

PAGE_SIZE = 8  # packs per page in /packs

QUICK_EMOJI = ["😀", "😂", "🥰", "😎", "😭", "😡", "👍", "❤️", "🔥", "✨", "🤔", "🙏"]

# button icons help the eye find a button; a selected option shows ✅ instead of its icon
SHAPE_ICONS = {"crop": "⬛", "fit": "🔲", "original": "🖼", "circle": "⚪", "rounded": "🟦"}
SHAPE_LABELS = {
    "crop": "Square",
    "fit": "Fit",
    "original": "Original",
    "circle": "Circle",
    "rounded": "Rounded",
}


class MenuCB(CallbackData, prefix="m"):
    action: str  # home | new | packs | browse | help | add_pack


class EditCB(CallbackData, prefix="e"):
    action: str  # shape | timing | look | done | cancel
    draft: int  # every studio button belongs to one draft; a newer draft must not be touched
    value: str = ""


class PacksCB(CallbackData, prefix="pl"):
    tab: str  # here | else
    page: int = 0


class PickCB(CallbackData, prefix="p"):
    pack_id: int  # 0 = new pack
    draft: int


class PickPageCB(CallbackData, prefix="pp"):
    page: int
    draft: int


class EmojiCB(CallbackData, prefix="em"):
    emoji: str
    draft: int


class StickerEmojiCB(CallbackData, prefix="se"):
    """An emoji for one published sticker: the button names the sticker it was shown for."""

    emoji: str
    pack_id: int
    uid: str


class PackCB(CallbackData, prefix="pk"):
    # open | add | done_adding | pshape | rename | edit | cover | cover_reset | delete | delete_yes
    # | square | square_crop | square_fit | relink | relink_yes
    action: str
    pack_id: int


class StickerCB(CallbackData, prefix="s"):
    # studio | emoji | keywords | first | prev | next | last | replace | download | delete | delete_yes
    action: str
    pack_id: int
    uid: str


class ForeignCB(CallbackData, prefix="f"):
    action: str  # copy | studio | save | download
    uid: str


class OutsideCB(CallbackData, prefix="o"):
    action: str  # open | recreate | keep | rename | forget
    oid: int


class SquareCB(CallbackData, prefix="q"):
    shape: str  # crop | fit | keep: what to do with non-square stickers while recreating a pack
    request: int  # which recreate question this answers


class ShapeCB(CallbackData, prefix="sh"):
    pack_id: int
    shape: str  # the shape stickers get in adding mode


class HeldCB(CallbackData, prefix="h"):
    draft: int  # drop this sticker, which still waits for a pack, and go on with the held media


class BackCB(CallbackData, prefix="b"):
    to: str  # menu | packs | studio | pack | outside
    ref: int = 0  # pack or outside pack id


def size_badge(w: int, h: int) -> str:
    if looks_square(w, h):
        return f"<b>{w}×{h}</b> · square"
    return f"<b>{w}×{h}</b> · not square ({aspect_label(w, h)})"


WELCOME = (
    "♡ <b>Stick with Nat</b>\n\n"
    "Send a photo, GIF or video and turn it into a sticker\n\n"
    "Make something worth sticking around for"
)

HELP = (
    "<b>How it works</b>\n\n"
    "<b>Make a sticker</b>\n"
    "Send a photo, GIF or video. Pick a look, tap <i>Next</i>, then choose an emoji and a pack\n\n"
    "<b>Edit a sticker</b>\n"
    "Send it to me and pick what to change\n\n"
    "<b>Packs from elsewhere</b>\n"
    "In <i>My packs</i>, tap <i>Add existing pack</i> and send any sticker from it. "
    "Then <i>Recreate here</i> to edit it\n\n"
    "<b>Limits</b>\n"
    f"512 px · videos up to 3 s · {MAX_STICKERS} stickers per pack"
)

ASK_TITLE = "<b>New pack</b>\n\nWhat should it be called? Everyone will see it. Up to 64 characters"
ASK_EMOJI = "Which emoji should it answer to? Tap one or send your own, up to 20"
ASK_PACK_STICKER = (
    "<b>Add existing pack</b>\n\n"
    "Send me any sticker from the pack you want to add\n\n"
    "<i>I can't see your packs on my own, Telegram keeps that private</i>"
)
ASK_KEYWORDS = (
    "<b>Keywords</b>\n\n"
    "They help people find the sticker in search. Up to 20 words, separated by commas, "
    "64 characters in total. For example <i>cat, monday, no</i>\n"
    "Send <code>-</code> to clear them"
)
ASK_COVER = "<b>Cover</b>\n\nSend a picture for the pack cover. It doesn't have to be one of its stickers"


SEND_FIRST = "<b>{title}</b> is almost real\n\nSend the first photo, GIF or video"
SEND_REPLACEMENT = "Send the replacement. It will take this sticker's place, emoji included"
CANCELLED = "Never mind, then. Send something whenever"
PROCESSING = "<i>Working on it…</i>"
EXPIRED = "This draft has expired. Send the media again"
LOOK_HINT = "Tap Next to keep going, or Cancel"
LOOK_HINT_REPLACE = "Tap Replace sticker to keep going, or Cancel"
EARLIER_STICKER = "This was for an earlier sticker. Use the buttons under the latest one"
NOT_EMOJI = "That doesn't look like an emoji. Send one, or a few"
FALLBACK = "Send me a photo, GIF or video to make a sticker, or a sticker to edit or copy it"
PACK_GONE = "This pack isn't in your list anymore"
PACK_GONE_PICK = PACK_GONE + ". Pick another one for the sticker"
STICKER_GONE = "This sticker isn't in the pack anymore"
STICKER_LOST = "I lost track of that sticker. Send it to me again"
TITLE_LIMIT = "A title needs 1 to 64 characters. Try again"
STILL_WORKING = "Still working on it"
CROP = "✂️ Crop to fill"
PAD = "🔲 Pad and keep everything"


def gone_text(title: str) -> str:
    return f"<b>{escape(title)}</b> no longer exists, so I took it off your list"


def editor_text(draft: Draft) -> str:
    plain = draft.is_replacement or draft.adding_title
    header = "<b>Look</b>" if plain else f"<b>Look</b> · step 1 of {draft.steps}"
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
            lines.append(f"From {sw}×{sh} ({aspect_label(sw, sh)})")
    if draft.is_replacement:
        lines += ["", "<i>This will replace the selected sticker</i>"]
    return "\n".join(lines)


def emoji_step_text(draft: Draft) -> str:
    if draft.adding_title:
        return f"<b>Adding to {escape(draft.adding_title)}</b>\n\n{ASK_EMOJI}"
    return f"<b>Step {draft.emoji_step} of {draft.steps} · emoji</b>\n\n{ASK_EMOJI}"


def held_text(count: int) -> str:
    later = "this one" if count == 1 else f"these {count}"
    return (
        "<b>The previous sticker still needs a pack</b>\n\n"
        f"Pick one for it, and I'll open {later} right after"
    )


def pack_step_text(draft: Draft) -> str:
    return f"<b>Step {draft.steps} of {draft.steps} · pack</b>\n\nWhere should it go?"


def square_summary(count: int, not_square: int) -> str:
    return "All square" if not not_square else f"{count - not_square} square, {not_square} not"


def pack_text(pack: Pack, count: int, kinds: str, not_square: int) -> str:
    return (
        f"<b>{escape(pack.title)}</b>\n\n"
        f'<a href="{pack.link}">{pack.link.removeprefix("https://")}</a>\n'
        f"{count} of {MAX_STICKERS} stickers{kinds}\n"
        f"{square_summary(count, not_square)}\n"
        f"New stickers: {SHAPE_LABELS[pack.shape].lower()}\n\n"
        "<i>Send me any sticker from it to edit that one</i>"
    )


def packs_text(tab: str, made_here: int, elsewhere: int) -> str:
    if not made_here and not elsewhere:
        return "<b>No packs yet</b>\n\nStart a new one, or add a pack you already have"
    if tab == "else":
        return "<b>Your packs</b>\n\n<i>Made outside this bot. Open one to recreate it here</i>"
    if not made_here:
        return "<b>Your packs</b>\n\nNothing made here yet"
    return "<b>Your packs</b>\n\n<i>Made a pack somewhere else? Tap Add existing pack</i>"


def outside_text(pack: OutsidePack, count: int, kinds: str, not_square: int) -> str:
    return (
        f"<b>{escape(pack.title)}</b> · elsewhere\n\n"
        f'<a href="{pack.link}">{pack.link.removeprefix("https://")}</a>\n'
        f"{count} stickers{kinds}\n"
        f"{square_summary(count, not_square)}\n\n"
        "<i>Made outside this bot, so I can only look. Recreate it here to edit it"
        + (" or make it square" if not_square else "")
        + "</i>"
    )


def recreate_text(pack: OutsidePack) -> str:
    return (
        f"<b>Recreate {escape(pack.title)}</b>\n\n"
        "Every sticker comes over as it is. The original stays untouched\n\n"
        "Keep the name or pick a new one?"
    )


def relink_text(pack: Pack, word: str, bot: str) -> str:
    return (
        f"<b>New link for {escape(pack.title)}</b>\n\n"
        f"Telegram can't change a link, so the stickers move to a new pack at "
        f"t.me/addstickers/<b>{word}</b>_xxxxx_by_{bot}, and the old one is deleted. "
        "Anyone who added the old link will need the new one\n\n"
        "<i>Each sticker keeps its first emoji. Keywords and a custom cover don't move</i>"
    )


def adding_text(pack: Pack) -> str:
    return (
        f"<b>Adding to {escape(pack.title)}</b>\n\n"
        f"Send photos, GIFs or videos one after another. Each goes in as "
        f"{SHAPE_LABELS[pack.shape].lower()}, and you pick an emoji for each"
    )


def square_question_text(not_square: int, total: int) -> str:
    return f"<b>{not_square} of {total} aren't square</b>\n\nMake them square while copying?"


def sticker_text(pack: Pack, position: int, count: int, emoji: str | None, w: int, h: int) -> str:
    return (
        f"<b>Sticker {position + 1} of {count}</b> in <b>{escape(pack.title)}</b>\n"
        f"{size_badge(w, h)}\n"
        f"Emoji: {emoji or '—'}"
    )


def home_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="➕ New pack", callback_data=MenuCB(action="new"))
    b.button(text="📦 My packs", callback_data=MenuCB(action="packs"))
    b.button(text="📖 How it works", callback_data=MenuCB(action="help"))
    b.adjust(2, 1)
    return b.as_markup()


def back_kb(to: str = "menu", ref: int = 0) -> InlineKeyboardMarkup:
    """A single "back" button for prompts that wait for text, so no step is a dead end."""
    return InlineKeyboardMarkup(inline_keyboard=[[back_button(to, ref)]])


def back_button(to: str = "menu", ref: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text="⬅️ Back", callback_data=BackCB(to=to, ref=ref).pack())


def square_choice_kb(request: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=CROP, callback_data=SquareCB(shape="crop", request=request))
    b.button(text=PAD, callback_data=SquareCB(shape="fit", request=request))
    b.button(text="👌 Keep as they are", callback_data=SquareCB(shape="keep", request=request))
    b.adjust(1)
    b.row(back_button("packs"))
    return b.as_markup()


def my_packs_kb() -> InlineKeyboardMarkup:
    """A way on after a message that ends a flow."""
    button = InlineKeyboardButton(text="📦 My packs", callback_data=MenuCB(action="packs").pack())
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def back_home_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🏠 Menu", callback_data=MenuCB(action="home"))
    return b.as_markup()


def editor_kb(draft: Draft) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    o = draft.opts

    def button(icon: str, label: str, on: bool, action: str, value: str = "") -> InlineKeyboardButton:
        text = f"{'✅' if on else icon} {label}"
        cb = EditCB(action=action, draft=draft.id, value=value)
        return InlineKeyboardButton(text=text, callback_data=cb.pack())

    source_square = bool(draft.result) and draft.result.source_size[0] == draft.result.source_size[1]
    if source_square:
        # fit and original look exactly like square here, so they would only be noise
        active = "crop" if o.shape in ("fit", "original") else o.shape
        b.row(
            *[
                button(SHAPE_ICONS[s], SHAPE_LABELS[s], active == s, "shape", s)
                for s in ("crop", "circle", "rounded")
            ]
        )
    else:
        shapes = [
            button(SHAPE_ICONS[s], label, o.shape == s, "shape", s) for s, label in SHAPE_LABELS.items()
        ]
        b.row(*shapes[:3])
        b.row(*shapes[3:])
    if draft.is_video and draft.result and draft.result.can_speed_up:
        b.row(
            button("⏱", "First 3 s", not o.speed_up, "timing", "trim"),
            button("⏩", "Speed up", o.speed_up, "timing", "speed"),
        )
    b.row(
        InlineKeyboardButton(text="✖️ Cancel", callback_data=EditCB(action="cancel", draft=draft.id).pack()),
        InlineKeyboardButton(
            text="🔄 Replace sticker" if draft.is_replacement else "➡️ Next",
            callback_data=EditCB(action="done", draft=draft.id).pack(),
        ),
    )
    return b.as_markup()


def cover_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="↩️ Use the first sticker", callback_data=PackCB(action="cover_reset", pack_id=pack.id))
    b.row(back_button("pack", pack.id))
    return b.as_markup()


def pick_pack_kb(packs: list[Pack], draft_id: int, page: int = 0, held: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="➕ A new pack", callback_data=PickCB(pack_id=0, draft=draft_id).pack()))
    pages = max(1, -(-len(packs) // PAGE_SIZE))
    page = page % pages
    for p in packs[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        b.row(
            InlineKeyboardButton(
                text=f"📦 {p.title}", callback_data=PickCB(pack_id=p.id, draft=draft_id).pack()
            )
        )
    if pages > 1:
        b.row(
            InlineKeyboardButton(
                text="‹", callback_data=PickPageCB(page=(page - 1) % pages, draft=draft_id).pack()
            ),
            InlineKeyboardButton(
                text=f"{page + 1} of {pages}", callback_data=PickPageCB(page=page, draft=draft_id).pack()
            ),
            InlineKeyboardButton(
                text="›", callback_data=PickPageCB(page=(page + 1) % pages, draft=draft_id).pack()
            ),
        )
    if held:  # new media waits behind this sticker
        b.row(InlineKeyboardButton(text="🗑 Drop it and go on", callback_data=HeldCB(draft=draft_id).pack()))
    b.row(back_button("studio"))
    return b.as_markup()


def _quick_emoji(preferred: str | None) -> list[str]:
    return (([preferred] if preferred else []) + [e for e in QUICK_EMOJI if e != preferred])[:12]


def emoji_kb(draft_id: int, preferred: str | None = None, adding: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for e in _quick_emoji(preferred):
        b.button(text=e, callback_data=EmojiCB(emoji=e, draft=draft_id))
    b.adjust(6)
    if adding:  # no look step happened, so offer it here, and a way to drop this one
        b.row(
            InlineKeyboardButton(
                text="🎨 Change look", callback_data=EditCB(action="look", draft=draft_id).pack()
            ),
            InlineKeyboardButton(text="⏭ Skip", callback_data=EditCB(action="cancel", draft=draft_id).pack()),
        )
    else:
        b.row(back_button("studio"))
    return b.as_markup()


def sticker_emoji_kb(pack: Pack, uid: str, preferred: str | None) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for e in _quick_emoji(preferred):
        b.button(text=e, callback_data=StickerEmojiCB(emoji=e, pack_id=pack.id, uid=uid))
    b.adjust(6)
    b.row(back_button("pack", pack.id))
    return b.as_markup()


def packs_kb(
    tab: str, page: int, items: list[Pack] | list[OutsidePack], made_here: int, elsewhere: int
) -> InlineKeyboardMarkup:
    """One tab, one page: the message keeps its size however many packs there are."""
    b = InlineKeyboardBuilder()
    if elsewhere:  # tabs only matter once there is something elsewhere
        b.row(
            InlineKeyboardButton(
                text=("✅ " if tab == "here" else "📦 ") + f"Made here · {made_here}",
                callback_data=PacksCB(tab="here").pack(),
            ),
            InlineKeyboardButton(
                text=("✅ " if tab == "else" else "🌍 ") + f"Elsewhere · {elsewhere}",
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
        b.row(InlineKeyboardButton(text=f"📦 {item.title}", callback_data=cb))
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
        InlineKeyboardButton(text="➕ New pack", callback_data=MenuCB(action="new").pack()),
        InlineKeyboardButton(text="📥 Add existing pack", callback_data=MenuCB(action="add_pack").pack()),
    )
    b.row(InlineKeyboardButton(text="🏠 Menu", callback_data=MenuCB(action="home").pack()))
    return b.as_markup()


def outside_kb(pack: OutsidePack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.row(
        InlineKeyboardButton(
            text="♻️ Recreate here", callback_data=OutsideCB(action="recreate", oid=pack.id).pack()
        )
    )
    b.row(
        InlineKeyboardButton(text="👀 View pack", url=pack.link),
        InlineKeyboardButton(text="🗑 Forget", callback_data=OutsideCB(action="forget", oid=pack.id).pack()),
    )
    b.row(InlineKeyboardButton(text="📦 My packs", callback_data=MenuCB(action="packs").pack()))
    return b.as_markup()


def recreate_kb(pack: OutsidePack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Keep the name", callback_data=OutsideCB(action="keep", oid=pack.id))
    b.button(text="✏️ New name", callback_data=OutsideCB(action="rename", oid=pack.id))
    b.button(text="✖️ Cancel", callback_data=OutsideCB(action="open", oid=pack.id))
    b.adjust(2, 1)
    return b.as_markup()


def pack_kb(pack: Pack, not_square: int = 0) -> InlineKeyboardMarkup:
    def cb(action: str) -> str:
        return PackCB(action=action, pack_id=pack.id).pack()

    b = InlineKeyboardBuilder()
    if not_square:
        b.row(InlineKeyboardButton(text=f"⬛ Make all square · {not_square}", callback_data=cb("square")))
    shape = f"{SHAPE_ICONS[pack.shape]} Shape: {SHAPE_LABELS[pack.shape].lower()}"
    b.row(
        InlineKeyboardButton(text="➕ Add stickers", callback_data=cb("add")),
        InlineKeyboardButton(text=shape, callback_data=cb("pshape")),
    )
    b.row(
        InlineKeyboardButton(text="✏️ Rename", callback_data=cb("rename")),
        InlineKeyboardButton(text="🛠 Edit stickers", callback_data=cb("edit")),
    )
    b.row(
        InlineKeyboardButton(text="🖼 Cover", callback_data=cb("cover")),
        InlineKeyboardButton(text="🔗 New link", callback_data=cb("relink")),
    )
    b.row(InlineKeyboardButton(text="🗑 Delete pack", callback_data=cb("delete")))
    b.row(
        InlineKeyboardButton(text="👀 View pack", url=pack.link),
        InlineKeyboardButton(text="📦 My packs", callback_data=MenuCB(action="packs").pack()),
    )
    return b.as_markup()


def shape_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for shape, label in SHAPE_LABELS.items():
        icon = "✅" if shape == pack.shape else SHAPE_ICONS[shape]
        b.button(text=f"{icon} {label}", callback_data=ShapeCB(pack_id=pack.id, shape=shape))
    b.adjust(3, 2)
    b.row(back_button("pack", pack.id))
    return b.as_markup()


def adding_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Done", callback_data=PackCB(action="done_adding", pack_id=pack.id))
    b.button(text="📦 Manage pack", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(2)
    return b.as_markup()


def confirm_square_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=CROP, callback_data=PackCB(action="square_crop", pack_id=pack.id))
    b.button(text=PAD, callback_data=PackCB(action="square_fit", pack_id=pack.id))
    b.button(text="✖️ Cancel", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(1)
    return b.as_markup()


def confirm_relink_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🔗 Move to a new link", callback_data=PackCB(action="relink_yes", pack_id=pack.id))
    b.button(text="✖️ Cancel", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(1)
    return b.as_markup()


def confirm_delete_pack_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Delete it", callback_data=PackCB(action="delete_yes", pack_id=pack.id))
    b.button(text="↩️ Keep it", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(1)
    return b.as_markup()


def added_kb(pack: Pack) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="➕ Another sticker", callback_data=PackCB(action="add", pack_id=pack.id))
    b.button(text="📚 Another pack", callback_data=MenuCB(action="browse"))
    b.button(text="📦 Manage pack", callback_data=PackCB(action="open", pack_id=pack.id))
    b.button(text="👀 View pack", url=pack.link)
    b.adjust(2, 2)
    return b.as_markup()


def sticker_kb(pack: Pack, uid: str, square: bool, editable: bool) -> InlineKeyboardMarkup:
    def cb(action: str) -> str:
        return StickerCB(action=action, pack_id=pack.id, uid=uid).pack()

    moves = zip("«‹›»", ("first", "prev", "next", "last"), strict=True)
    b = InlineKeyboardBuilder()
    b.row(*[InlineKeyboardButton(text=t, callback_data=cb(a)) for t, a in moves])
    b.row(
        InlineKeyboardButton(text="😀 Emoji", callback_data=cb("emoji")),
        InlineKeyboardButton(text="🔎 Keywords", callback_data=cb("keywords")),
    )
    # two per row: three don't fit on a phone ("⬇️ download" turned into "⬇️ ...load")
    look = "🎨 Edit look" if square else "⬛ Make square"
    b.row(
        *([InlineKeyboardButton(text=look, callback_data=cb("studio"))] if editable else []),
        InlineKeyboardButton(text="⬇️ Download", callback_data=cb("download")),
    )
    b.row(
        InlineKeyboardButton(text="🔄 Replace", callback_data=cb("replace")),
        InlineKeyboardButton(text="🗑 Delete", callback_data=cb("delete")),
    )
    back = PackCB(action="open", pack_id=pack.id).pack()
    b.row(InlineKeyboardButton(text="📦 Back to pack", callback_data=back))
    return b.as_markup()


def confirm_delete_sticker_kb(pack: Pack, uid: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="🗑 Delete", callback_data=StickerCB(action="delete_yes", pack_id=pack.id, uid=uid))
    b.button(text="✖️ Cancel", callback_data=PackCB(action="open", pack_id=pack.id))
    b.adjust(2)
    return b.as_markup()


def foreign_kb(uid: str, square: bool, editable: bool, has_pack: bool) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="➕ Copy as is", callback_data=ForeignCB(action="copy", uid=uid))
    if editable:
        label = "🎨 Edit and copy" if square else "⬛ Make square and copy"
        b.button(text=label, callback_data=ForeignCB(action="studio", uid=uid))
    if has_pack:
        b.button(text="📥 Add the whole pack", callback_data=ForeignCB(action="save", uid=uid))
    b.button(text="⬇️ Download", callback_data=ForeignCB(action="download", uid=uid))
    b.adjust(1)
    return b.as_markup()
