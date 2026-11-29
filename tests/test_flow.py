"""End-to-end tests: the real dispatcher and handlers against a fake Telegram server."""

from __future__ import annotations

import asyncio
import io
import itertools
import re
import subprocess
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import TelegramMethod
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    Document,
    File,
    InaccessibleMessage,
    InputSticker,
    Message,
    PhotoSize,
    Sticker,
    StickerSet,
    Update,
    User,
    Voice,
)
from PIL import Image

from stickers_bot import build_dispatcher, service
from stickers_bot.db import Database
from stickers_bot.drafts import DraftStore
from stickers_bot.media import FFMPEG, ConversionError

BOT_USER = User(id=1, is_bot=True, first_name="Studio", username="studio_test_bot")
ids = itertools.count(100)


class FakeTelegram(BaseSession):
    """Answers Bot API calls from memory and records them."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.results: list[object] = []
        self.sets: dict[str, StickerSet] = {}
        self.refuse_file_id_reuse = False  # some stickers can't be reused by file_id
        self.full_sets: set[str] = set()  # sets that already hold 120 stickers
        self.refuse_replace = False
        self.refuse_adds = False  # every AddStickerToSet fails
        self.drops_left = 0  # the next AddStickerToSet calls fail with a dropped connection
        self.network_down = False
        self.hold_uploads: asyncio.Event | None = None  # set to delay AddStickerToSet until released
        self.upload_started = asyncio.Event()  # fires when a held upload reaches Telegram

    def sticker(self, fmt: str, emoji: str, set_name: str, height: int = 512, width: int = 512) -> Sticker:
        n = next(ids)
        return Sticker(
            file_id=f"FILE{n}", file_unique_id=f"U{n}", type="regular", width=width, height=height,
            is_animated=fmt == "animated", is_video=fmt == "video", emoji=emoji, set_name=set_name,
        )  # fmt: skip

    def from_upload(self, s: InputSticker, set_name: str) -> Sticker:
        """Build the stored sticker from what was actually uploaded, so its real size is kept."""
        width = height = 512
        if isinstance(s.sticker, BufferedInputFile) and s.format == "static":
            width, height = Image.open(io.BytesIO(s.sticker.data)).size
        elif isinstance(s.sticker, str):  # a reused file_id keeps the original file, size included
            known = [x for st in self.sets.values() for x in st.stickers if x.file_id == s.sticker]
            if known:
                width, height = known[0].width, known[0].height
        return self.sticker(s.format, s.emoji_list[0], set_name, height=height, width=width)

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram signature
        self.calls.append(method)
        self.results.append(None)
        index = len(self.calls) - 1
        result = await self._answer(bot, method)
        self.results[index] = result
        return result

    async def _answer(self, bot, method):
        match type(method).__name__:
            case "GetMe":
                return BOT_USER
            case "GetStickerSet":
                if method.name not in self.sets:
                    raise TelegramBadRequest(method=method, message="Bad Request: STICKERSET_INVALID")
                return self.sets[method.name]
            case "CreateNewStickerSet":
                first = self.from_upload(method.stickers[0], method.name)
                self.sets[method.name] = StickerSet(
                    name=method.name, title=method.title, sticker_type="regular", stickers=[first]
                )
            case "AddStickerToSet" if self.hold_uploads and not self.hold_uploads.is_set():
                self.upload_started.set()
                await self.hold_uploads.wait()
                return await self._answer(bot, method)
            case "AddStickerToSet" if self.network_down or self.drops_left:
                self.drops_left = max(0, self.drops_left - 1)
                raise TelegramNetworkError(
                    method=method, message="ServerDisconnectedError: Server disconnected"
                )
            case "AddStickerToSet" if self.refuse_adds:
                raise TelegramBadRequest(method=method, message="Bad Request: STICKER_FILE_INVALID")
            case "AddStickerToSet" if method.name in self.full_sets:
                raise TelegramBadRequest(method=method, message="Bad Request: STICKERS_TOO_MUCH")
            case "AddStickerToSet" if self.refuse_file_id_reuse and isinstance(method.sticker.sticker, str):
                raise TelegramBadRequest(method=method, message="Bad Request: STICKER_FILE_INVALID")
            case "AddStickerToSet":
                self.sets[method.name].stickers.append(self.from_upload(method.sticker, method.name))
            case "ReplaceStickerInSet" if self.refuse_replace:
                raise TelegramBadRequest(method=method, message="Bad Request: STICKER_FILE_INVALID")
            case "ReplaceStickerInSet":
                stickers = self.sets[method.name].stickers
                i = next(i for i, x in enumerate(stickers) if x.file_id == method.old_sticker)
                stickers[i] = self.from_upload(method.sticker, method.name)
            case "SetStickerSetThumbnail" if method.format == "static" and any(
                st.is_video for st in self.sets[method.name].stickers
            ):
                # like Telegram: a cover's format must match the pack's stickers
                raise TelegramBadRequest(method=method, message="Bad Request: STICKER_THUMBNAIL_INVALID")
            case "DeleteStickerSet":
                self.sets.pop(method.name, None)
            case "SetStickerPositionInSet":
                for st in self.sets.values():
                    for i, x in enumerate(st.stickers):
                        if x.file_id == method.sticker:
                            st.stickers.insert(method.position, st.stickers.pop(i))
            case "SendMessage" | "SendSticker" | "EditMessageText" | "EditMessageReplyMarkup":
                chat = Chat(id=getattr(method, "chat_id", None) or 0, type="private")
                text = getattr(method, "text", None)
                reply = Message(
                    message_id=next(ids), date=datetime.now(), chat=chat, from_user=BOT_USER, text=text
                )
                return reply.as_(bot)  # like the real session, so reply.edit_text() works
            case "GetFile":
                return File(file_id=method.file_id, file_unique_id="x", file_path=f"files/{method.file_id}")
        return True

    async def close(self) -> None:
        pass

    async def stream_content(self, url: str = "", *args, **kwargs):
        """A known still sticker downloads as an opaque picture of its size; anything else as a photo."""
        file_id = url.rsplit("/", 1)[-1]
        known = [x for st in self.sets.values() for x in st.stickers if x.file_id == file_id]
        buf = io.BytesIO()
        if known and not (known[0].is_video or known[0].is_animated):
            Image.new("RGBA", (known[0].width, known[0].height), (220, 90, 60, 255)).save(buf, "WEBP")
        else:
            Image.new("RGB", (900, 600), (30, 140, 220)).save(buf, "JPEG")
        yield buf.getvalue()

    def count(self, name: str) -> int:
        return sum(type(c).__name__ == name for c in self.calls)

    def last(self, name: str) -> TelegramMethod:
        return next(c for c in reversed(self.calls) if type(c).__name__ == name)


class Harness:
    def __init__(self, tg: FakeTelegram, bot: Bot, dp: Dispatcher, db: Database, drafts: DraftStore) -> None:
        self.tg, self.bot, self.dp, self.db, self.drafts = tg, bot, dp, db, drafts

    def run(self, scenario: Callable[[], Awaitable[None]]) -> None:
        asyncio.run(scenario())

    async def feed(self, update: Update) -> None:
        await self.dp.feed_update(self.bot, update)

    async def make_pack(self, user: User, title: str = "Pack") -> str:
        name = f"p{next(ids)}_by_{BOT_USER.username}"
        st = self.tg.sticker("static", "😀", name)
        self.tg.sets[name] = StickerSet(name=name, title=title, sticker_type="regular", stickers=[st])
        return (await self.db.add_pack(name, user.id, title)).name


@pytest.fixture(scope="module")
def h(tmp_path_factory: pytest.TempPathFactory) -> Harness:
    # routers are module-level singletons, so the dispatcher is built once for all tests
    tg = FakeTelegram()
    bot = Bot("1:TEST", session=tg, default=DefaultBotProperties(parse_mode="HTML"))
    db = Database(Path(tmp_path_factory.mktemp("db")) / "t.db")
    asyncio.run(db.init())
    drafts = DraftStore(1)
    return Harness(tg, bot, build_dispatcher(db, drafts), db, drafts)


def new_user() -> User:
    return User(id=next(ids), is_bot=False, first_name="Tester")


def message(user: User, chat_type: str = "private", **kw) -> Update:
    chat = Chat(id=user.id, type=chat_type)
    msg = Message(message_id=next(ids), date=datetime.now(), chat=chat, from_user=user, **kw)
    return Update(update_id=next(ids), message=msg)


def callback(user: User, data: str, message_id: int | None = None) -> Update:
    chat = Chat(id=user.id, type="private")
    msg_id = message_id or next(ids)
    msg = Message(message_id=msg_id, date=datetime.now(), chat=chat, from_user=BOT_USER, text="panel")
    query = CallbackQuery(id=str(next(ids)), from_user=user, chat_instance="ci", message=msg, data=data)
    return Update(update_id=next(ids), callback_query=query)


def plain(label: str) -> str:
    """A button's words without icon or capitals: "➡️ Next" -> "next"; emoji-only buttons stay as they are."""
    words = re.sub(r"^[^\w«‹›»]+", "", label).lower()
    return words or label


def button(h: Harness, user: User, *texts: str) -> Callable[[], Update]:
    """The latest button with one of these texts that the bot sent to this user, ready to tap later.

    The tap targets the very message that carried the button. A selected option ("✓ circle")
    matches its plain text too.
    """
    wanted = {plain(t) for t in texts}
    for call, result in zip(reversed(h.tg.calls), reversed(h.tg.results), strict=True):
        if getattr(call, "chat_id", None) != user.id:
            continue
        markup = getattr(call, "reply_markup", None)
        for row in getattr(markup, "inline_keyboard", None) or []:
            for b in row:
                if plain(b.text) in wanted and b.callback_data:
                    data = b.callback_data
                    message_id = getattr(call, "message_id", None) or getattr(result, "message_id", None)
                    return lambda: callback(user, data, message_id)
    raise AssertionError(f"no button {texts} was sent to this user")


def confirm(h: Harness, user: User) -> Update:
    """The studio's confirm button: "next", or "replace sticker" for a replacement."""
    return button(h, user, "next", "replace sticker")()


def photo() -> list[PhotoSize]:
    return [PhotoSize(file_id="PHOTO", file_unique_id="p", width=900, height=600, file_size=50_000)]


def test_create_pack_add_and_edit_stickers(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        assert draft and draft.result and (draft.result.width, draft.result.height) == (512, 512)
        await h.feed(button(h, user, "circle")())
        assert draft.opts.shape == "circle"

        await h.feed(confirm(h, user))  # step 2: emoji
        await h.feed(button(h, user, "😎")())  # no packs yet: asks for a title
        await h.feed(message(user, text="My Cats"))  # the link is generated, no extra step
        create = h.tg.last("CreateNewStickerSet")
        assert create.name.endswith(f"_by_{BOT_USER.username}") and create.title == "My Cats"
        assert create.stickers[0].format == "static" and create.stickers[0].emoji_list == ["😎"]
        pack = (await h.db.list_packs(user.id))[0]

        await h.feed(callback(user, f"pk:add:{pack.id}"))  # adding mode: straight to the emoji
        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "change look")())  # restyle just this one
        await h.feed(button(h, user, "circle")())
        await h.feed(confirm(h, user))
        await h.feed(message(user, text="🔥🐱 yay"))
        assert h.tg.last("AddStickerToSet").sticker.emoji_list == ["🔥", "🐱"]

        stickers = h.tg.sets[pack.name].stickers
        second = stickers[1]
        await h.feed(callback(user, f"s:first:{pack.id}:{second.file_unique_id}"))
        assert stickers[0].file_unique_id == second.file_unique_id
        await h.feed(callback(user, f"s:keywords:{pack.id}:{second.file_unique_id}"))
        await h.feed(message(user, text="cat, fire"))
        assert h.tg.last("SetStickerKeywords").keywords == ["cat", "fire"]

        await h.feed(callback(user, f"pk:rename:{pack.id}"))
        await h.feed(message(user, text="/cancel"))  # commands win over the "waiting for title" state
        assert h.tg.count("SetStickerSetTitle") == 0

    h.run(scenario)


def test_transparent_margins_dont_count_as_square(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 512x512 sticker that is a wide picture with clear bands above and below looks wide in chats."""
    user = new_user()

    async def padded(*args, **kwargs):
        canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
        canvas.paste(Image.new("RGBA", (512, 401), (220, 90, 60, 255)), (0, 55))
        buf = io.BytesIO()
        canvas.save(buf, "WEBP")
        yield buf.getvalue()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        monkeypatch.setattr(h.tg, "stream_content", padded)
        await h.feed(message(user, sticker=h.tg.sets[name].stickers[0]))
        shown = h.tg.last("SendMessage")
        assert "512×401" in shown.text and "not square" in shown.text
        assert "make square" in labels(shown)

        await h.feed(callback(user, f"pk:open:{pack.id}"))
        assert "make all square · 1" in labels(h.tg.last("EditMessageText"))

    h.run(scenario)


def test_make_square_replaces_in_place(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        stickers = h.tg.sets[name].stickers
        stickers[0] = h.tg.sticker("static", "😀", name, height=341)
        wide = stickers[0]

        await h.feed(message(user, sticker=wide))
        assert "not square (≈3:2)" in h.tg.last("SendMessage").text.lower()
        await h.feed(callback(user, f"s:studio:{pack.id}:{wide.file_unique_id}"))
        assert "512×512</b> · square" in h.tg.last("SendMessage").text.lower()
        await h.feed(confirm(h, user))
        replace = h.tg.last("ReplaceStickerInSet")
        assert replace.old_sticker == wide.file_id and replace.sticker.emoji_list == ["😀"]

        stickers.append(h.tg.sticker("static", "🔥", name, height=300))
        stickers.append(h.tg.sticker("static", "🙂", name))  # already square: left alone
        before = len(h.tg.calls)
        await h.feed(callback(user, f"pk:square_crop:{pack.id}"))
        assert all(s.width == s.height for s in stickers)
        # the changed sticker is sent back to look at, right after the summary and before the pack card
        after = [type(c).__name__ for c in h.tg.calls[before:]]
        sent = [c.sticker for c in h.tg.calls[before:] if type(c).__name__ == "SendSticker"]
        assert sent == [stickers[1].file_id]
        summary = after.index("SendMessage")
        assert after.index("SendSticker") > summary and after[-1] == "SendMessage"

    h.run(scenario)


def test_double_tap_uploads_once(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        before = h.tg.count("AddStickerToSet")
        tap = button(h, user, "😀")
        await asyncio.gather(h.feed(tap()), h.feed(tap()))
        assert h.tg.count("AddStickerToSet") == before + 1

    h.run(scenario)


def test_failed_render_keeps_previous_options(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        old_result = draft.result

        async def broken(*args, **kwargs):
            raise ConversionError("boom")

        monkeypatch.setattr(h.drafts, "convert", broken)
        await h.feed(button(h, user, "circle")())
        assert draft.opts.shape == "crop" and draft.result is old_result
        assert any("boom" in (getattr(c, "text", "") or "") for c in h.tg.calls[-6:])

    h.run(scenario)


def test_cannot_edit_someone_elses_pack(h: Harness) -> None:
    owner, intruder = new_user(), new_user()

    async def scenario() -> None:
        name = await h.make_pack(owner)
        pack = await h.db.get_pack(name, owner.id)
        sticker = h.tg.sets[name].stickers[0]

        await h.feed(message(intruder, sticker=sticker))
        markup = str(h.tg.last("SendMessage").reply_markup)
        assert "'s:" not in markup and "f:copy" in markup  # only copying is offered

        await h.feed(callback(intruder, f"pk:delete_yes:{pack.id}"))
        await h.feed(callback(intruder, f"s:delete_yes:{pack.id}:{sticker.file_unique_id}"))
        assert h.tg.count("DeleteStickerSet") == 0 and h.tg.count("DeleteStickerFromSet") == 0

    h.run(scenario)


def test_group_messages_are_ignored(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        before = len(h.tg.calls)
        await h.feed(message(user, chat_type="group", photo=photo()))
        assert len(h.tg.calls) == before

    h.run(scenario)


def test_unexpected_error_is_reported_to_user(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def scenario() -> None:
        async def crash(*args, **kwargs):
            raise RuntimeError("network down")

        monkeypatch.setattr(h.bot, "download", crash)
        monkeypatch.setitem(h.dp.workflow_data, "admin_chat_id", 4242)
        await h.feed(message(user, photo=photo()))
        sent = [c for c in h.tg.calls if type(c).__name__ == "SendMessage"]
        to_user = [c for c in sent if c.chat_id == user.id][-1]
        to_admin = [c for c in sent if c.chat_id == 4242][-1]
        assert "something went wrong" in to_user.text.lower()
        assert f"<code>{user.id}</code>" in to_admin.text and "RuntimeError: network down" in to_admin.text

    h.run(scenario)


def test_navigation_drops_a_pending_replace(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        target = h.tg.sets[name].stickers[0]
        await h.feed(callback(user, f"s:replace:{pack.id}:{target.file_unique_id}"))
        await h.feed(message(user, text="/start"))  # changed their mind
        await h.feed(message(user, photo=photo()))
        assert h.drafts.get(user.id).target is None

    h.run(scenario)


def test_quick_edits_build_on_each_other(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        await asyncio.gather(h.feed(button(h, user, "circle")()), h.feed(button(h, user, "fit")()))
        # the second tap is either applied on top of the first or politely refused, never lost silently
        assert draft.opts.shape in (
            "circle",
            "fit",
        )  # one applied, the other politely refused or applied after
        await h.feed(button(h, user, "rounded")())
        assert draft.opts.shape == "rounded" and draft.result is not None

    h.run(scenario)


def test_forged_callback_values_are_ignored(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        # a forged button: this draft's number, but a shape that doesn't exist
        await h.feed(callback(user, f"e:shape:{getattr(draft, 'id', 0)}:hexagon"))
        assert draft.opts.shape == "crop"

        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        before = h.tg.count("AddStickerToSet")
        # a forged button: the right draft number, but not an emoji
        await h.feed(callback(user, f"em:<b>:{getattr(h.drafts.get(user.id), 'id', 0)}"))
        assert h.tg.count("AddStickerToSet") == before

    h.run(scenario)


def test_copying_someone_elses_sticker(h: Harness) -> None:
    owner, user = new_user(), new_user()

    async def scenario() -> None:
        foreign = h.tg.sets[await h.make_pack(owner)].stickers[0]
        mine = await h.db.get_pack(await h.make_pack(user), user.id)
        await h.feed(message(user, sticker=foreign))
        await h.feed(callback(user, f"f:copy:{foreign.file_unique_id}"))
        await h.feed(button(h, user, "🙏")())
        await h.feed(button(h, user, mine.title)())
        add = h.tg.last("AddStickerToSet")
        assert add.name == mine.name and add.sticker.sticker == foreign.file_id

    h.run(scenario)


def test_editing_someone_elses_sticker_offers_its_emoji_first(h: Harness) -> None:
    owner, user = new_user(), new_user()

    async def scenario() -> None:
        name = await h.make_pack(owner)
        foreign = h.tg.sticker("static", "🐱", name)
        h.tg.sets[name].stickers.append(foreign)
        await h.feed(message(user, sticker=foreign))
        await h.feed(callback(user, f"f:studio:{foreign.file_unique_id}"))
        await h.feed(confirm(h, user))
        assert labels(h.tg.last("SendMessage"))[0] == "🐱"

    h.run(scenario)


def test_buttons_on_inaccessible_messages(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        old = InaccessibleMessage(chat=Chat(id=user.id, type="private"), message_id=1)
        query = CallbackQuery(id="1", from_user=user, chat_instance="ci", message=old, data="m:home")
        await h.feed(Update(update_id=next(ids), callback_query=query))
        assert "too old" in h.tg.last("AnswerCallbackQuery").text.lower()

    h.run(scenario)


def make_outside_pack(h: Harness, name: str, title: str, heights: list[int]) -> StickerSet:
    """A pack created by someone else's bot or @Stickers, which this bot can't edit."""
    stickers = [h.tg.sticker("static", "🐱", name, height=height) for height in heights]
    h.tg.sets[name] = StickerSet(name=name, title=title, sticker_type="regular", stickers=stickers)
    return h.tg.sets[name]


def test_my_packs_has_tabs_for_both_kinds(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="cats")
        await h.db.save_outside(user.id, "tay_by_otherbot", "tay")
        await h.feed(message(user, text="/packs"))
        sent = h.tg.last("SendMessage")
        assert "add existing pack" in sent.text.lower()
        assert labels(sent)[:3] == ["✓ made here · 1", "elsewhere · 1", "cats"]
        assert "tay" not in labels(sent)

        await h.feed(callback(user, "pl:else:0"))
        shown = labels(h.tg.last("EditMessageText"))
        assert shown[:3] == ["made here · 1", "✓ elsewhere · 1", "tay"] and "cats" not in shown

    h.run(scenario)


def test_my_packs_pages_through_many_packs(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        titles = [f"pack {n}" for n in range(10)]
        for title in titles:
            await h.make_pack(user, title=title)
        newest_first = titles[::-1]

        await h.feed(message(user, text="/packs"))
        first = labels(h.tg.last("SendMessage"))
        assert first[:8] == newest_first[:8] and "1 of 2" in first
        assert "made here · 10" not in first  # no tabs while nothing is elsewhere

        await h.feed(callback(user, "pl:here:1"))
        second = labels(h.tg.last("EditMessageText"))
        assert second[:2] == newest_first[8:] and "2 of 2" in second

        # the arrows wrap around instead of dead-ending
        nav = h.tg.last("EditMessageText").reply_markup.inline_keyboard[-3]
        assert [b.text for b in nav] == ["‹", "2 of 2", "›"]
        assert nav[2].callback_data == "pl:here:0"

    h.run(scenario)


def test_recreate_outside_pack_keeping_its_name(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        # other bots often add random characters to their links; they must not leak into ours
        name = "tay_ff485c9e_by_otter_sticker_bot"
        source = make_outside_pack(h, name, "tay", heights=[512, 300, 512])
        original = [s.file_id for s in source.stickers]

        await h.feed(message(user, sticker=source.stickers[0]))
        assert "f:save" in str(h.tg.last("SendMessage").reply_markup)
        await h.feed(callback(user, f"f:save:{source.stickers[0].file_unique_id}"))
        outside = (await h.db.list_outside(user.id))[0]
        assert "elsewhere" in h.tg.last("SendMessage").text.lower()

        await h.feed(callback(user, f"o:recreate:{outside.id}"))
        await h.feed(callback(user, f"o:keep:{outside.id}"))
        assert "1 of 3 aren't square" in h.tg.last("SendMessage").text.lower()
        await h.feed(button(h, user, "keep as they are")())

        create = h.tg.last("CreateNewStickerSet")
        new_name = create.name
        assert re.fullmatch(rf"tay_[a-z0-9]{{5}}_by_{BOT_USER.username}", new_name) and create.title == "tay"
        copied = [create.stickers[0].sticker] + [
            c.sticker.sticker
            for c in h.tg.calls
            if type(c).__name__ == "AddStickerToSet" and c.name == new_name
        ]
        assert copied == original  # every sticker, in order, reused as is
        assert [s.file_id for s in source.stickers] == original  # the original is untouched
        assert await h.db.get_pack(new_name, user.id)
        assert not await h.db.list_outside(user.id)  # the copy replaces the bookmark
        assert "make all square · 1" in labels(h.tg.last("SendMessage"))

    h.run(scenario)


def test_recreate_outside_pack_with_a_new_name(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"old{next(ids)}", "old", heights=[512, 512])
        outside = await h.db.save_outside(user.id, source.name, source.title)
        await h.feed(callback(user, f"o:rename:{outside.id}"))
        await h.feed(message(user, text="new cats"))
        create = h.tg.last("CreateNewStickerSet")
        assert create.title == "new cats" and create.name.startswith("new_cats_")
        assert (await h.db.get_pack(create.name, user.id)).title == "new cats"

    h.run(scenario)


def test_recreate_reuploads_stickers_telegram_wont_reuse(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"strict{next(ids)}", "strict", heights=[512, 512, 512])
        outside = await h.db.save_outside(user.id, source.name, source.title)
        h.tg.refuse_file_id_reuse = True
        try:
            await h.feed(callback(user, f"o:keep:{outside.id}"))
        finally:
            h.tg.refuse_file_id_reuse = False
        name = h.tg.last("CreateNewStickerSet").name
        assert len(h.tg.sets[name].stickers) == 3
        assert isinstance(h.tg.last("AddStickerToSet").sticker.sticker, BufferedInputFile)

    h.run(scenario)


def labels(method: TelegramMethod) -> list[str]:
    """Button words as plain text; a selected option ("✅ Circle") reads "✓ circle"."""
    markup = getattr(method, "reply_markup", None)
    rows = getattr(markup, "inline_keyboard", None) or []
    return [("✓ " if b.text.startswith("✅") else "") + plain(b.text) for row in rows for b in row]


def test_back_leaves_every_kind_of_prompt(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        # new pack from the menu -> back to the menu, the title is no longer awaited
        await h.feed(callback(user, "m:new"))
        assert "back" in labels(h.tg.last("EditMessageText"))
        await h.feed(callback(user, "b:menu:0"))
        assert "stick with nat" in h.tg.last("EditMessageText").text.lower()
        await h.feed(message(user, text="not a title"))
        assert h.tg.count("SetStickerSetTitle") == 0 and not await h.db.list_packs(user.id)

        # emoji step of a finished draft -> back to the same draft in the studio
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        await h.feed(confirm(h, user))
        assert "back" in labels(h.tg.last("SendMessage"))
        await h.feed(callback(user, "b:studio:0"))
        assert h.drafts.get(user.id) is draft and "look" in h.tg.last("SendMessage").text.lower()

        # "edit stickers" explains what to do in a message that stays, with a way back
        await h.feed(callback(user, f"pk:edit:{pack.id}"))
        edit_prompt = h.tg.last("SendMessage")
        assert "send me the sticker" in edit_prompt.text.lower() and "back" in labels(edit_prompt)

        # renaming a pack -> back to the pack card, nothing renamed
        await h.feed(callback(user, f"pk:rename:{pack.id}"))
        await h.feed(callback(user, f"b:pack:{pack.id}"))
        assert "of 120 stickers" in h.tg.last("EditMessageText").text.lower()
        await h.feed(message(user, text="should not rename"))
        assert h.tg.count("SetStickerSetTitle") == 0

    h.run(scenario)


def test_add_existing_pack_by_button(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"mine{next(ids)}", "mine", heights=[512])
        await h.feed(message(user, text="/packs"))
        assert "add existing pack" in labels(h.tg.last("SendMessage"))

        await h.feed(callback(user, "m:add_pack"))
        assert "send me any sticker from the pack" in h.tg.last("EditMessageText").text.lower()
        await h.feed(message(user, text="hello"))  # not a sticker: asked again, nothing saved
        assert "isn't a sticker" in h.tg.last("SendMessage").text.lower() and not await h.db.list_outside(
            user.id
        )

        await h.feed(message(user, sticker=source.stickers[0]))
        saved = await h.db.list_outside(user.id)
        assert [o.name for o in saved] == [source.name]
        assert "elsewhere" in h.tg.last("SendMessage").text.lower()

    h.run(scenario)


def test_recreate_can_square_while_copying(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"wide{next(ids)}", "wide", heights=[512, 300, 341, 512])
        outside = await h.db.save_outside(user.id, source.name, source.title)
        await h.feed(callback(user, f"o:keep:{outside.id}"))
        assert "2 of 4 aren't square" in h.tg.last("SendMessage").text.lower()
        await h.feed(button(h, user, "crop to fill")())

        name = h.tg.last("CreateNewStickerSet").name
        copied = h.tg.sets[name].stickers
        assert len(copied) == 4 and all(s.width == s.height for s in copied)
        uploads = [
            c.sticker.sticker for c in h.tg.calls if type(c).__name__ == "AddStickerToSet" and c.name == name
        ]
        # only the two non-square stickers were re-rendered; the square ones were reused as is
        assert [isinstance(u, BufferedInputFile) for u in uploads] == [True, True, False]
        assert source.stickers[1].height == 300  # the original is untouched
        assert "2 made square" in str([c.text for c in h.tg.calls if type(c).__name__ == "EditMessageText"])

    h.run(scenario)


def test_all_square_pack_skips_the_question(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"neat{next(ids)}", "neat", heights=[512, 512])
        outside = await h.db.save_outside(user.id, source.name, source.title)
        before = h.tg.count("CreateNewStickerSet")
        await h.feed(callback(user, f"o:keep:{outside.id}"))
        assert h.tg.count("CreateNewStickerSet") == before + 1

    h.run(scenario)


def test_kept_name_always_gets_a_random_tail(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        for title, prefix in [("busy", "busy"), ("кошки", "koshki"), ("🐱", "pack")]:
            source = make_outside_pack(h, f"src{next(ids)}_by_other_bot", title, heights=[512])
            outside = await h.db.save_outside(user.id, source.name, source.title)
            await h.feed(callback(user, f"o:keep:{outside.id}"))
            create = h.tg.last("CreateNewStickerSet")
            assert create.title == title
            assert re.fullmatch(rf"{prefix}_[a-z0-9]{{5}}_by_{BOT_USER.username}", create.name)

    h.run(scenario)


def square_photo() -> list[PhotoSize]:
    return [PhotoSize(file_id="SQUARE", file_unique_id="sq", width=800, height=800, file_size=50_000)]


def test_studio_walks_through_numbered_steps(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="cats")
        await h.feed(message(user, photo=photo()))
        panel = h.tg.last("SendMessage")
        assert "step 1 of 3" in panel.text.lower() and "next" in labels(panel)
        await h.feed(confirm(h, user))
        assert "step 2 of 3 · emoji" in h.tg.last("SendMessage").text.lower()
        await h.feed(button(h, user, "😀")())
        assert "step 3 of 3 · pack" in h.tg.last("SendMessage").text.lower()
        await h.feed(button(h, user, "cats")())

        # adding from a pack card already knows the pack, so there are two steps
        pack = (await h.db.list_packs(user.id))[0]
        await h.feed(callback(user, f"pk:add:{pack.id}"))  # adding mode skips the look and the pack
        await h.feed(message(user, photo=photo()))
        emoji_step = h.tg.last("SendMessage")
        assert "adding to cats" in emoji_step.text.lower()
        assert {"change look", "skip"} <= set(labels(emoji_step))

    h.run(scenario)


def test_square_source_shows_only_shapes_that_differ(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def stream_square(*args, **kwargs):
        buf = io.BytesIO()
        Image.new("RGB", (800, 800), (200, 80, 60)).save(buf, "JPEG")
        yield buf.getvalue()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))  # 900x600: all five shapes matter
        assert {"fit", "original"} <= set(labels(h.tg.last("SendMessage")))

        monkeypatch.setattr(h.tg, "stream_content", stream_square)
        await h.feed(message(user, photo=square_photo()))
        shown = labels(h.tg.last("SendMessage"))
        assert shown[:3] == ["✓ square", "circle", "rounded"] and "fit" not in shown
        assert shown[3:] == ["cancel", "next"]  # nothing but the shapes and the way on

    h.run(scenario)


def test_pack_cover_from_any_picture(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:cover:{pack.id}"))
        prompt = h.tg.last("SendMessage")
        assert "doesn't have to be one of its stickers" in prompt.text.lower()
        assert labels(prompt) == ["use the first sticker", "back"]

        await h.feed(message(user, text="hi"))  # not a picture: asked again
        assert (
            "send a picture" in h.tg.last("SendMessage").text.lower()
            and h.tg.count("SetStickerSetThumbnail") == 0
        )

        await h.feed(message(user, photo=photo()))
        cover = h.tg.last("SetStickerSetThumbnail")
        assert cover.name == name and cover.format == "static"
        assert Image.open(io.BytesIO(cover.thumbnail.data)).size == (100, 100)

        await h.feed(callback(user, f"pk:cover_reset:{pack.id}"))
        assert h.tg.last("SetStickerSetThumbnail").thumbnail is None  # back to the first sticker

    h.run(scenario)


def test_new_pack_after_an_abandoned_replace_does_not_replace(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        old = h.tg.sets[name].stickers[0]
        replaced_before = h.tg.count("ReplaceStickerInSet")
        await h.feed(callback(user, f"s:replace:{pack.id}:{old.file_unique_id}"))
        await h.feed(message(user, text="/new"))  # changed their mind
        await h.feed(message(user, text="fresh"))
        await h.feed(message(user, photo=photo()))
        assert not h.drafts.get(user.id).is_replacement
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        assert h.tg.count("ReplaceStickerInSet") == replaced_before
        assert h.tg.last("CreateNewStickerSet").title == "fresh"
        assert h.tg.sets[name].stickers[0].file_id == old.file_id

    h.run(scenario)


def test_buttons_under_an_earlier_sticker_do_not_touch_the_new_one(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="cats")
        pack = (await h.db.list_packs(user.id))[0]
        # first sticker reaches the pack step
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        old_pick = button(h, user, pack.title)
        # a second photo waits behind it; dropping the first starts the second, its buttons stay on screen
        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "drop it and go on")())
        before = h.tg.count("AddStickerToSet")
        await h.feed(old_pick())
        assert h.tg.count("AddStickerToSet") == before
        assert "earlier sticker" in h.tg.last("AnswerCallbackQuery").text.lower()

        # the same for an emoji keyboard left under an earlier sticker
        await h.feed(confirm(h, user))
        old_emoji = button(h, user, "😎")
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(old_emoji())
        assert h.drafts.get(user.id).emojis is None

    h.run(scenario)


def test_media_sent_before_picking_a_pack_waits_its_turn(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user, title="cats")
        before, adds = len(h.tg.sets[name].stickers), h.tg.count("AddStickerToSet")
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())  # the first sticker now only needs a pack
        first = h.drafts.get(user.id)

        # two more photos arrive before a pack is picked: both wait, the first sticker isn't lost
        await h.feed(message(user, photo=photo()))
        assert "still needs a pack" in h.tg.last("SendMessage").text.lower()
        await h.feed(message(user, photo=photo()))
        assert "open these 2 right after" in h.tg.last("SendMessage").text.lower()
        assert h.drafts.get(user.id) is first and h.tg.count("AddStickerToSet") == adds

        # picking the pack under the warning adds the first one and opens the next
        await h.feed(button(h, user, "cats")())
        assert h.tg.last("AddStickerToSet").sticker.emoji_list == ["😀"]
        second = h.drafts.get(user.id)
        assert second is not first and second.emojis is None
        assert "step 1 of 3" in h.tg.last("SendMessage").text.lower()

        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😎")())
        await h.feed(button(h, user, "cats")())
        assert h.tg.last("AddStickerToSet").sticker.emoji_list == ["😎"]
        third = h.drafts.get(user.id)
        assert third not in (first, second)  # the last held photo opens in turn

        # dropping a waiting sticker skips it and goes on
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "🔥")())
        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "drop it and go on")())
        assert h.tg.count("AddStickerToSet") == adds + 2
        assert h.drafts.get(user.id) is not third
        assert len(h.tg.sets[name].stickers) == before + 2

    h.run(scenario)


def test_the_pack_used_last_comes_first(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="older")
        await h.make_pack(user, title="newer")

        async def packs_offered() -> list[str]:
            await h.feed(message(user, photo=photo()))
            await h.feed(confirm(h, user))
            await h.feed(button(h, user, "😀")())
            return [label for label in labels(h.tg.last("SendMessage")) if label in ("older", "newer")]

        assert await packs_offered() == ["newer", "older"]
        await h.feed(button(h, user, "older")())
        assert await packs_offered() == ["older", "newer"]  # the one just used comes first
        await h.feed(button(h, user, "older")())
        assert await packs_offered() == ["older", "newer"]  # and stays first while it's the latest
        await h.feed(button(h, user, "newer")())
        assert await packs_offered() == ["newer", "older"]
        await h.feed(button(h, user, "newer")())

    h.run(scenario)


def test_a_pack_gone_while_picking_offers_the_others(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="stays")
        gone = await h.make_pack(user, title="goes")
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        tap_gone = button(h, user, "goes")
        await h.db.delete_pack(gone)  # e.g. deleted from another device meanwhile

        adds = h.tg.count("AddStickerToSet")
        await h.feed(tap_gone())
        offer = h.tg.last("EditMessageText")
        assert "pick another one" in offer.text.lower()
        assert "stays" in labels(offer) and "goes" not in labels(offer)  # the sticker isn't lost
        await h.feed(button(h, user, "stays")())
        assert h.tg.count("AddStickerToSet") == adds + 1

    h.run(scenario)


def test_only_the_selected_shape_is_marked(h: Harness) -> None:
    user = new_user()

    def shapes(method: TelegramMethod) -> list[str]:
        rows = method.reply_markup.inline_keyboard
        names = ("square", "fit", "original", "circle", "rounded")
        return [b.text for row in rows for b in row if plain(b.text) in names]

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        assert shapes(h.tg.last("SendMessage")) == ["✅ Square", "Fit", "Original", "Circle", "Rounded"]
        await h.feed(button(h, user, "circle")())
        after = shapes(h.tg.last("SendMessage"))  # the panel is sent again under the new preview
        assert after == ["Square", "Fit", "Original", "✅ Circle", "Rounded"]

    h.run(scenario)


def test_back_from_emoji_keeps_the_new_pack_name(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, text="/new"))
        await h.feed(message(user, text="kept"))
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(callback(user, "b:studio:0"))
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        assert h.tg.last("CreateNewStickerSet").title == "kept"
        assert "what should it be called" not in h.tg.last("SendMessage").text.lower()

    h.run(scenario)


def test_a_failed_cover_keeps_waiting_for_a_picture(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def broken(*args, **kwargs):
        yield b"not an image"

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:cover:{pack.id}"))
        with monkeypatch.context() as m:
            m.setattr(h.tg, "stream_content", broken)
            await h.feed(message(user, photo=photo()))
        assert "try another picture" in h.tg.last("SendMessage").text.lower()
        await h.feed(message(user, photo=photo()))  # still a cover, not a new sticker
        assert h.tg.last("SetStickerSetThumbnail").name == name
        assert h.drafts.get(user.id) is None

    h.run(scenario)


def test_full_pack_offers_the_other_packs(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        full_name = await h.make_pack(user, title="full")
        other_name = await h.make_pack(user, title="roomy")
        full = await h.db.get_pack(full_name, user.id)
        h.tg.full_sets.add(full_name)
        await h.feed(callback(user, f"pk:add:{full.id}"))
        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "😀")())
        offer = h.tg.last("EditMessageText")
        assert "pick another pack" in offer.text.lower() and labels(offer)[1:2] == ["roomy"]
        other = await h.db.get_pack(other_name, user.id)
        await h.feed(button(h, user, other.title)())
        assert h.tg.last("AddStickerToSet").name == other_name

    h.run(scenario)


def test_pack_picker_pages_and_voice_messages_get_an_answer(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        for n in range(10):
            await h.make_pack(user, title=f"p{n}")
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        shown = labels(h.tg.last("SendMessage"))
        assert len([t for t in shown if t.startswith("p")]) == 8 and "1 of 2" in shown
        await h.feed(button(h, user, "›")())
        assert "2 of 2" in labels(h.tg.last("EditMessageReplyMarkup"))

        voice = Voice(file_id="V", file_unique_id="v", duration=2)
        await h.feed(message(user, voice=voice))
        assert "send me a photo" in h.tg.last("SendMessage").text.lower()

    h.run(scenario)


def test_new_pack_drops_a_prepared_replacement(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        old = h.tg.sets[name].stickers[0]
        replaced_before = h.tg.count("ReplaceStickerInSet")
        await h.feed(callback(user, f"s:replace:{pack.id}:{old.file_unique_id}"))
        await h.feed(message(user, photo=photo()))  # the replacement is ready in the studio
        old_confirm = button(h, user, "replace sticker")
        await h.feed(message(user, text="/new"))
        await h.feed(message(user, text="something else"))
        await h.feed(old_confirm())
        assert h.tg.count("ReplaceStickerInSet") == replaced_before
        assert h.tg.sets[name].stickers[0].file_id == old.file_id

    h.run(scenario)


def test_studio_emoji_buttons_cannot_edit_a_published_sticker(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        published = h.tg.sets[name].stickers[0]
        await h.feed(message(user, photo=photo()))
        await h.feed(confirm(h, user))
        studio_emoji = button(h, user, "🔥")  # the new photo's emoji keyboard
        await h.feed(message(user, sticker=published))
        await h.feed(callback(user, f"s:emoji:{pack.id}:{published.file_unique_id}"))
        before = h.tg.count("SetStickerEmojiList")
        await h.feed(studio_emoji())
        assert h.tg.count("SetStickerEmojiList") == before
        await h.feed(button(h, user, "🔥")())  # its own keyboard still works
        assert h.tg.last("SetStickerEmojiList").emoji_list == ["🔥"]

    h.run(scenario)


def test_cancel_during_conversion_discards_the_draft(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()
    started, release = asyncio.Event(), asyncio.Event()

    async def scenario() -> None:
        real = h.drafts.convert

        async def slow(*args, **kwargs):
            started.set()
            await release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(h.drafts, "convert", slow)
        converting = asyncio.create_task(h.feed(message(user, photo=photo())))
        await started.wait()
        await h.feed(message(user, text="/cancel"))
        cancelled_at = len(h.tg.calls)
        release.set()
        await converting
        assert h.drafts.get(user.id) is None
        later = [getattr(c, "text", "") or "" for c in h.tg.calls[cancelled_at:]]
        assert not any("look" in t for t in later)

    h.run(scenario)


def test_broken_replacement_keeps_its_target(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def broken(*args, **kwargs):
        yield b"not an image"

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        old = h.tg.sets[name].stickers[0]
        await h.feed(callback(user, f"s:replace:{pack.id}:{old.file_unique_id}"))
        with monkeypatch.context() as m:
            m.setattr(h.tg, "stream_content", broken)
            await h.feed(
                message(user, document=Document(file_id="D", file_unique_id="d", mime_type="image/png"))
            )
        await h.feed(message(user, photo=photo()))  # a good file now
        assert h.drafts.get(user.id).is_replacement

    h.run(scenario)


def test_refused_replacement_returns_to_the_studio(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        old = h.tg.sets[name].stickers[0]
        await h.feed(callback(user, f"s:replace:{pack.id}:{old.file_unique_id}"))
        await h.feed(message(user, photo=photo()))
        h.tg.refuse_replace = True
        try:
            await h.feed(button(h, user, "replace sticker")())
        finally:
            h.tg.refuse_replace = False
        assert "replace sticker" in labels(h.tg.last("SendMessage"))  # the studio is back: retry or cancel
        await h.feed(button(h, user, "replace sticker")())
        assert h.tg.last("ReplaceStickerInSet").old_sticker == old.file_id

    h.run(scenario)


def test_full_pack_stays_hidden_on_every_page(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        for n in range(10):
            await h.make_pack(user, title=f"q{n}")
        full = (await h.db.list_packs(user.id))[0]
        h.tg.full_sets.add(full.name)
        await h.feed(callback(user, f"pk:add:{full.id}"))
        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "😀")())
        first = labels(h.tg.last("EditMessageText"))
        await h.feed(button(h, user, "›")())
        second = labels(h.tg.last("EditMessageReplyMarkup"))
        shown = {t for t in first + second if t.startswith("q")}
        assert full.title not in shown and len(shown) == 9

    h.run(scenario)


def test_buttons_from_an_older_version_get_an_answer(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(callback(user, "p:1"))  # the pack picker's format before draft ids
        assert "out of date" in h.tg.last("AnswerCallbackQuery").text.lower()

    h.run(scenario)


def test_next_under_an_old_photo_cannot_confirm_a_replacement(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        old = h.tg.sets[name].stickers[0]
        await h.feed(message(user, photo=photo()))
        old_next = button(h, user, "next")  # the first photo's studio stays in the chat
        await h.feed(message(user, text="/new"))
        await h.feed(callback(user, f"s:replace:{pack.id}:{old.file_unique_id}"))
        await h.feed(message(user, photo=photo()))  # a replacement is now open
        replaced_before = h.tg.count("ReplaceStickerInSet")
        await h.feed(old_next())
        assert h.tg.count("ReplaceStickerInSet") == replaced_before
        assert h.tg.sets[name].stickers[0].file_id == old.file_id
        assert h.drafts.get(user.id).is_replacement  # the open replacement is untouched

    h.run(scenario)


def test_emoji_buttons_of_one_published_sticker_never_edit_another(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        h.tg.sets[name].stickers.append(h.tg.sticker("static", "😀", name))
        first, second = h.tg.sets[name].stickers[:2]
        await h.feed(callback(user, f"s:emoji:{pack.id}:{first.file_unique_id}"))
        fire_for_first = button(h, user, "🔥")
        await h.feed(callback(user, f"s:emoji:{pack.id}:{second.file_unique_id}"))
        await h.feed(fire_for_first())
        assert h.tg.last("SetStickerEmojiList").sticker == first.file_id

    h.run(scenario)


def test_new_pack_started_during_an_upload_survives_it(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        h.tg.hold_uploads, h.tg.upload_started = asyncio.Event(), asyncio.Event()
        try:
            uploading = asyncio.create_task(h.feed(button(h, user, "😀")()))
            await h.tg.upload_started.wait()  # the sticker is on its way to Telegram
            await h.feed(message(user, text="/new"))
            h.tg.hold_uploads.set()
            await uploading
        finally:
            h.tg.hold_uploads = None
        await h.feed(message(user, text="after the upload"))
        assert "is almost real" in h.tg.last("SendMessage").text.lower()  # the title was taken, not ignored

    h.run(scenario)


def test_cancel_during_a_rerender_keeps_the_studio_closed(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = new_user()
    started, release = asyncio.Event(), asyncio.Event()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        real = h.drafts.convert

        async def slow(*args, **kwargs):
            started.set()
            await release.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(h.drafts, "convert", slow)
        rerendering = asyncio.create_task(h.feed(button(h, user, "circle")()))
        await started.wait()
        await h.feed(message(user, text="/cancel"))
        cancelled_at = len(h.tg.calls)
        release.set()
        await rerendering
        later = [type(c).__name__ for c in h.tg.calls[cancelled_at:]]
        assert "SendSticker" not in later and h.drafts.get(user.id) is None

    h.run(scenario)


def test_an_older_recreate_question_cannot_answer_a_newer_one(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        first = make_outside_pack(h, f"one{next(ids)}", "one", heights=[300, 512])
        second = make_outside_pack(h, f"two{next(ids)}", "two", heights=[300, 512])
        a = await h.db.save_outside(user.id, first.name, first.title)
        b = await h.db.save_outside(user.id, second.name, second.title)
        await h.feed(callback(user, f"o:keep:{a.id}"))
        old_answer = button(h, user, "keep as they are")
        await h.feed(callback(user, f"o:keep:{b.id}"))
        created_before = h.tg.count("CreateNewStickerSet")
        await h.feed(old_answer())
        assert h.tg.count("CreateNewStickerSet") == created_before
        assert "out of date" in h.tg.last("AnswerCallbackQuery").text.lower()

    h.run(scenario)


def test_any_sticker_closes_an_open_question(h: Harness) -> None:
    owner, user = new_user(), new_user()

    async def scenario() -> None:
        foreign = h.tg.sets[await h.make_pack(owner)].stickers[0]
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        mine = h.tg.sets[name].stickers[0]
        await h.feed(callback(user, f"s:keywords:{pack.id}:{mine.file_unique_id}"))
        await h.feed(message(user, sticker=foreign))  # a new topic
        before = h.tg.count("SetStickerKeywords")
        await h.feed(message(user, text="hello"))
        assert h.tg.count("SetStickerKeywords") == before

    h.run(scenario)


def test_new_link_moves_the_pack_and_drops_the_old_one(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        old_name = await h.make_pack(user, title="simply lovely")
        stickers = h.tg.sets[old_name].stickers
        stickers += [
            h.tg.sticker("static", "🔥", old_name, height=300),
            h.tg.sticker("video", "😎", old_name),
        ]
        original = [s.file_id for s in stickers]
        pack = await h.db.get_pack(old_name, user.id)

        await h.feed(callback(user, f"pk:relink:{pack.id}"))
        assert "simply_lovely" in h.tg.last("EditMessageText").text.lower()
        await h.feed(button(h, user, "move to a new link")())

        create = h.tg.last("CreateNewStickerSet")
        assert re.fullmatch(rf"simply_lovely_[a-z0-9]{{5}}_by_{BOT_USER.username}", create.name)
        moved = [create.stickers[0].sticker] + [
            c.sticker.sticker
            for c in h.tg.calls
            if type(c).__name__ == "AddStickerToSet" and c.name == create.name
        ]
        assert moved == original  # every sticker, in order, as is
        assert h.tg.last("DeleteStickerSet").name == old_name
        same = await h.db.get_pack_by_id(pack.id, user.id)
        assert same.name == create.name and same.title == "simply lovely"  # same id, new link

    h.run(scenario)


def test_new_link_keeps_the_old_pack_if_anything_was_refused(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        old_name = await h.make_pack(user, title="careful")
        h.tg.sets[old_name].stickers.append(h.tg.sticker("static", "🔥", old_name))
        pack = await h.db.get_pack(old_name, user.id)
        deleted_before = h.tg.count("DeleteStickerSet")
        h.tg.refuse_adds = True
        try:
            await h.feed(callback(user, f"pk:relink_yes:{pack.id}"))
        finally:
            h.tg.refuse_adds = False
        assert h.tg.count("DeleteStickerSet") == deleted_before  # nothing is lost
        assert "the old pack stays" in h.tg.last("EditMessageText").text.lower()
        names = {p.name for p in await h.db.list_packs(user.id)}
        assert old_name in names and len(names) == 2

    h.run(scenario)


def test_new_link_rides_out_a_brief_connection_drop(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()
    monkeypatch.setattr(service, "RETRY_DELAYS", (0.0, 0.0))

    async def scenario() -> None:
        old_name = await h.make_pack(user, title="blip")
        h.tg.sets[old_name].stickers.extend(h.tg.sticker("static", "🔥", old_name) for _ in range(3))
        pack = await h.db.get_pack(old_name, user.id)
        h.tg.drops_left = 2  # two failures in a row, then the connection is back
        await h.feed(callback(user, f"pk:relink_yes:{pack.id}"))
        moved = await h.db.get_pack_by_id(pack.id, user.id)
        assert moved.name != old_name and len(h.tg.sets[moved.name].stickers) == 4
        assert old_name not in h.tg.sets

    h.run(scenario)


def test_a_lost_connection_leaves_no_half_copy(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()
    monkeypatch.setattr(service, "RETRY_DELAYS", (0.0, 0.0))

    async def scenario() -> None:
        old_name = await h.make_pack(user, title="cut")
        h.tg.sets[old_name].stickers.extend(h.tg.sticker("static", "🔥", old_name) for _ in range(3))
        pack = await h.db.get_pack(old_name, user.id)
        h.tg.network_down = True
        try:
            await h.feed(callback(user, f"pk:relink_yes:{pack.id}"))
        finally:
            h.tg.network_down = False
        half_copy = h.tg.last("CreateNewStickerSet").name
        assert half_copy not in h.tg.sets  # the partial copy was removed
        assert len(h.tg.sets[old_name].stickers) == 4  # the original is untouched
        assert (await h.db.get_pack_by_id(pack.id, user.id)).name == old_name
        assert "nothing was changed" in h.tg.last("EditMessageText").text.lower()

    h.run(scenario)


def test_an_emoji_sent_during_the_look_step_is_taken_as_its_emoji(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, text="/new"))
        await h.feed(message(user, text="emoji first"))
        await h.feed(message(user, photo=photo()))  # the look step is open
        await h.feed(message(user, text="hello"))  # not an emoji: a nudge, nothing created
        assert "tap next" in h.tg.last("SendMessage").text.lower()
        created = h.tg.count("CreateNewStickerSet")
        await h.feed(message(user, text="🔥"))  # forgot to tap Next: still works
        assert h.tg.count("CreateNewStickerSet") == created + 1
        assert h.tg.last("CreateNewStickerSet").stickers[0].emoji_list == ["🔥"]

    h.run(scenario)


def test_result_answers_the_photo_and_offers_another_pack(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.make_pack(user, title="first")
        await h.make_pack(user, title="second")
        photo_msg = message(user, photo=photo())
        await h.feed(photo_msg)
        await h.feed(confirm(h, user))
        await h.feed(button(h, user, "😀")())
        await h.feed(button(h, user, "first")())
        sticker = h.tg.last("SendSticker")
        assert sticker.reply_parameters.message_id == photo_msg.message.message_id  # what went where
        result = h.tg.last("SendMessage")
        assert labels(result) == ["another sticker", "another pack", "manage pack", "view pack"]
        await h.feed(button(h, user, "another pack")())
        listing = h.tg.last("SendMessage")  # a new message: the result above stays
        assert listing is not result and "second" in labels(listing)

    h.run(scenario)


def test_animated_image_file_becomes_a_video_sticker(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    user = new_user()

    async def animated_webp(*args, **kwargs):
        frames = [
            Image.new("RGBA", (300, 300), c) for c in ((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255))
        ]
        buf = io.BytesIO()
        frames[0].save(buf, "WEBP", save_all=True, append_images=frames[1:], duration=200, loop=0)
        yield buf.getvalue()

    async def scenario() -> None:
        monkeypatch.setattr(h.tg, "stream_content", animated_webp)
        await h.feed(
            message(user, document=Document(file_id="A", file_unique_id="a", mime_type="image/webp"))
        )
        draft = h.drafts.get(user.id)
        assert draft.is_video and draft.result.duration == pytest.approx(0.6, abs=0.1)

    h.run(scenario)


def test_cover_for_a_pack_of_video_stickers(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        h.tg.sets[name].stickers[0] = h.tg.sticker("video", "😀", name)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:cover:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        cover = h.tg.last("SetStickerSetThumbnail")
        assert cover.format == "video" and len(cover.thumbnail.data) <= 32 * 1024
        assert "new cover is on" in str([getattr(c, "text", "") for c in h.tg.calls[-4:]]).lower()

    h.run(scenario)


def test_adding_mode_takes_photo_after_photo_until_done(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user, title="bulk")
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:pshape:{pack.id}"))
        await h.feed(button(h, user, "circle")())  # the pack's shape for new stickers
        await h.feed(callback(user, f"pk:add:{pack.id}"))
        for emoji in ("🔥", "😎"):
            await h.feed(message(user, photo=photo()))
            assert h.drafts.get(user.id).opts.shape == "circle"
            await h.feed(button(h, user, emoji)())
            assert h.tg.last("AddStickerToSet").sticker.emoji_list == [emoji]
            assert "send the next one" in h.tg.last("SendMessage").text.lower()
        assert len(h.tg.sets[name].stickers) == 3

        await h.feed(message(user, photo=photo()))
        await h.feed(button(h, user, "skip")())  # drop one, the mode stays on
        assert "skipped" in h.tg.last("EditMessageText").text.lower()

        await h.feed(button(h, user, "done")())
        await h.feed(message(user, photo=photo()))  # mode off: the look step is back
        assert "step 1 of 3" in h.tg.last("SendMessage").text.lower()

    h.run(scenario)


@pytest.mark.parametrize(("frames", "uploaded"), [(1, "static"), (30, "video")])
def test_a_one_frame_video_sticker_is_copied_as_a_picture(
    h: Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, frames: int, uploaded: str
) -> None:
    owner, user = new_user(), new_user()
    clip = tmp_path / "clip.webm"
    lavfi = ["-f", "lavfi", "-i", "color=red:s=512x512:r=30", "-c:v", "libvpx-vp9", "-frames:v", str(frames)]
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *lavfi, str(clip)], check=True)

    async def webm(*args, **kwargs):
        yield clip.read_bytes()

    async def scenario() -> None:
        mine = await h.db.get_pack(await h.make_pack(user), user.id)
        other = h.tg.sets[await h.make_pack(owner)]
        other.stickers[0] = h.tg.sticker("video", "🤨", other.name)
        monkeypatch.setattr(h.tg, "stream_content", webm)
        await h.feed(message(user, sticker=other.stickers[0]))
        await h.feed(callback(user, f"f:copy:{other.stickers[0].file_unique_id}"))
        await h.feed(button(h, user, "🤨")())
        await h.feed(button(h, user, mine.title)())
        assert h.tg.last("AddStickerToSet").sticker.format == uploaded

    h.run(scenario)


def test_download_any_sticker_as_a_file(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    owner, user = new_user(), new_user()

    async def webp(*args, **kwargs):
        buf = io.BytesIO()
        Image.new("RGBA", (512, 512), (255, 0, 0, 128)).save(buf, "WEBP")
        yield buf.getvalue()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        mine = h.tg.sets[name].stickers[0]
        monkeypatch.setattr(h.tg, "stream_content", webp)
        await h.feed(callback(user, f"s:download:{pack.id}:{mine.file_unique_id}"))
        png = h.tg.last("SendDocument").document
        assert png.filename == "sticker.png" and Image.open(io.BytesIO(png.data)).format == "PNG"

        other = h.tg.sets[await h.make_pack(owner)]
        other.stickers[0] = h.tg.sticker("video", "😎", other.name)
        await h.feed(message(user, sticker=other.stickers[0]))
        await h.feed(button(h, user, "download")())
        assert h.tg.last("SendDocument").document.filename == "sticker.webm"

    h.run(scenario)
