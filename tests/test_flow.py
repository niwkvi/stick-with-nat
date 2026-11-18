"""End-to-end tests: the real dispatcher and handlers against a fake Telegram server."""

from __future__ import annotations

import asyncio
import io
import itertools
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import TelegramMethod
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    File,
    InaccessibleMessage,
    InputSticker,
    Message,
    PhotoSize,
    Sticker,
    StickerSet,
    Update,
    User,
)
from PIL import Image

from stickers_bot import build_dispatcher
from stickers_bot.db import Database
from stickers_bot.drafts import DraftStore
from stickers_bot.media import ConversionError

BOT_USER = User(id=1, is_bot=True, first_name="Studio", username="studio_test_bot")
ids = itertools.count(100)


class FakeTelegram(BaseSession):
    """Answers Bot API calls from memory and records them."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.sets: dict[str, StickerSet] = {}
        self.refuse_file_id_reuse = False  # some stickers can't be reused by file_id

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
            case "AddStickerToSet" if self.refuse_file_id_reuse and isinstance(method.sticker.sticker, str):
                raise TelegramBadRequest(method=method, message="Bad Request: STICKER_FILE_INVALID")
            case "AddStickerToSet":
                self.sets[method.name].stickers.append(self.from_upload(method.sticker, method.name))
            case "ReplaceStickerInSet":
                stickers = self.sets[method.name].stickers
                i = next(i for i, x in enumerate(stickers) if x.file_id == method.old_sticker)
                stickers[i] = self.from_upload(method.sticker, method.name)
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
                return File(file_id=method.file_id, file_unique_id="x", file_path="photos/x.jpg")
        return True

    async def close(self) -> None:
        pass

    async def stream_content(self, *args, **kwargs):
        buf = io.BytesIO()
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


def callback(user: User, data: str) -> Update:
    chat = Chat(id=user.id, type="private")
    msg = Message(message_id=next(ids), date=datetime.now(), chat=chat, from_user=BOT_USER, text="panel")
    query = CallbackQuery(id=str(next(ids)), from_user=user, chat_instance="ci", message=msg, data=data)
    return Update(update_id=next(ids), callback_query=query)


def photo() -> list[PhotoSize]:
    return [PhotoSize(file_id="PHOTO", file_unique_id="p", width=900, height=600, file_size=50_000)]


def test_create_pack_add_and_edit_stickers(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        assert draft and draft.result and (draft.result.width, draft.result.height) == (512, 512)
        await h.feed(callback(user, "e:shape:circle"))
        assert draft.opts.shape == "circle"

        await h.feed(callback(user, "e:done:"))  # step 2: emoji
        await h.feed(callback(user, "em:😎"))  # no packs yet: asks for a title
        await h.feed(message(user, text="My Cats"))  # the link is generated, no extra step
        create = h.tg.last("CreateNewStickerSet")
        assert create.name.endswith(f"_by_{BOT_USER.username}") and create.title == "My Cats"
        assert create.stickers[0].format == "static" and create.stickers[0].emoji_list == ["😎"]
        pack = (await h.db.list_packs(user.id))[0]

        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        await h.feed(callback(user, "e:shape:circle"))
        await h.feed(callback(user, "e:done:"))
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


def test_make_square_replaces_in_place(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        stickers = h.tg.sets[name].stickers
        stickers[0] = h.tg.sticker("static", "😀", name, height=341)
        wide = stickers[0]

        await h.feed(message(user, sticker=wide))
        assert "not square (≈3:2)" in h.tg.last("SendMessage").text
        await h.feed(callback(user, f"s:studio:{pack.id}:{wide.file_unique_id}"))
        assert "512×512</b> · square" in h.tg.last("SendMessage").text
        await h.feed(callback(user, "e:done:"))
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
        await h.feed(callback(user, "e:done:"))
        before = h.tg.count("AddStickerToSet")
        await asyncio.gather(h.feed(callback(user, "em:😀")), h.feed(callback(user, "em:😀")))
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
        await h.feed(callback(user, "e:shape:circle"))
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
        await h.feed(message(user, photo=photo()))
        assert "something went wrong" in h.tg.last("SendMessage").text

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
        await asyncio.gather(h.feed(callback(user, "e:shape:circle")), h.feed(callback(user, "e:shape:fit")))
        # the second tap is either applied on top of the first or politely refused, never lost silently
        assert draft.opts.shape in (
            "circle",
            "fit",
        )  # one applied, the other politely refused or applied after
        await h.feed(callback(user, "e:shape:rounded"))
        assert draft.opts.shape == "rounded" and draft.result is not None

    h.run(scenario)


def test_forged_callback_values_are_ignored(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        await h.feed(callback(user, "e:shape:hexagon"))
        assert draft.opts.shape == "crop"

        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        await h.feed(callback(user, "e:done:"))
        before = h.tg.count("AddStickerToSet")
        await h.feed(callback(user, "em:<b>"))
        assert h.tg.count("AddStickerToSet") == before

    h.run(scenario)


def test_copying_someone_elses_sticker(h: Harness) -> None:
    owner, user = new_user(), new_user()

    async def scenario() -> None:
        foreign = h.tg.sets[await h.make_pack(owner)].stickers[0]
        mine = await h.db.get_pack(await h.make_pack(user), user.id)
        await h.feed(message(user, sticker=foreign))
        await h.feed(callback(user, f"f:copy:{foreign.file_unique_id}"))
        await h.feed(callback(user, "em:🙏"))
        await h.feed(callback(user, f"p:{mine.id}"))
        add = h.tg.last("AddStickerToSet")
        assert add.name == mine.name and add.sticker.sticker == foreign.file_id

    h.run(scenario)


def test_buttons_on_inaccessible_messages(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        old = InaccessibleMessage(chat=Chat(id=user.id, type="private"), message_id=1)
        query = CallbackQuery(id="1", from_user=user, chat_instance="ci", message=old, data="m:home")
        await h.feed(Update(update_id=next(ids), callback_query=query))
        assert "too old" in h.tg.last("AnswerCallbackQuery").text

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
        assert "add existing pack" in sent.text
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
        assert "elsewhere" in h.tg.last("SendMessage").text

        await h.feed(callback(user, f"o:recreate:{outside.id}"))
        await h.feed(callback(user, f"o:keep:{outside.id}"))
        assert "1 of 3 aren't square" in h.tg.last("SendMessage").text
        await h.feed(callback(user, "q:keep"))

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
        assert "make all square · 1" in str(h.tg.last("SendMessage").reply_markup)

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
    return [b.text for row in method.reply_markup.inline_keyboard for b in row]


def test_back_leaves_every_kind_of_prompt(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        # new pack from the menu -> back to the menu, the title is no longer awaited
        await h.feed(callback(user, "m:new"))
        assert "back" in labels(h.tg.last("EditMessageText"))
        await h.feed(callback(user, "b:menu:0"))
        assert "stick with nat" in h.tg.last("EditMessageText").text
        await h.feed(message(user, text="not a title"))
        assert h.tg.count("SetStickerSetTitle") == 0 and not await h.db.list_packs(user.id)

        # emoji step of a finished draft -> back to the same draft in the studio
        name = await h.make_pack(user)
        pack = await h.db.get_pack(name, user.id)
        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        draft = h.drafts.get(user.id)
        await h.feed(callback(user, "e:done:"))
        assert "back" in labels(h.tg.last("SendMessage"))
        await h.feed(callback(user, "b:studio:0"))
        assert h.drafts.get(user.id) is draft and "studio" in h.tg.last("SendMessage").text

        # "edit stickers" explains what to do in a message that stays, with a way back
        await h.feed(callback(user, f"pk:edit:{pack.id}"))
        edit_prompt = h.tg.last("SendMessage")
        assert "send me the sticker" in edit_prompt.text and "back" in labels(edit_prompt)

        # renaming a pack -> back to the pack card, nothing renamed
        await h.feed(callback(user, f"pk:rename:{pack.id}"))
        await h.feed(callback(user, f"b:pack:{pack.id}"))
        assert "of 120 stickers" in h.tg.last("EditMessageText").text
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
        assert "send me any sticker from the pack" in h.tg.last("EditMessageText").text
        await h.feed(message(user, text="hello"))  # not a sticker: asked again, nothing saved
        assert "isn't a sticker" in h.tg.last("SendMessage").text and not await h.db.list_outside(user.id)

        await h.feed(message(user, sticker=source.stickers[0]))
        saved = await h.db.list_outside(user.id)
        assert [o.name for o in saved] == [source.name]
        assert "elsewhere" in h.tg.last("SendMessage").text

    h.run(scenario)


def test_recreate_can_square_while_copying(h: Harness) -> None:
    user = new_user()

    async def scenario() -> None:
        source = make_outside_pack(h, f"wide{next(ids)}", "wide", heights=[512, 300, 341, 512])
        outside = await h.db.save_outside(user.id, source.name, source.title)
        await h.feed(callback(user, f"o:keep:{outside.id}"))
        assert "2 of 4 aren't square" in h.tg.last("SendMessage").text
        await h.feed(callback(user, "q:crop"))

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
        for title, prefix in [("busy", "busy"), ("кошки", "pack")]:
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
        assert "step 1 of 3" in panel.text and "next" in labels(panel)
        await h.feed(callback(user, "e:done:"))
        assert "step 2 of 3 · emoji" in h.tg.last("SendMessage").text
        await h.feed(callback(user, "em:🙂"))
        assert "step 3 of 3 · pack" in h.tg.last("SendMessage").text

        # adding from a pack card already knows the pack, so there are two steps
        pack = (await h.db.list_packs(user.id))[0]
        await h.feed(callback(user, f"pk:add:{pack.id}"))
        await h.feed(message(user, photo=photo()))
        assert "step 1 of 2" in h.tg.last("SendMessage").text
        await h.feed(callback(user, "e:done:"))
        assert "step 2 of 2 · emoji" in h.tg.last("SendMessage").text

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
        assert "doesn't have to be one of its stickers" in prompt.text
        assert labels(prompt) == ["use the first sticker", "back"]

        await h.feed(message(user, text="hi"))  # not a picture: asked again
        assert "send a picture" in h.tg.last("SendMessage").text and h.tg.count("SetStickerSetThumbnail") == 0

        await h.feed(message(user, photo=photo()))
        cover = h.tg.last("SetStickerSetThumbnail")
        assert cover.name == name and cover.format == "static"
        assert Image.open(io.BytesIO(cover.thumbnail.data)).size == (100, 100)

        await h.feed(callback(user, f"pk:cover_reset:{pack.id}"))
        assert h.tg.last("SetStickerSetThumbnail").thumbnail is None  # back to the first sticker

    h.run(scenario)
